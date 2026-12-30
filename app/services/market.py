"""All raw yfinance access lives here, normalised and defensively wrapped.

Centralising the fragile external calls means the rest of the app speaks in
clean dicts and never touches a pandas Series or a yfinance schema quirk. The
caching/DB orchestration lives in the per-domain service modules (fx, prices,
dividends, news), which call into this module.

Everything here raises `MarketDataError` on hard failure (caught upstream so a
flaky yfinance never 500s a request); soft-missing fields just come back None.
"""
from __future__ import annotations

import html
import logging
import math
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from statistics import median
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

try:
    import yfinance as yf
except Exception as exc:  # pragma: no cover - import guard for envs w/o yfinance
    yf = None
    _IMPORT_ERROR = exc

try:  # hardened XML parser for third-party feeds; guarded like yfinance
    from defusedxml import ElementTree as SafeET
except Exception:  # pragma: no cover
    SafeET = None


FREQUENCY_MULTIPLIER = {"monthly": 12, "quarterly": 4, "semiannual": 2, "annual": 1}


class MarketDataError(Exception):
    """Raised when yfinance cannot provide usable data for a symbol."""


def _require_yf():
    if yf is None:  # pragma: no cover
        raise MarketDataError(f"yfinance unavailable: {_IMPORT_ERROR}")
    return yf


def make_ticker(symbol: str):
    return _require_yf().Ticker(symbol.upper())


def _ts_to_date(value) -> str | None:
    """Convert a unix timestamp / datetime / date-ish value to 'YYYY-MM-DD'."""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d")
        if isinstance(value, str):
            # ISO-ish strings from the newer news schema, e.g. 2026-06-19T12:00:00Z
            return value[:10]
        if hasattr(value, "strftime"):
            return value.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _fast_info_value(fast_info, *keys):
    for key in keys:
        try:
            val = fast_info[key]
            if val is not None:
                return val
        except (KeyError, TypeError, AttributeError, IndexError):
            pass
        attr = key.replace(" ", "_")
        if hasattr(fast_info, attr):
            try:
                val = getattr(fast_info, attr)
                if val is not None:
                    return val
            except Exception:
                pass
    return None


def _safe_info(ticker) -> dict:
    """`ticker.info` can be slow or raise; return {} on any failure."""
    for getter in ("get_info", None):
        try:
            if getter and hasattr(ticker, getter):
                info = getattr(ticker, getter)()
            else:
                info = ticker.info
            if isinstance(info, dict):
                return info
        except Exception as exc:  # noqa: BLE001 - yfinance throws many things
            logger.debug("info fetch failed: %s", exc)
            continue
    return {}


