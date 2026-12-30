"""Optional read-only Trading 212 sync service (Public API v0).

Connects to ``https://{env}.trading212.com/api/v0`` using HTTP Basic Auth
(base64(T212_API_KEY:T212_API_SECRET)) and calls ONLY read endpoints:

  * GET /equity/account/summary
  * GET /equity/positions
  * GET /equity/history/orders
  * GET /equity/history/dividends
  * GET /equity/history/transactions   (interest on cash and from share lending)

The API covers the Invest and Stocks ISA accounts only (not the SIPP or Cash ISA),
and each has its own key. Nothing in it says which account a key belongs to, so the
settings do. Each account is synced separately, in its own transaction.

All monetary values returned by Trading 212 in the primary account currency
(GBP) are stored directly with ``price_currency="GBP"`` and ``fx_rate=None``
(or ``amount_received_gbp`` for dividends) so no second USD->GBP FX conversion
is ever applied. Syncing is strictly idempotent via ``external_id``, and all of a
sync is written in one transaction.

Anything that can't be imported faithfully (share splits and other corporate
actions, amounts in an unexpected currency) is reported in ``needs_review``
rather than guessed at, and the resulting share counts are compared with the
broker's own in ``mismatches``. Where the user typed trades for a holding that don't
line up with the broker's, neither is touched: the holding is listed in ``conflicts``
until the user says which to use (`choose_trades`), as importing would count the
same shares twice.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any, NamedTuple

import requests
from flask import current_app

from config import Config

from .. import cache
from .. import repository as repo
from ..core.portfolio import parse_date
from ..validation import (
    BOOKS,
    TICKER_RE,
    TRADE_MAX_FUTURE_DAYS,
    listing_currency,
    norm_price_currency,
    norm_quote_currency,
    parse_number,
    valid_date,
)
from . import connections, splits

logger = logging.getLogger(__name__)

_API_PREFIX = "/api/v0"
_ALLOWED_ENVS = {"demo", "live"}
_TIMEOUT = (5.0, 15.0)
_MAX_PAGES = 1000  # a safety stop; the rate limit bites long before this
MAX_RATE_LIMIT_WAIT_SEC = 10.0
_RESUME_TTL = 60 * 60 * 24  # how long a part-fetched history is kept

# Exposed at module level so tests can deterministically verify throttling.
_sleep = time.sleep
_now = time.time


class T212Error(RuntimeError):
    """Base error for Trading 212 sync failures (never contains secrets)."""


class T212ConfigError(T212Error):
    """Missing or invalid Trading 212 configuration."""


class T212AuthError(T212Error):
    """Upstream rejected the configured API credentials."""


class T212PermissionError(T212AuthError):
    """The key is valid but wasn't given the permission this endpoint needs."""


class T212RateLimitError(T212Error):
    """Upstream rate limit reached or reset window too long to wait inline."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class T212ConnectionError(T212Error):
    """Network, timeout, or unexpected HTTP error communicating with T212."""


def _setting_str(name: str, default: str = "") -> str:
    try:
        val = current_app.config.get(name)
        if val is not None:
            return str(val).strip()
    except RuntimeError:
        pass
    return str(getattr(Config, name, default) or default).strip()


# The accounts Trading 212's API serves.
_API_ACCOUNTS = ("GIA", "ISA")


class Account(NamedTuple):
    account_type: str
    api_key: str
    api_secret: str
    env: str = ""  # "" = T212_ENV; a key from the Connections panel knows its own


def accounts_in_environment() -> set[str]:
    """Account types whose key is in the server's settings, so not for the page to change."""
    return {p[0] for p in _environment_pairs()}


def _key_pairs() -> list[Account]:
    """Every account with a key: the environment's, then the Connections panel's."""
    pairs = [Account(*p) for p in _environment_pairs()]
    taken = {p.account_type for p in pairs}
    for kind in _API_ACCOUNTS:
        mine = connections.saved(f"t212-{kind.lower()}")
        if kind not in taken and mine.get("key") and mine.get("secret"):
            pairs.append(Account(kind, mine["key"], mine["secret"], mine.get("env") or "live"))
    return pairs


def _environment_pairs() -> list[tuple[str, str, str]]:
    """[(account type, key, secret)] for each complete pair in the environment."""
    first = (_setting_str("T212_ACCOUNT_TYPE", "GIA") or "GIA").upper()
    pairs = [(first, _setting_str("T212_API_KEY"), _setting_str("T212_API_SECRET")),
             ("ISA", _setting_str("T212_ISA_API_KEY"), _setting_str("T212_ISA_API_SECRET"))]
    return [p for p in pairs if p[1] and p[2]]


def is_configured() -> bool:
    """True when at least one key and secret are both set."""
    return bool(_key_pairs())


def synced_accounts() -> set[str]:
    """Account types whose cash and interest come from Trading 212."""
    return {p.account_type for p in _key_pairs()}


def _get_config() -> tuple[list[Account], str, str]:
    accounts = _key_pairs()
    if not accounts:
        raise T212ConfigError(
            "Trading 212 isn't connected yet: add its key under Settings, Connections")
    kinds = [a.account_type for a in accounts]
    if any(k not in _API_ACCOUNTS for k in kinds):
        raise T212ConfigError(
            "T212_ACCOUNT_TYPE must be 'GIA' or 'ISA': Trading 212's API doesn't "
            "cover the SIPP or Cash ISA")
    if len(set(kinds)) < len(kinds):
        raise T212ConfigError(
            "both Trading 212 keys are set as the ISA: use T212_API_KEY for the "
            "Invest account (T212_ACCOUNT_TYPE=GIA) and T212_ISA_API_KEY for the ISA")
    env = (_setting_str("T212_ENV", "demo") or "demo").lower()
    if env not in _ALLOWED_ENVS:
        raise T212ConfigError("T212_ENV must be 'demo' or 'live'")
    default_book = (_setting_str("T212_DEFAULT_BOOK", "swing") or "swing").lower()
    if default_book not in BOOKS:
        raise T212ConfigError("T212_DEFAULT_BOOK must be 'swing' or 'dividend'")
    return [a if a.env else a._replace(env=env) for a in accounts], env, default_book