def _finite_positive(value) -> float | None:
    """`value` as a float if it is a finite number > 0, else None.

    yfinance returns NaN for some illiquid/delisted symbols, and `nan <= 0` is
    False, so a plain `<= 0` guard lets NaN through into the cache and out to
    the browser as invalid JSON.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


# --------------------------------------------------------------------------- #
# Quotes
# --------------------------------------------------------------------------- #

def fetch_quote(symbol: str) -> dict:
    """Return {price_usd, name, currency}. Raises MarketDataError if no price.

    `name` is only set when the slow `info` call was needed anyway: the dividend
    meta supplies it otherwise, so a routine price refresh is one request."""
    ticker = make_ticker(symbol)
    price = None
    currency = None
    try:
        fast = ticker.fast_info
        price = _finite_positive(
            _fast_info_value(fast, "last_price", "lastPrice", "last_trade"))
        currency = _fast_info_value(fast, "currency")
    except Exception as exc:  # noqa: BLE001
        logger.debug("fast_info failed for %s: %s", symbol, exc)

    info = {}
    if price is None or currency is None:
        info = _safe_info(ticker)
        if price is None:
            price = (_finite_positive(info.get("currentPrice"))
                     or _finite_positive(info.get("regularMarketPrice"))
                     or _finite_positive(info.get("previousClose")))
        currency = currency or info.get("currency")

    # Reject missing, non-positive and non-finite prices (a bogus 0.0 or NaN
    # would otherwise be cached and flow into value/gain as a real number).
    if price is None:
        raise MarketDataError(f"no valid price for {symbol}")

    return {
        "price_usd": price,
        "name": info.get("longName") or info.get("shortName"),
        "currency": currency,  # None if Yahoo didn't say: the stored one stands
    }


def fetch_fx_gbp_per_usd(symbol: str = "GBPUSD=X") -> dict:
    """`GBPUSD=X` is USD per 1 GBP; invert to GBP per 1 USD (the working rate)."""
    ticker = make_ticker(symbol)
    usd_per_gbp = None
    try:
        usd_per_gbp = _finite_positive(
            _fast_info_value(ticker.fast_info, "last_price", "lastPrice"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("fast_info failed for %s: %s", symbol, exc)
    if usd_per_gbp is None:
        info = _safe_info(ticker)
        usd_per_gbp = (_finite_positive(info.get("regularMarketPrice"))
                       or _finite_positive(info.get("previousClose")))
    if usd_per_gbp is None:
        raise MarketDataError("no FX rate for GBPUSD=X")
    return {"usd_per_gbp": usd_per_gbp, "gbp_per_usd": 1.0 / usd_per_gbp}


def fetch_rate_to_gbp(currency: str) -> dict:
    """GBP per one unit of another currency, e.g. EUR via `EURGBP=X`."""
    ticker = make_ticker(f"{currency}GBP=X")
    rate = None
    try:
        rate = _finite_positive(
            _fast_info_value(ticker.fast_info, "last_price", "lastPrice"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("fast_info failed for %s: %s", currency, exc)
    if rate is None:
        info = _safe_info(ticker)
        rate = (_finite_positive(info.get("regularMarketPrice"))
                or _finite_positive(info.get("previousClose")))
    if rate is None:
        raise MarketDataError(f"no FX rate for {currency}")
    return {"gbp_per_unit": rate}


def fetch_price_history(symbol: str, period: str = "1mo") -> list[dict]:
    """Daily closes for a symbol over `period` (yfinance period string), in the
    instrument's native quote currency: [{date, close}] oldest→newest."""
    ticker = make_ticker(symbol)
    try:
        hist = ticker.history(period=period)
    except Exception as exc:  # noqa: BLE001
        raise MarketDataError(f"price history failed for {symbol}: {exc}") from exc
    out: list[dict] = []
    if hist is None or len(hist) == 0:
        return out
    try:
        closes = hist["Close"]
    except Exception:  # noqa: BLE001
        return out
    for ts, value in closes.items():
        d = _ts_to_date(ts)
        c = _finite_positive(value)
        if d is None or c is None:  # skip NaN / non-positive
            continue
        out.append({"date": d, "close": c})
    return out


def fetch_fx_on_date(date_str: str) -> dict:
    """GBP-per-USD on (or just after) a specific date via GBPUSD=X history.

    Uses a small forward window so weekends/holidays resolve to the next
    trading day. Raises MarketDataError if no data is available.
    """
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d")
    except (ValueError, TypeError) as exc:
        raise MarketDataError(f"bad date for FX: {date_str}") from exc
    ticker = make_ticker("GBPUSD=X")
    start = d.strftime("%Y-%m-%d")
    end = (d + timedelta(days=6)).strftime("%Y-%m-%d")
    try:
        hist = ticker.history(start=start, end=end)
    except Exception as exc:  # noqa: BLE001
        raise MarketDataError(f"fx history failed for {date_str}: {exc}") from exc
    if hist is None or len(hist) == 0:
        raise MarketDataError(f"no fx data for {date_str}")
    try:
        closes = list(hist["Close"])
    except Exception as exc:  # noqa: BLE001
        raise MarketDataError(f"fx parse failed for {date_str}: {exc}") from exc
    # First usable close on/after the date (a NaN bar must not become the rate).
    usd_per_gbp = next(
        (c for c in map(_finite_positive, closes) if c is not None), None)
    if usd_per_gbp is None:
        raise MarketDataError(f"no valid fx for {date_str}")
    return {"usd_per_gbp": usd_per_gbp, "gbp_per_usd": 1.0 / usd_per_gbp,
            "as_of": start}


# --------------------------------------------------------------------------- #
# Dividends
# --------------------------------------------------------------------------- #

def _infer_frequency(ex_dates_sorted: list[str]) -> str | None:
    """Infer payout cadence from spacing of recent ex-dividend dates."""
    if len(ex_dates_sorted) < 2:
        return None
    days = []
    parsed = []
    for d in ex_dates_sorted[-6:]:
        try:
            parsed.append(datetime.strptime(d, "%Y-%m-%d"))
        except (ValueError, TypeError):
            continue
    for a, b in zip(parsed, parsed[1:], strict=False):
        days.append(abs((b - a).days))
    if not days:
        return None
    gap = median(days)
    if gap <= 45:
        return "monthly"
    if gap <= 135:
        return "quarterly"
    if gap <= 270:
        return "semiannual"
    return "annual"


def fetch_dividend_history(symbol: str, limit: int = 40) -> list[dict]:
    """Historical ex-dividends as [{ex_date, amount_per_share}], oldest→newest."""
    return _dividends_of(make_ticker(symbol), symbol, limit)


def _dividends_of(ticker, symbol: str, limit: int = 40) -> list[dict]:
    try:
        series = ticker.dividends
    except Exception as exc:  # noqa: BLE001
        raise MarketDataError(f"dividend history failed for {symbol}: {exc}") from exc
    out = []
    if series is None:
        return out
    try:
        items = list(series.items())
    except Exception:  # noqa: BLE001
        return out
    for ts, amount in items:
        ex_date = _ts_to_date(ts)
        amt = _finite_positive(amount)
        if ex_date is None or amt is None:
            continue
        out.append({"ex_date": ex_date, "amount_per_share": amt})
    out.sort(key=lambda r: r["ex_date"])
    return out[-limit:]


def fetch_splits(symbol: str) -> list[dict]:
    """Past splits as [{date, ratio}], oldest first: 3.0 for 3 for 1, 0.125 for 1 for 8.
    Includes price adjustments that aren't splits (see services/splits.py)."""
    return _splits_of(make_ticker(symbol), symbol)


def _splits_of(ticker, symbol: str) -> list[dict]:
    try:
        items = list(ticker.splits.items())
    except Exception as exc:  # noqa: BLE001
        raise MarketDataError(f"split history failed for {symbol}: {exc}") from exc
    rows = [{"date": _ts_to_date(ts), "ratio": _finite_positive(ratio)} for ts, ratio in items]
    return sorted((r for r in rows if r["date"] and r["ratio"]), key=lambda r: r["date"])


def _rate_in_pence(rate: float, history: list[dict]) -> float:
    """Yahoo's yearly rate for a share quoted in pence, in pence.

    Yahoo sends that rate in pounds while the payments are in pence. The last
    year's payments settle which it is, in case Yahoo ever changes this.
    """
    since = (datetime.now(timezone.utc).date() - timedelta(days=365)).isoformat()
    paid = sum(r["amount_per_share"] for r in history if r["ex_date"] > since)
    if paid > 0 and rate > paid / 10:
        return rate
    return rate * 100