# The letter Trading 212 puts before _EQ for the exchange, and Yahoo's ending for it.
_YAHOO_SUFFIX = {"l": ".L", "d": ".DE", "a": ".AS", "p": ".PA", "s": ".SW"}
_EXCHANGE = re.compile(r"(?P<name>.+?)_?(?P<exchange>[ldaps])_EQ")


def normalize_t212_ticker(raw: str | None) -> str | None:
    """Convert Trading 212 instrument tickers (e.g. AAPL_US_EQ, VUSA_l_EQ)
    to Yahoo Finance symbols validated against TICKER_RE."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None

    suffix = ""
    if s.endswith("_US_EQ"):
        sym = s[:-6]
    elif m := _EXCHANGE.fullmatch(s):
        sym, suffix = m["name"], _YAHOO_SUFFIX[m["exchange"]]
    else:
        sym = s.removesuffix("_EQ")
    # A share class is written BRK_B there and BRK-B on Yahoo.
    sym = sym.replace("_", "-").upper() + suffix
    return sym if TICKER_RE.match(sym) else None


def _parse_header_float(headers: Any, name: str) -> float | None:
    if not headers:
        return None
    raw = headers.get(name)
    if raw is None:
        return None
    val = parse_number(raw)
    return val


def _parse_header_int(headers: Any, name: str) -> int | None:
    val = _parse_header_float(headers, name)
    return int(val) if val is not None else None


def _compute_retry_after(headers: Any) -> float | None:
    retry = _parse_header_float(headers, "Retry-After")
    if retry is not None and retry >= 0:
        return retry
    reset_ts = _parse_header_float(headers, "x-ratelimit-reset")
    if reset_ts is not None:
        return max(0.0, reset_ts - _now())
    return None


class T212Client:
    """Thin read-only Trading 212 v0 API client using HTTP Basic Auth."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        env: str = "demo",
        timeout: tuple[float, float] = _TIMEOUT,
    ) -> None:
        if env not in _ALLOWED_ENVS:
            raise T212ConfigError("T212_ENV must be 'demo' or 'live'")
        self.env = env
        self.origin = f"https://{env}.trading212.com"
        self.api_base = f"{self.origin}{_API_PREFIX}"
        self.timeout = timeout
        token = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode("ascii")
        self._auth_header = f"Basic {token}"
        # Identifies the account in stored markers without storing the key.
        self._fetched: dict[str, list[dict]] = {}
        self.account_tag = f"{env}:{hashlib.sha256(token.encode()).hexdigest()[:12]}"

    def _request_json(
        self, url: str, params: dict[str, Any] | None = None
    ) -> tuple[Any, dict[str, Any]]:
        headers = {
            "Authorization": self._auth_header,
            "Accept": "application/json",
        }
        try:
            resp = requests.get(
                url,
                headers=headers,
                params=params,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            logger.warning("T212 request failed: %s", type(exc).__name__)
            raise T212ConnectionError("Trading 212 is unreachable") from exc

        if resp.status_code == 429:
            wait = _compute_retry_after(resp.headers)
            sec_msg = (
                f"; retry in ~{int(math.ceil(wait))}s"
                if wait is not None
                else ""
            )
            raise T212RateLimitError(
                f"Trading 212 rate limit exceeded{sec_msg}", retry_after=wait
            )
        if resp.status_code == 403:
            raise T212PermissionError(
                "the Trading 212 API key is missing a permission: give it Account data, "
                "History (orders, dividends, transactions) and Portfolio")
        if resp.status_code == 401:
            raise T212AuthError(
                "Trading 212 rejected the API key. Check it under Settings, Connections"
            )
        if resp.status_code >= 400:
            raise T212ConnectionError(
                f"Trading 212 returned HTTP {resp.status_code}"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise T212ConnectionError("Trading 212 returned invalid JSON") from exc

        rate_info = {
            "remaining": _parse_header_int(resp.headers, "x-ratelimit-remaining"),
            "reset": _parse_header_float(resp.headers, "x-ratelimit-reset"),
        }
        return data, rate_info

    def _resolve_next_url(self, endpoint_path: str, next_page_path: str) -> str | None:
        raw = next_page_path.strip()
        if not raw:
            return None
        # Reject cross-origin or protocol-relative targets so Basic Auth is never
        # sent outside Trading 212.
        if raw.startswith("//") or "://" in raw:
            logger.warning("ignoring non-relative T212 nextPagePath")
            return None
        if raw.startswith("/api/v0/"):
            if not raw.startswith("/api/v0/equity/"):
                logger.warning("ignoring unexpected T212 nextPagePath scope")
                return None
            return f"{self.origin}{raw}"
        if raw.startswith("/equity/"):
            return f"{self.api_base}{raw}"
        if raw.startswith("?"):
            return f"{self.api_base}{endpoint_path}{raw}"
        if "cursor=" in raw or "limit=" in raw:
            return f"{self.api_base}{endpoint_path}?{raw.lstrip('?')}"
        logger.warning("ignoring unrecognised T212 nextPagePath format")
        return None

    def _get_paginated(self, endpoint_path: str, limit: int = 50,
                       known: Callable[[list[dict]], bool] | None = None) -> list[dict]:
        """All items of a history endpoint, newest first.

        `known(page)` returning True means that page is already stored, and so is
        everything older: paging stops there. If the rate limit is reached part
        way, the pages so far are kept and the next call carries on from them, so
        a long history needs several syncs, not one impossible one."""
        resume_key = f"t212resume:{self.account_tag}:{endpoint_path}"
        next_url: str | None = f"{self.api_base}{endpoint_path}"
        params: dict[str, Any] | None = {"limit": limit}
        items: list[dict] = []
        seen: set[str] = set()
        saved = cache.get_entry(resume_key)
        if saved and saved["fresh"]:
            items, next_url, params = saved["value"]["items"], saved["value"]["next"], None
            if next_url is None:  # finished last time, when a later history was cut off
                return self._fetched.setdefault(resume_key, items)

        def pause(exc: T212RateLimitError) -> T212RateLimitError:
            cache.set_value(resume_key, {"items": items, "next": next_url}, _RESUME_TTL)
            return T212RateLimitError(
                f"{exc} ({len(items)} records fetched so far; sync again to continue)",
                retry_after=exc.retry_after)

        for _ in range(_MAX_PAGES):
            if not next_url or next_url in seen:
                break
            seen.add(next_url)
            try:
                data, rl = self._request_json(next_url, params=params)
            except T212RateLimitError as exc:
                raise (pause(exc) if items else exc) from exc
            if isinstance(data, list):
                items.extend(x for x in data if isinstance(x, dict))
                break
            if not isinstance(data, dict):
                break
            raw_items = data.get("items")
            page = ([x for x in raw_items if isinstance(x, dict)]
                    if isinstance(raw_items, list) else [])
            items.extend(page)
            if page and known is not None and known(page):
                break
            next_path = data.get("nextPagePath")
            if not next_path:
                break
            resolved = self._resolve_next_url(endpoint_path, str(next_path))
            if not resolved or resolved in seen:
                break

            next_url, params = resolved, None
            remaining = rl.get("remaining")
            if remaining is not None and remaining <= 0:
                reset_ts = rl.get("reset")
                wait = max(0.0, reset_ts - _now()) if reset_ts is not None else 1.0
                if wait > MAX_RATE_LIMIT_WAIT_SEC:
                    raise pause(T212RateLimitError(
                        f"Trading 212 rate limit reached; retry in ~{int(math.ceil(wait))}s",
                        retry_after=wait,
                    ))
                if wait > 0:
                    _sleep(wait)

        cache.delete(resume_key)
        self._fetched[resume_key] = items
        return items

    def keep_fetched(self) -> None:
        """Keep the finished histories for the next sync, after the rate limit cut off a
        later one. Otherwise each sync would spend its allowance on the first again."""
        for key, items in self._fetched.items():
            cache.set_value(key, {"items": items, "next": None}, _RESUME_TTL)

    def forget_fetched(self) -> None:
        """Once stored, they are no use."""
        cache.clear_prefix(f"t212resume:{self.account_tag}:")
        self._fetched.clear()

    def _patiently(self, path: str) -> Any:
        """One request, again after a short wait if the last was seconds ago: checking a
        key and then syncing asks for the same two things."""
        url = f"{self.api_base}{path}"
        try:
            return self._request_json(url)[0]
        except T212RateLimitError as exc:
            if exc.retry_after is None or exc.retry_after > MAX_RATE_LIMIT_WAIT_SEC:
                raise
            _sleep(exc.retry_after)
            return self._request_json(url)[0]

    def get_account_summary(self) -> dict:
        data = self._patiently("/equity/account/summary")
        return data if isinstance(data, dict) else {}

    def get_positions(self) -> list[dict]:
        data = self._patiently("/equity/positions")
        if not isinstance(data, list):
            return []
        return [x for x in data if isinstance(x, dict)]

    def get_order_history(
        self, known: Callable[[list[dict]], bool] | None = None) -> list[dict]:
        return self._get_paginated("/equity/history/orders", known=known)

    def get_dividend_history(
        self, known: Callable[[list[dict]], bool] | None = None) -> list[dict]:
        return self._get_paginated("/equity/history/dividends", known=known)

    def get_transactions(
        self, known: Callable[[list[dict]], bool] | None = None) -> list[dict]:
        return self._get_paginated("/equity/history/transactions", known=known)


def try_key(account_type: str, key: str, secret: str) -> dict:
    """Check a key before it is saved, and say what it opens.

    Nothing in the API names the account a key belongs to, and mixing up the two would
    count every share twice. So its holdings are compared with the ones already here:
    `looks_like` is the other account when they fit that one better."""
    client = T212Client(key, secret, env="live")
    try:
        summary = client.get_account_summary()
    except T212PermissionError:
        raise
    except T212AuthError:  # a practice account's key only works on the practice server
        client = T212Client(key, secret, env="demo")
        try:
            summary = client.get_account_summary()
        except T212AuthError as exc:
            raise T212AuthError("Trading 212 didn't accept that key and secret. Check that "
                                "you copied both in full.") from exc
    _require_gbp(summary)
    tickers = {normalize_t212_ticker(_raw_ticker(p)) for p in client.get_positions()} - {None}
    mine = {k: {h["ticker"] for h in repo.list_holdings() if h["account_type"] == k}
            for k in _API_ACCOUNTS}
    other = next(k for k in _API_ACCOUNTS if k != account_type)
    here = len(tickers & mine[account_type] - mine[other])
    there = len(tickers & mine[other] - mine[account_type])
    ref = summary.get("id")
    return {
        "env": client.env, "practice": client.env == "demo",
        # Enough to notice the same account twice, without keeping its number.
        "account": hashlib.sha256(f"t212:{ref}".encode()).hexdigest()[:16] if ref else None,
        "holdings": len(tickers), "total_value": parse_number(summary.get("totalValue")),
        "looks_like": other if there > here else None, "matches": there,
    }


# --------------------------------------------------------------------------- #
# Payload normalisation & idempotent DB import
# --------------------------------------------------------------------------- #

def _parse_iso_date(raw: Any, *, max_future_days: int = TRADE_MAX_FUTURE_DAYS) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip()[:10]
    return candidate if valid_date(candidate, max_future_days) else None


def _ensure_holding(
    ticker: str,
    *,
    name: str | None = None,
    currency: str | None = None,
    default_book: str = "swing",
    account_type: str = "GIA",
) -> tuple[int, bool]:
    """Return (holding_id, created). Never overwrites existing user metadata."""
    existing = repo.get_holding_by_ticker(ticker, account_type)
    if existing:
        if not existing.get("name") and name:
            repo.set_holding_name(existing["id"], name[:200])
        return existing["id"], False

    inferred_cur = norm_quote_currency(currency) or listing_currency(ticker)
    hid = repo.create_holding(
        ticker=ticker,
        name=name[:200] if name else None,
        currency=inferred_cur,
        account_type=account_type,
        book=default_book,
        commit=False,
    )
    return hid, True


def _extract_taxes_gbp(taxes_raw: Any) -> float:
    if not isinstance(taxes_raw, list):
        return 0.0
    total = 0.0
    for tx in taxes_raw:
        if not isinstance(tx, dict):
            continue
        cur = str(tx.get("currency") or "GBP").strip().upper()
        if cur != "GBP":
            continue
        q = parse_number(tx.get("quantity"))
        if q is not None:
            total += abs(q)
    return total


def _raw_ticker(item: dict) -> Any:
    return (_as_dict(item.get("instrument")).get("ticker") or item.get("ticker")
            or item.get("instrumentCode"))


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class NeedsReview(Exception):
    """A record that is real but can't be imported faithfully. The message says
    what it is, for the user to enter by hand."""

    split_of: str | None = None  # the ticker, when it is a share split



# Fills that are ordinary buys and sells. Everything else in the API's list
# (STOCK_SPLIT, SPIN_OFF, SCRIP_STOCK_DIVIDENDS, ...) changes the share count
# without a price, so booking it as a trade would corrupt the cost basis: a
# reverse split would become a sale for nothing.
_TRADE_FILLS = {"", "TRADE"}
# Order states in which nothing more will be filled.
_FINAL_STATES = {"", "FILLED", "CANCELLED", "REJECTED", "REPLACED"}


def _first(*values: Any) -> Any:
    return next((v for v in values if v is not None), None)


def _parse_order_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """Normalise a T212 historical order/fill record into a Vigil trade dict.

    None means there is nothing to import (never filled, or unusable). Raises
    NeedsReview for something real that the user has to enter by hand."""
    raw_order = item.get("order")
    raw_fill = item.get("fill")
    order: dict[str, Any] = raw_order if isinstance(raw_order, dict) else item
    has_fill = isinstance(raw_fill, dict)
    fill: dict[str, Any] = raw_fill if isinstance(raw_fill, dict) else item

    # A fill is a completed trade whatever became of the rest of its order. Without
    # one, only trust an order that has finished: part-filled ones still change.
    status = str(order.get("status") or item.get("status") or "").strip().upper()
    if not has_fill and status not in _FINAL_STATES:
        return None

    instrument = _as_dict(order.get("instrument"))
    raw_ticker = (
        order.get("ticker")
        or instrument.get("ticker")
        or item.get("ticker")
        or item.get("instrumentCode")
    )
    ticker = normalize_t212_ticker(raw_ticker)
    if not ticker:
        if raw_ticker and has_fill:
            raise NeedsReview(f"a trade in “{str(raw_ticker)[:30]}” (unknown kind of ticker)")
        return None

    order_id = order.get("id")
    fill_id = fill.get("id") if has_fill else None
    if order_id is not None and fill_id is not None:
        ext_id = f"t212:order:{order_id}:fill:{fill_id}"
    elif order_id is not None:
        ext_id = f"t212:order:{order_id}"
    elif fill_id is not None:
        ext_id = f"t212:fill:{fill_id}"
    else:
        return None

    raw_qty = _first(fill.get("quantity") if has_fill else None,
                     order.get("filledQuantity"))
    if raw_qty is None and status in ("", "FILLED"):
        raw_qty = order.get("quantity")  # the requested amount: only if all filled
    qty = parse_number(raw_qty)
    if qty is None or qty == 0:
        return None
    shares = abs(qty)

    side = str(order.get("side") or item.get("side") or "").strip().upper()
    if not side:
        side = "SELL" if qty < 0 else "BUY"
    if side not in ("BUY", "SELL"):
        return None

    trade_date = next(filter(None, map(_parse_iso_date, (
        fill.get("filledAt"),
        order.get("dateExecuted"),
        order.get("dateModified"),
        order.get("createdAt"),
        item.get("dateExecuted"),
        item.get("createdAt"),
    ))), None)
    what = f"{ticker}: {shares:g} shares on {trade_date or 'an unknown date'}"

    kind = str(fill.get("type") or "").strip().upper() if has_fill else ""
    if kind not in _TRADE_FILLS:
        exc = NeedsReview(f"{what} ({kind.replace('_', ' ').lower()})")
        exc.split_of = ticker if kind == "STOCK_SPLIT" else None
        raise exc

    wallet = _as_dict(fill.get("walletImpact"))
    fees = _extract_taxes_gbp(_first(wallet.get("taxes"), order.get("taxes")))

    # walletImpact is normally in pounds, even for US stocks, and is stored as GBP with
    # no FX rate, so the calc engine never applies a second USD->GBP conversion. A trade
    # paid from a dollar balance is in dollars: stored as USD, it gets that day's rate.
    price_currency = "GBP"
    net_val = parse_number(_first(wallet.get("netValue"), wallet.get("totalCost")))
    filled_val = parse_number(_first(order.get("filledValue"), item.get("filledValue")))
    fill_price = parse_number(_first(fill.get("price"), item.get("fillPrice")))
    if net_val is not None:
        price_currency = str(wallet.get("currency") or "GBP").strip().upper()
        if price_currency not in ("GBP", "USD"):
            raise NeedsReview(f"{what} (settled in {price_currency})")
        net = abs(net_val)
        if price_currency == "USD":
            fees = 0.0                   # `fees` is pounds; these stay in the price
        if side == "SELL":
            gross = net + fees           # proceeds are stored before fees
        elif net > fees:
            gross = net - fees           # cost is stored before fees
        else:
            gross, fees = net, 0.0
        price_per_share = gross / shares
    elif filled_val is not None:
        price_currency = _trade_currency(order.get("currency") or "GBP", what)
        price_per_share = abs(filled_val) / shares
    elif fill_price is not None and fill_price >= 0:
        # The quote, so in the instrument's currency (dollars for a US stock).
        price_currency = _trade_currency(
            instrument.get("currencyCode") or instrument.get("currency"), what)
        price_per_share = fill_price
    else:
        return None

    return {
        "ticker": ticker,
        "name": instrument.get("name"),
        "currency": instrument.get("currencyCode") or instrument.get("currency"),
        "side": side,
        "shares": shares,
        "price_per_share": price_per_share,
        "price_currency": price_currency,
        "fees": fees,
        "trade_date": trade_date,
        "external_id": ext_id,
    }


def _trade_currency(raw: Any, what: str) -> str:
    cur = norm_price_currency(raw)
    if cur is None:
        raise NeedsReview(f"{what} (price currency {raw or 'not given'})")
    return cur


def _parse_dividend_item(item: dict) -> dict | None:
    raw_ticker = item.get("ticker") or item.get("instrumentCode")
    ticker = normalize_t212_ticker(raw_ticker)
    if not ticker:
        if raw_ticker:
            raise NeedsReview(f"a dividend from “{str(raw_ticker)[:30]}” (unknown kind of ticker)")
        return None
    ref = item.get("reference") or item.get("id")
    if ref is None or str(ref).strip() == "":
        return None
    amount_gbp = parse_number(item.get("amount"))
    if amount_gbp is None or amount_gbp < 0:
        return None

    qty = parse_number(item.get("quantity"))
    shares_at_record = abs(qty) if (qty is not None and qty > 0) else None
    # Before tax and in the share's own currency, while `amount` is the pounds that
    # arrived. Without that currency it can't be stored without mislabelling it.
    aps_currency = norm_quote_currency(item.get("tickerCurrency"))
    gross_aps = parse_number(item.get("grossAmountPerShare")) if aps_currency else None
    if gross_aps is not None and gross_aps < 0:
        gross_aps = None
    pay_date = _parse_iso_date(item.get("paidOn"))

    return {
        "ticker": ticker,
        "pay_date": pay_date,
        "shares_at_record": shares_at_record,
        "amount_per_share": gross_aps,
        "currency": aps_currency or "GBP",
        "amount_received_gbp": amount_gbp,
        "external_id": f"t212:div:{str(ref).strip()}",
    }


# What Trading 212 calls interest, and what it is here. Every other transaction
# (deposits, withdrawals, transfers, fees) is money moving, not money made.
_INTEREST_KINDS = {"INTEREST_ON_FREE_CASH": "cash", "LENDING_INTEREST": "lending"}


def _parse_interest_item(item: dict) -> dict | None:
    kind = _INTEREST_KINDS.get(str(item.get("type") or "").strip().upper())
    ref = item.get("reference")
    amount = parse_number(item.get("amount"))
    paid = _parse_iso_date(item.get("dateTime"))
    if kind is None or ref in (None, "") or not amount or paid is None:
        return None
    currency = str(item.get("currency") or "GBP").strip().upper()
    if currency != "GBP":
        raise NeedsReview(f"interest of {amount:g} {currency} on {paid}")
    return {"kind": kind, "paid_date": paid, "amount_gbp": amount,
            "external_id": f"t212:txn:{str(ref).strip()}"}


def _already_stored(external_ids: Callable[[dict], str | None],
                    exists: Callable[[str], bool]) -> Callable[[list[dict]], bool]:
    """A page test for `_get_paginated`: every importable record on it is known."""
    def known(page: list[dict]) -> bool:
        ids = [i for i in map(external_ids, page) if i]
        return bool(ids) and all(map(exists, ids))
    return known


def _ext_id(parse: Callable[[dict], dict | None]) -> Callable[[dict], str | None]:
    def external_id(raw: dict) -> str | None:
        try:
            parsed = parse(raw)
        except NeedsReview:
            return None
        return parsed["external_id"] if parsed else None
    return external_id


_COUNTS = ("holdings_created", "purchases_added", "sales_added", "dividends_added",
           "interest_added", "orders_skipped", "dividends_skipped")
_LISTS = ("needs_review", "mismatches", "conflicts", "splits", "dividends_matched")


def sync(client: T212Client | None = None) -> dict:
    """Sync every configured account, read-only and idempotent. Each is stored whole
    or not at all. One failing doesn't stop the other: it is listed in `errors`,
    unless nothing could be synced, when its error is raised. `client` replaces the
    real one (tests)."""
    accounts, _, default_book = _get_config()
    done: list[dict] = []
    owners: dict[Any, str] = {}
    errors: list[dict] = []
    failure: T212Error | None = None
    for a in accounts:
        try:
            done.append(_sync_account(
                client or T212Client(a.api_key, a.api_secret, env=a.env),
                a.account_type, default_book, owners))
        except T212Error as exc:
            failure = failure or exc
            errors.append({"account_type": a.account_type, "error": str(exc)})
    if failure and not done:
        raise failure
    for r in done:  # the other account's sync may have answered a question of this one
        for c in [c for c in r["conflicts"] if c["kind"] == "account" and _broker_trades(c["holding_id"])]:
            r["conflicts"].remove(c)
            r["needs_review"].append(f"{c['ticker']} is in both your accounts: sync once more to "
                                     f"add the {c['broker_account']} part")
    return {
        "synced": True, "env": accounts[0].env, "errors": errors,
        "positions_seen": sum(r["positions_seen"] for r in done),
        **{k: sum(r[k] for r in done) for k in _COUNTS},
        **{k: [x for r in done for x in r[k]] for k in _LISTS},
        "accounts": [r["account"] for r in done],
    }


def _require_gbp(summary: dict) -> str:
    """Every amount is stored as sterling, so anything else would be wrong."""
    currency = str(summary.get("currency") or "GBP").strip().upper()
    if currency != "GBP":
        raise T212ConfigError(
            f"the Trading 212 account is in {currency}; only GBP accounts can be synced")
    return currency


def _cash_balance(summary: dict) -> float | None:
    """All the uninvested money in the account, in pounds.

    The `cash` figures leave some of it out: money set aside for the Trading 212 card,
    seen on a real account, is only in the total. So the balance is the total less the
    investments whenever that is more."""
    cash = _as_dict(summary.get("cash"))
    parts = [parse_number(cash.get(k)) for k in ("availableToTrade", "reservedForOrders", "inPies")]
    listed = sum(p or 0.0 for p in parts) if parts[0] is not None else None
    total = parse_number(summary.get("totalValue"))
    invested = parse_number(_as_dict(summary.get("investments")).get("currentValue"))
    if total is None or invested is None:
        return listed
    return max(total - invested, listed or 0.0)


def _sync_account(client: T212Client, account_type: str, default_book: str,
                  owners: dict[Any, str]) -> dict:
    """`owners` holds the account numbers synced so far, to catch two keys for one."""
    summary = client.get_account_summary()
    currency = _require_gbp(summary)
    if number := summary.get("id"):
        if number in owners:
            raise T212ConfigError(
                "both Trading 212 keys are for the same account, so only "
                f"{owners[number]} was synced: each account has its own key")
        owners[number] = account_type
    positions = client.get_positions()
    # Once the whole history has been stored, only new pages are needed.
    marker = repo.BROKER_HISTORY_KEY + account_type
    full = repo.get_meta(marker) == client.account_tag

    def known(parse, exists):
        return _already_stored(_ext_id(parse), exists) if full else None

    missing: list[str] = []
    try:
        orders = client.get_order_history(
            known=known(_parse_order_item, repo.trade_external_id_exists))
        dividends = client.get_dividend_history(
            known=known(_parse_dividend_item, repo.dividend_external_id_exists))
        try:
            transactions = client.get_transactions(
                known=known(_parse_interest_item, repo.interest_external_id_exists))
        except T212PermissionError:
            # Interest is an extra: a key made before it was needed still syncs the rest.
            transactions = []
            missing.append("interest on cash: the API key needs the "
                           "“History: transactions” permission")
    except T212RateLimitError:
        client.keep_fetched()
        raise

    balance = _cash_balance(summary)
    try:
        result = _store(positions, orders, dividends, transactions, default_book, account_type)
        result["needs_review"] += missing
        if balance is not None:
            repo.set_cash_account(account_type, source="t212", cash_gbp=round(balance, 2))
        # A held-back holding needs its whole history again once it is settled.
        if not result["conflicts"] and not missing:
            repo.set_meta(marker, client.account_tag)
        repo.commit()
    except Exception:
        repo.rollback()
        raise
    client.forget_fetched()
    # After the commit, as it may ask Yahoo, and the answer is cached at once.
    try:
        result["splits"], result["mismatches"] = _reconcile(result.pop("_broker_shares"))
    except Exception:  # noqa: BLE001 - the trades are stored: say so rather than fail
        logger.exception("comparing share counts failed")
        result["splits"], result["mismatches"] = [], []
        result["needs_review"].append("everything was imported, but the share counts couldn't be compared")
    unsettled = {m["ticker"] for m in result["mismatches"]}
    result["needs_review"] += [line for t, line in result.pop("_split_lines") if t in unsettled]
    return {
        "positions_seen": len(positions), **result,
        "account": {
            "account_type": account_type, "currency": currency,
            "total_value": summary.get("totalValue"),
            "cash_available": _as_dict(summary.get("cash")).get("availableToTrade"),
            "cash": balance,
        },
    }


def _store(positions: list[dict], orders: list[dict], dividends: list[dict],
           transactions: list[dict], default_book: str, account_type: str) -> dict:
    """Write one account's records. Does not commit."""
    counts = dict.fromkeys(_COUNTS, 0)
    needs_review: list[str] = []
    conflicts: list[dict] = []
    split_lines: list[tuple[str, str]] = []  # settled later, by the share counts
    # Shares the user typed in under the other account: {ticker: the question to ask}.
    asking: dict[str, dict | None] = {}

    def in_question(ticker: str) -> dict | None:
        if ticker not in asking:
            twin = _typed_elsewhere(ticker, account_type)
            asking[ticker] = twin and {
                "kind": "account", "holding_id": twin["id"], "ticker": ticker,
                "account_type": twin["account_type"], "broker_account": account_type,
                "yours": _tally(_typed_trades(twin["id"])), "broker": {"trades": 0, "shares": 0.0}}
        return asking[ticker]

    def holding(ticker: str, name: str | None = None, currency: str | None = None) -> int:
        hid, created = _ensure_holding(
            ticker, name=name, currency=currency, default_book=default_book,
            account_type=account_type)
        counts["holdings_created"] += created
        return hid

    broker_shares: dict[int, float] = {}
    for pos in positions:
        inst = _as_dict(pos.get("instrument"))
        ticker = normalize_t212_ticker(_raw_ticker(pos))
        if not ticker:
            if _raw_ticker(pos):
                needs_review.append(f"your holding “{str(_raw_ticker(pos))[:30]}” (unknown kind of ticker)")
            continue
        qty = parse_number(pos.get("quantity"))
        if ask := in_question(ticker):
            ask["broker"]["shares"] = round(ask["broker"]["shares"] + (qty or 0.0), 6)
            continue
        hid = holding(ticker, inst.get("name"),
                      inst.get("currency") or inst.get("currencyCode"))
        if qty is not None:
            broker_shares[hid] = broker_shares.get(hid, 0.0) + qty

    by_holding: dict[int, list[dict]] = defaultdict(list)
    for raw in orders:
        try:
            parsed = _parse_order_item(raw)
        except NeedsReview as exc:
            if exc.split_of:
                split_lines.append((exc.split_of, str(exc)))
            else:
                needs_review.append(str(exc))
            parsed = None
        if parsed is None:
            counts["orders_skipped"] += 1
        elif ask := in_question(parsed["ticker"]):
            ask["broker"]["trades"] += 1
            counts["orders_skipped"] += 1
        else:
            hid = holding(parsed["ticker"], parsed.get("name"), parsed.get("currency"))
            by_holding[hid].append(parsed)

    for hid, trades in by_holding.items():
        conflict = _settle_typed_trades(hid, trades, broker_shares.get(hid, 0.0))
        if conflict:
            conflicts.append(conflict)
            counts["orders_skipped"] += len(trades)
            continue
        # Chronologically, with BUYs before SELLs on the same date.
        trades.sort(key=lambda o: (o["trade_date"] or "", 0 if o["side"] == "BUY" else 1,
                                   o["external_id"]))
        for o in trades:
            trade = {
                "holding_id": hid, "shares": o["shares"],
                "price_per_share": o["price_per_share"],
                "price_currency": o["price_currency"], "fx_rate": None, "fees": o["fees"],
                "note": "Trading 212", "external_id": o["external_id"], "commit": False,
            }
            if o["side"] == "BUY":
                added = repo.insert_purchase_if_new(purchase_date=o["trade_date"], **trade)
            else:
                added = repo.insert_sale_if_new(sale_date=o["trade_date"], **trade)
            if added is None:
                counts["orders_skipped"] += 1
            else:
                counts["purchases_added" if o["side"] == "BUY" else "sales_added"] += 1

    # The user's own record of a payment becomes the broker's, unless they hold the share
    # at another broker as well, which pays the same dividend on the same day.
    held_back = {c["holding_id"] for c in conflicts}
    elsewhere = held_back | {h["id"] for h in repo.list_holdings() if _kept_both(h["id"])}
    matched: list[dict] = []
    alike: dict[str, list[str]] = defaultdict(list)
    # Oldest first, so equal payments pair up in order with the ones typed in.
    payments = []
    for raw in dividends:
        try:
            parsed = _parse_dividend_item(raw)
        except NeedsReview as exc:
            needs_review.append(str(exc))
            parsed = None
        if parsed is None or in_question(parsed["ticker"]):
            counts["dividends_skipped"] += 1
        else:
            payments.append(parsed)
    for parsed in sorted(payments, key=lambda p: p["pay_date"] or ""):
        hid, paid = holding(parsed["ticker"]), parsed["pay_date"]
        mine = None
        if paid and not repo.dividend_external_id_exists(parsed["external_id"]):
            mine = repo.typed_record_of(hid, paid, parsed["amount_received_gbp"],
                                        any_amount=hid in elsewhere)
        if mine and hid in held_back:  # which it is depends on the answer
            counts["dividends_skipped"] += 1
            continue
        if mine and hid in elsewhere:
            alike[parsed["ticker"]].append(paid)
        elif mine:
            matched.append({**mine, "paid": paid, "now": parsed["amount_received_gbp"]})
        added = repo.insert_dividend_if_new(
            holding_id=hid,
            pay_date=parsed["pay_date"],
            amount_per_share=parsed["amount_per_share"],
            currency=parsed["currency"],
            source="manual",
            status="received",
            shares_at_record=parsed["shares_at_record"],
            amount_received_gbp=parsed["amount_received_gbp"],
            note="Trading 212",
            external_id=parsed["external_id"],
            adopt=hid not in elsewhere,
            commit=False,
        )
        counts["dividends_added" if added is not None else "dividends_skipped"] += 1
    matched += repo.merge_doubled_dividends(account_type, elsewhere)
    for ticker, days in alike.items():
        many = f"{len(days)} dividends, the latest" if len(days) > 1 else "a dividend"
        needs_review.append(
            f"{ticker}: Trading 212 paid {many} on {max(days)}, near one you typed in, and both are "
            "counted. If yours is the same money, delete it under Manage")

    # Interest the user typed in stays as it is: the broker's starts after it.
    typed = [i["paid_date"] for i in repo.list_interest(account_type) if not i["external_id"]]
    for raw in transactions:
        try:
            parsed = _parse_interest_item(raw)
        except NeedsReview as exc:
            needs_review.append(str(exc))
            continue
        if parsed and (not typed or parsed["paid_date"] > max(typed)):
            added = repo.add_interest(account_type=account_type, note="Trading 212", **parsed)
            counts["interest_added"] += added is not None

    conflicts += [q for q in asking.values() if q]
    needs_review += _counted_twice(account_type)
    if broker_shares:  # what was bought there and isn't held any more has been sold
        for h in repo.list_holdings():
            if (h["account_type"] == account_type and h["id"] not in broker_shares
                    and not _typed_trades(h["id"]) and repo.list_purchases(holding_id=h["id"])):
                broker_shares[h["id"]] = 0.0
    return {**counts, "needs_review": needs_review, "conflicts": conflicts,
            "dividends_matched": _changed_by_matching(matched),
            "_split_lines": split_lines,
            "_broker_shares": {h: n for h, n in broker_shares.items() if h not in held_back}}


# --------------------------------------------------------------------------- #
# Trades the user typed in before (or alongside) the sync
# --------------------------------------------------------------------------- #

# How far a typed trade may be from the broker's record of it.
_MATCH_DAYS = 3
_MATCH_SHARES = 0.005


def _choice_key(holding_id: int) -> str:
    return f"t212:trades:{holding_id}"


def _apart_key(holding_id: int) -> str:
    return f"t212:apart:{holding_id}"


def _kept_both(holding_id: int) -> bool:
    """Did the user say that they hold this at another broker as well?"""
    return repo.get_meta(_choice_key(holding_id)) == "both"


def _changed_by_matching(matched: list[dict]) -> list[dict]:
    """The dividends the user typed whose amount is now the broker's, to tell them."""
    out = []
    for m in matched:
        h = repo.get_holding(m["holding_id"]) or {}
        if m["amount"] is not None and abs(m["amount"] - m["now"]) >= 0.02:
            out.append({"ticker": h.get("ticker"), "account_type": h.get("account_type"),
                        "pay_date": m["paid"], "was_gbp": round(m["amount"], 2),
                        "now_gbp": round(m["now"], 2)})
    return out


def _broker_trades(holding_id: int) -> list[dict]:
    """The holding's trades that came from the broker, as `_same_trade` wants them."""
    return ([{**p, "side": "BUY", "trade_date": p["purchase_date"]}
             for p in repo.list_purchases(holding_id=holding_id) if p["external_id"]]
            + [{**s, "side": "SELL", "trade_date": s["sale_date"]}
               for s in repo.list_sales(holding_id=holding_id) if s["external_id"]])


def _typed_elsewhere(ticker: str, account_type: str) -> dict | None:
    """The holding of a share that is new to this account and that the user typed in under
    the other one. Nothing in the API can say whether that is a slip or a second holding,
    so it is asked before anything is imported."""
    if repo.get_holding_by_ticker(ticker, account_type):
        return None
    for other in _API_ACCOUNTS:
        h = repo.get_holding_by_ticker(ticker, other)
        if (h and _typed_trades(h["id"]) and not _broker_trades(h["id"])
                and not repo.get_meta(_apart_key(h["id"]))):
            return h
    return None


def _counted_twice(account_type: str) -> list[str]:
    """Holdings here whose very trades are typed in under the other account too, as earlier
    versions could leave them. Said at every sync until one of the two is gone."""
    lines = []
    everything = {(h["ticker"], h["account_type"]): h["id"] for h in repo.list_holdings()}
    for (ticker, kind), hid in everything.items():
        for other in _API_ACCOUNTS:
            twin = everything.get((ticker, other))
            if kind != account_type or other == kind or twin is None or repo.get_meta(_apart_key(twin)):
                continue
            mine, theirs = _typed_trades(twin), _broker_trades(hid)
            if mine and not _broker_trades(twin) and all(any(_same_trade(m, t) for t in theirs) for m in mine):
                lines.append(f"{ticker} is counted twice: the trades you typed in under {other} are "
                             f"the ones Trading 212 has in your {kind}. Delete yours under {other}")
    return lines


def _typed_trades(holding_id: int) -> list[dict]:
    """The holding's trades with no broker id, each with its `side`."""
    return ([{**p, "side": "BUY", "date": p["purchase_date"]}
             for p in repo.list_purchases(holding_id=holding_id) if not p["external_id"]]
            + [{**s, "side": "SELL", "date": s["sale_date"]}
               for s in repo.list_sales(holding_id=holding_id) if not s["external_id"]])


def _same_trade(mine: dict, theirs: dict) -> bool:
    if (mine["side"] != theirs["side"]
            or abs(mine["shares"] - theirs["shares"]) > max(1e-4, _MATCH_SHARES * theirs["shares"])):
        return False
    a, b = parse_date(mine["date"]), parse_date(theirs["trade_date"])
    return a is None or b is None or abs((a - b).days) <= _MATCH_DAYS


def _tally(trades: list[dict]) -> dict:
    net = sum(t["shares"] if t["side"] == "BUY" else -t["shares"] for t in trades)
    return {"trades": len(trades), "shares": round(net, 6)}


def _are_the_missing_shares(holding_id: int, typed: list[dict], broker: list[dict],
                            position: float) -> bool:
    """Do these typed trades explain why the broker holds more, or fewer, shares than its
    own trades add up to? Then they are a transfer or a spin-off, which its history leaves
    out, and belong beside its trades."""
    def total(trades: list[dict]) -> float:
        def side(s: str, day: str) -> list[dict]:
            return [{"shares": t["shares"], "price_per_share": 0.0, day: t.get("trade_date") or t.get("date")}
                    for t in trades if t["side"] == s]
        return splits.net_shares(*splits.restate(
            side("BUY", "purchase_date"), side("SELL", "sale_date"), repo.list_splits(holding_id)))
    theirs = [*_broker_trades(holding_id), *broker]
    return abs(total(theirs + typed) - position) <= 1e-4 < abs(total(theirs) - position)


def _settle_typed_trades(holding_id: int, broker: list[dict], position: float) -> dict | None:
    """Make room for the broker's trades in a holding the user has typed trades for.

    A typed trade that is one of the broker's becomes that record, with the broker's
    figures. Others may stay if they make the count equal the broker's (`position`), or if
    the user has chosen (see `choose_trades`). Otherwise return the conflict to show;
    nothing of the holding is imported."""
    mine = _typed_trades(holding_id)
    choice = repo.get_meta(_choice_key(holding_id))
    if not mine or choice == "both":
        return None
    if choice == "broker":
        repo.set_meta(f"replaced_trades:{holding_id}", json.dumps(mine))  # so it can be undone
        for t in mine:
            repo.delete_trade(t["side"], t["id"])
        repo.delete_meta(_choice_key(holding_id))
        return None
    new = [o for o in broker if not repo.trade_external_id_exists(o["external_id"])]
    if not new:
        return None
    left, pairs, others = list(new), [], []
    for t in mine:
        match = next((o for o in left if _same_trade(t, o)), None)
        if match is None:
            others.append(t)
        else:
            left.remove(match)
            pairs.append((t, match))
    if not others or _are_the_missing_shares(holding_id, others, new, position):
        for t, o in pairs:
            repo.adopt_trade(t["side"], t["id"], o)
        return None
    h = repo.get_holding(holding_id) or {}
    return {
        "kind": "trades", "holding_id": holding_id, "ticker": h.get("ticker"),
        "account_type": h.get("account_type"), "yours": _tally(mine), "broker": _tally(broker),
    }


def choose_trades(holding_id: int, use: str) -> None:
    """Settle a conflict at the next sync. "broker": replace the typed trades with
    Trading 212's. "both": keep them, as shares held somewhere else as well."""
    if use not in ("broker", "both"):
        raise ValueError("use must be broker or both")
    h = repo.get_holding(holding_id) or {}
    repo.set_meta(_choice_key(holding_id), use)
    repo.reread_broker_history(h.get("account_type") or "")
    repo.commit()


def choose_account(holding_id: int, use: str) -> None:
    """Answer for a share typed in under one account that the broker has in the other.
    "move": yours belongs in the broker's account. "apart": they are two holdings."""
    h = repo.get_holding(holding_id) or {}
    other = {"GIA": "ISA", "ISA": "GIA"}.get(h.get("account_type") or "")
    if use not in ("move", "apart") or other is None:
        raise ValueError("this holding can't be moved")
    if use == "apart":
        repo.set_meta(_apart_key(holding_id), "1")
    else:
        if (other not in synced_accounts() or _broker_trades(holding_id)
                or repo.get_holding_by_ticker(h["ticker"], other)):
            raise ValueError(f"{h['ticker']} can't be moved to your {other}: sync again to see why")
        repo.update_holding(holding_id, {"account_type": other})
    repo.reread_broker_history(other)
    repo.commit()


def _reconcile(broker_shares: dict[int, float]) -> tuple[list[dict], list[dict]]:
    """Compare share counts with the broker's. A difference that a published share split
    explains exactly is settled by recording it. Returns those splits, and the holdings
    that still differ: a spin-off, a transfer in, or shares held elsewhere too."""
    recorded, differ = [], []
    for hid, broker in broker_shares.items():
        held = splits.net_shares(*splits.trades(hid))
        if abs(held - broker) <= 1e-4:
            continue
        holding = repo.get_holding(hid) or {}
        found = [] if _kept_both(hid) else splits.explaining(hid, broker)
        for s in found:
            recorded.append({"ticker": holding.get("ticker"), "account_type": holding.get("account_type"),
                             **splits.record(holding, s["split_date"], s["new_shares"],
                                             s["old_shares"], source="t212")})
        if not found and max(held, broker) > 1e-4:
            differ.append({"ticker": holding.get("ticker"),
                           "vigil_shares": round(max(held, 0.0), 6),
                           "broker_shares": round(broker, 6)})
    return recorded, sorted(differ, key=lambda m: m["ticker"] or "")