def fetch_dividend_meta(symbol: str) -> dict:
    """Forward-looking dividend info from `info`:
    {annual_dividend_usd, annual_dividend_source, upcoming_ex_date,
     upcoming_pay_date, last_amount_per_share, name, history}.
    Falls back to trailing-12m sum of history for the annual figure.
    """
    ticker = make_ticker(symbol)
    info = _safe_info(ticker)

    # A 0 dividendRate (a yfinance quirk for some real payers) means "no data"
    # and must NOT short-circuit the trailing-12m fallback below.
    annual = _finite_positive(info.get("dividendRate"))
    source = "info.dividendRate"
    if annual is None:
        annual = _finite_positive(info.get("trailingAnnualDividendRate"))
        source = "info.trailingAnnualDividendRate"

    history: list[dict] = []
    history_ok = True
    try:
        history = _dividends_of(ticker, symbol)
    except MarketDataError:
        history_ok = False
    try:
        splits = _splits_of(ticker, symbol)  # yfinance has them from the same download
    except MarketDataError:
        splits = None

    frequency = _infer_frequency([r["ex_date"] for r in history])

    if annual is not None and info.get("currency") in ("GBp", "GBX"):
        annual = _rate_in_pence(annual, history)

    if annual is None and history:
        today = datetime.now(timezone.utc).date()
        # Strict trailing-365-day window, and cap to the cadence so a drifting
        # quarterly payer can't contribute a 5th payment (~25% overstatement).
        cap = FREQUENCY_MULTIPLIER.get(frequency or "quarterly", 4)
        in_window = []
        for row in history:
            try:
                d = datetime.strptime(row["ex_date"], "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue
            delta = (today - d).days
            if 0 <= delta < 365:
                in_window.append(row["amount_per_share"])
        ttm = sum(in_window[-cap:])  # history is oldest->newest
        if ttm > 0:
            annual = ttm
            source = "history.ttm"

    last_amount = history[-1]["amount_per_share"] if history else None

    return {
        "annual_dividend_usd": float(annual) if annual is not None else None,
        "annual_dividend_source": source if annual is not None else None,
        "upcoming_ex_date": _ts_to_date(info.get("exDividendDate")),
        "upcoming_pay_date": _ts_to_date(info.get("dividendDate")),
        "last_amount_per_share": last_amount,
        "frequency": frequency,
        # Native currency of the dividend amounts (GBp for UK trusts, USD for US
        # stocks). Amounts share the quote currency; the calc engine converts.
        "currency": info.get("currency"),
        "country": info.get("country"),  # decides whether US tax is withheld
        # False when Yahoo's `info` call failed: currency/sector/upcoming dates
        # are then missing, so the caller caches this result only briefly.
        "info_ok": bool(info),
        "name": info.get("longName") or info.get("shortName"),
        # Kept with the meta so one refresh doesn't download it twice; None when
        # the download failed (an empty list means "never paid a dividend").
        "history": history if history_ok else None,
        "splits": splits,
        # GICS-ish sector for allocation/concentration (nullable).
        "sector": info.get("sector"),
    }


# --------------------------------------------------------------------------- #
# News (handles both the legacy flat schema and the 2024+ nested schema)
# --------------------------------------------------------------------------- #

def _ts_to_iso(value) -> str | None:
    """Full-precision ISO-8601 timestamp for sorting (vs date-only display)."""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        if isinstance(value, str):
            return value
        if hasattr(value, "isoformat"):
            return value.isoformat()
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _safe_news_link(url) -> str | None:
    """Only allow http/https links (defence-in-depth against javascript:/data:)."""
    if not isinstance(url, str) or not url:
        return None
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return None
    return url if scheme in ("http", "https") else None


def _normalise_news_item(item: dict, symbol: str) -> dict | None:
    if not isinstance(item, dict):
        return None

    # Newer yfinance nests everything under "content".
    content = item.get("content") if isinstance(item.get("content"), dict) else None
    if content:
        title = content.get("title")
        link = None
        cu = content.get("canonicalUrl") or content.get("clickThroughUrl")
        if isinstance(cu, dict):
            link = cu.get("url")
        link = link or content.get("link")
        provider = content.get("provider")
        publisher = (provider.get("displayName")
                     if isinstance(provider, dict) else None)
        raw_ts = content.get("pubDate") or content.get("displayTime")
    else:
        # Legacy flat schema.
        title = item.get("title")
        link = item.get("link")
        publisher = item.get("publisher")
        raw_ts = item.get("providerPublishTime")

    link = _safe_news_link(link)
    if not title or not link:
        return None
    return {
        "ticker": symbol.upper(),
        "title": title,
        "link": link,
        "publisher": publisher,
        "published": _ts_to_date(raw_ts),
        "published_ts": _ts_to_iso(raw_ts),
    }


# Yahoo Finance's per-ticker RSS headline feed. yfinance's own news endpoint
# (finance.yahoo.com/xhr/ncp) returns HTTP 404 (seen 2026-10-06), which
# yfinance silently turns into an empty list — so RSS is the primary source.
_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"
_RSS_MAX_BYTES = 2_000_000
_RSS_TIMEOUT = (5, 10)  # (connect, read) seconds
_RSS_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; VigilCapital/1.0)"}
_MAX_TITLE = 300


def _rfc822_to_iso(value) -> str | None:
    """RSS pubDate ('Tue, 06 Oct 2026 17:30:03 +0000') -> ISO-8601 UTC."""
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _publisher_from_link(link: str) -> str | None:
    host = (urlsplit(link).hostname or "").lower()
    return host.removeprefix("www.") or None


def parse_rss_news(body: bytes, symbol: str, limit: int = 10) -> list[dict]:
    """Normalise an RSS 2.0 feed into news items (the same shape as
    `_normalise_news_item`). Parsed with defusedxml, so entity-expansion and
    DTD tricks in a hostile feed raise instead of being processed."""
    if SafeET is None:
        raise MarketDataError("defusedxml unavailable")
    try:
        root = SafeET.fromstring(body)
    except Exception as exc:  # noqa: BLE001 - malformed XML or a blocked trick
        raise MarketDataError(
            f"bad news feed for {symbol}: {type(exc).__name__}") from exc
    out: list[dict] = []
    for item in root.findall("./channel/item"):
        title = html.unescape((item.findtext("title") or "").strip())[:_MAX_TITLE]
        link = _safe_news_link((item.findtext("link") or "").strip())
        if not title or not link:
            continue
        ts = _rfc822_to_iso(item.findtext("pubDate"))
        publisher = (item.findtext("source") or "").strip() or _publisher_from_link(link)
        out.append({
            "ticker": symbol.upper(), "title": title, "link": link,
            "publisher": publisher, "published": ts[:10] if ts else None,
            "published_ts": ts,
        })
        if len(out) >= limit:
            break
    return out


def fetch_news_rss(symbol: str, limit: int = 10) -> list[dict]:
    """Headlines for one ticker from Yahoo Finance's RSS feed."""
    import requests  # ships with yfinance; imported lazily to keep tests stdlib

    region = "GB" if symbol.upper().endswith(".L") else "US"
    params = {"s": symbol.upper(), "region": region, "lang": f"en-{region}"}
    try:
        with requests.get(_RSS_URL, params=params, headers=_RSS_HEADERS,
                          timeout=_RSS_TIMEOUT, stream=True) as resp:
            resp.raise_for_status()
            body = resp.raw.read(_RSS_MAX_BYTES + 1, decode_content=True)
    except Exception as exc:  # noqa: BLE001 - network/HTTP errors
        raise MarketDataError(
            f"news feed failed for {symbol}: {type(exc).__name__}") from exc
    if len(body) > _RSS_MAX_BYTES:
        raise MarketDataError(f"news feed for {symbol} is too large")
    return parse_rss_news(body, symbol, limit)


def fetch_news(symbol: str, limit: int = 10) -> list[dict]:
    """Headlines for one ticker: Yahoo's RSS feed first, then yfinance's news
    API as a fallback (dead upstream today, kept in case Yahoo restores it)."""
    try:
        items = fetch_news_rss(symbol, limit)
        if items:
            return items
    except MarketDataError as exc:
        logger.info("RSS news unavailable for %s: %s", symbol, exc)
    return _fetch_news_yfinance(symbol, limit)


def _fetch_news_yfinance(symbol: str, limit: int = 10) -> list[dict]:
    ticker = make_ticker(symbol)
    try:
        raw = ticker.news
    except Exception as exc:  # noqa: BLE001
        raise MarketDataError(f"news failed for {symbol}: {exc}") from exc
    if not raw:
        return []
    out = []
    for item in raw[: limit * 2]:
        norm = _normalise_news_item(item, symbol)
        if norm:
            out.append(norm)
    return out[:limit]
