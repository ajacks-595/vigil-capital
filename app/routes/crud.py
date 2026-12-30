"""Mutation endpoints for holdings, purchase tranches, and dividend records."""
from __future__ import annotations

import logging
import sqlite3

from flask import Blueprint, request

from .. import cache
from .. import repository as repo
from ..core.portfolio import first_oversell, parse_date
from ..services import dashboard, splits
from ..services import fx as fx_service
from ..services import prices as price_service
from ..services.accounts import LABELS
from ..services.dividends import sync_holding
from ..validation import (
    ACCOUNT_TYPES,
    BOOKS,
    DIVIDEND_MAX_FUTURE_DAYS,
    DIVIDEND_STATUSES,
    FREQUENCIES,
    TICKER_RE,
    TRADE_MAX_FUTURE_DAYS,
    latest_date,
    listing_currency,
    norm_price_currency,
    norm_quote_currency,
    parse_number,
    valid_date,
)
from .api import api_error, api_ok

logger = logging.getLogger(__name__)

bp = Blueprint("crud", __name__, url_prefix="/api")

_MAX_NOTE = 2000


class InvalidInput(ValueError):
    """A validation failure; its message is returned to the client as a 400."""


@bp.errorhandler(InvalidInput)
def _invalid_input(exc: InvalidInput):
    return api_error(str(exc), 400)


# --------------------------------------------------------------------------- #
# Field parsers (raise InvalidInput → 400)
# --------------------------------------------------------------------------- #

def _payload() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _number(p: dict, key: str, *, required: bool = False, positive: bool = False,
            minimum: float | None = None, maximum: float | None = None):
    """Finite number from `p[key]`; None when absent/blank (unless required)."""
    raw = p.get(key)
    if raw is None or raw == "":
        if required:
            raise InvalidInput(f"{key} is required")
        return None
    v = parse_number(raw)
    if v is None:
        raise InvalidInput(f"{key} must be a number")
    if positive and v <= 0:
        raise InvalidInput(f"{key} must be > 0")
    if minimum is not None and v < minimum:
        raise InvalidInput(f"{key} must be >= {minimum:g}")
    if maximum is not None and v > maximum:
        raise InvalidInput(f"{key} must be <= {maximum:g}")
    return v


def _date(p: dict, key: str, *, max_future_days: int, required: bool = False):
    raw = p.get(key)
    if raw is None or raw == "":
        if required:
            raise InvalidInput(f"{key} is required (YYYY-MM-DD)")
        return None
    if not valid_date(raw, max_future_days):
        raise InvalidInput(
            f"{key} must be a YYYY-MM-DD date from 1970-01-01 to "
            f"{latest_date(max_future_days).isoformat()}")
    return str(raw)


def _text(p: dict, key: str):
    raw = p.get(key)
    if raw is None or raw == "":
        return None
    s = str(raw)
    if len(s) > _MAX_NOTE:
        raise InvalidInput(f"{key} is too long (max {_MAX_NOTE} characters)")
    return s


def _price_currency(p: dict) -> str:
    cur = norm_price_currency(p.get("price_currency") or "GBP")
    if cur is None:
        raise InvalidInput("price_currency must be GBP, USD, or GBp (pence)")
    return cur


def _account_type(p: dict) -> str:
    kind = str(p.get("account_type") or "GIA").strip().upper()
    if kind not in ACCOUNT_TYPES:
        raise InvalidInput("account_type must be GIA, ISA or SIPP")
    return kind


def _already_tracked(ticker: str, account_type: str):
    return api_error(f"{ticker} is already in your {LABELS[account_type]}", 409)


def _target_fields(p: dict, fields: dict) -> None:
    """Optional target/stop (> 0), alert band and dividend tax (0-100) in `p`."""
    if "withholding_pct" in p:  # blank = work it out
        fields["withholding_pct"] = _number(p, "withholding_pct", minimum=0, maximum=100)
    for key in ("target_price", "stop_loss"):
        if key in p:
            fields[key] = _number(p, key, positive=True)
    if "alert_threshold_pct" in p:
        band = _number(p, "alert_threshold_pct", minimum=0, maximum=100)
        # Blank means "use my default" (the column doesn't allow null).
        fields["alert_threshold_pct"] = (
            band if band is not None else _default_alert_threshold())


def _resolve_fx_rate(price_currency, fx_rate, trade_date):
    """For a USD trade with a date but no explicit rate, back-fill the
    historical GBP/USD so the cost basis isn't flagged approximate. Best-effort:
    returns the original (None) if the rate can't be fetched."""
    if fx_rate is not None or price_currency != "USD" or not trade_date:
        return fx_rate
    try:
        return fx_service.get_fx_on_date(trade_date)
    except Exception:  # noqa: BLE001
        return fx_rate


def _rate_after_edit(existing: dict, fields: dict, date_key: str) -> dict:
    """The edited fields, with the exchange rate they now need: a USD trade whose date or
    currency changed gets the new day's rate, unless the edit gives one."""
    now = {**existing, **fields}
    if now["price_currency"] != "USD":
        return {**fields, "fx_rate": None}
    if fields.get("fx_rate") is not None or all(
            now[k] == existing[k] for k in ("price_currency", date_key)):
        return fields
    return {**fields, "fx_rate": _resolve_fx_rate("USD", None, now[date_key])}


def _default_alert_threshold() -> float:
    v = parse_number(repo.get_setting("alert_threshold_pct", 5.0))
    return v if v is not None and 0 <= v <= 100 else 5.0


# --------------------------------------------------------------------------- #
# Holdings
# --------------------------------------------------------------------------- #

@bp.post("/holdings")
def create_holding():
    p = _payload()
    ticker = str(p.get("ticker", "")).strip().upper()
    if not TICKER_RE.match(ticker):
        return api_error("invalid or missing ticker")
    account_type = _account_type(p)
    if repo.get_holding_by_ticker(ticker, account_type):
        return _already_tracked(ticker, account_type)

    book = str(p.get("book") or "dividend").strip().lower()
    if book not in BOOKS:
        return api_error("book must be swing or dividend")

    targets: dict = {}
    _target_fields(p, targets)
    threshold = targets.get("alert_threshold_pct")
    if threshold is None:
        threshold = _default_alert_threshold()
    notes = _text(p, "notes")

    # Validate the optional opening tranche BEFORE creating the holding, so an
    # invalid tranche can never leave behind an orphan (zero-purchase) holding.
    opening = (_trade_fields(p, "purchase_date", partial=False)
               if p.get("shares") not in (None, "") else None)

    # Best-effort name + native quote currency + sector lookup (non-fatal if
    # yfinance is down). Currency tells the calc engine how to convert to GBP.
    name = sector = None
    quote_currency = listing_currency(ticker)
    try:
        m = price_service.get_market(ticker)
        name = m.get("name")
        quote_currency = m.get("currency") or quote_currency
        sector = m.get("sector")
    except Exception:  # noqa: BLE001
        logger.debug("market lookup failed for new holding %s", ticker)

    try:
        holding_id = repo.create_holding(
            ticker=ticker, name=name, currency=quote_currency, sector=sector,
            account_type=account_type, book=book,
            target_price=targets.get("target_price"),
            stop_loss=targets.get("stop_loss"), alert_threshold_pct=threshold,
            withholding_pct=targets.get("withholding_pct"), notes=notes,
        )
    except sqlite3.IntegrityError:  # added by another request since the check
        repo.rollback()
        return _already_tracked(ticker, account_type)

    # Optional opening tranche (validated above). Roll back the holding if the
    # tranche insert unexpectedly fails, so we never persist an orphan.
    if opening:
        try:
            opening["fx_rate"] = _resolve_fx_rate(
                opening["price_currency"], opening["fx_rate"],
                opening["purchase_date"])
            repo.create_purchase(holding_id=holding_id, **opening)
        except Exception as exc:  # noqa: BLE001
            repo.delete_holding(holding_id)
            logger.warning("opening tranche failed for %s: %s", ticker, exc)
            return api_error("could not create opening purchase")

    # Populate dividend schedule in the background-ish (best effort).
    try:
        sync_holding(holding_id, ticker, fallback_currency=quote_currency)
    except Exception as exc:  # noqa: BLE001
        logger.debug("initial dividend sync failed for %s: %s", ticker, exc)

    return api_ok(repo.get_holding(holding_id), 201)


@bp.put("/holdings/<int:holding_id>")
def update_holding(holding_id: int):
    existing = repo.get_holding(holding_id)
    if not existing:
        return api_error("holding not found", 404)
    p = _payload()
    fields: dict = {}
    if "account_type" in p:
        fields["account_type"] = _account_type(p)
    kind = fields.get("account_type", existing["account_type"])
    # Ticker correction (e.g. BRSC -> BRSC.L for the LSE listing). Re-fetches the
    # native quote currency/name so a US->UK correction reprices correctly, and
    # drops the old symbol's cached quote/dividend entries.
    if "ticker" in p:
        new_ticker = str(p.get("ticker", "")).strip().upper()
        if not TICKER_RE.match(new_ticker):
            return api_error("invalid ticker")
        if new_ticker != existing["ticker"]:
            if repo.get_holding_by_ticker(new_ticker, kind):
                return _already_tracked(new_ticker, kind)
            fields["ticker"] = new_ticker
            old_ticker = existing["ticker"]
            # get_market never raises: when Yahoo is down it returns Nones.
            # Only overwrite what it actually supplied, so a rename during an
            # outage can't reset a UK holding to USD or wipe its sector.
            m = price_service.get_market(new_ticker)
            for key in ("currency", "name", "sector"):
                if m.get(key):
                    fields[key] = m[key]
            if (listing := listing_currency(new_ticker)) != listing_currency(old_ticker):
                fields.setdefault("currency", listing)  # moved to another exchange
            for key in (f"price:{old_ticker}", f"divmeta:{old_ticker}",
                        f"divhist:{old_ticker}"):
                cache.delete(key)
            cache.clear_prefix(f"divsync:{old_ticker}:")
    if "name" in p:
        fields["name"] = _text(p, "name")
    if "book" in p:
        b = str(p.get("book") or "").strip().lower()
        if b not in BOOKS:
            return api_error("book must be swing or dividend")
        fields["book"] = b
    if "notes" in p:
        fields["notes"] = _text(p, "notes")
    _target_fields(p, fields)
    try:
        updated = repo.update_holding(holding_id, fields)
    except sqlite3.IntegrityError:  # that ticker is already in that account
        repo.rollback()
        return _already_tracked(fields.get("ticker", existing["ticker"]), kind)
    # After a symbol correction, the old symbol's yfinance dividend rows no
    # longer apply (and may carry the wrong native currency), so drop them and
    # repopulate under the new ticker. Manual/received rows are preserved.
    # Best effort — never fatal.
    if "ticker" in fields:
        try:
            repo.delete_yfinance_dividends(holding_id)
            sync_holding(holding_id, fields["ticker"],
                         fallback_currency=(updated or {}).get("currency"))
        except Exception as exc:  # noqa: BLE001
            logger.debug("dividend re-sync after rename failed: %s", exc)
    return api_ok(updated)


@bp.delete("/holdings/<int:holding_id>")
def delete_holding(holding_id: int):
    if not repo.delete_holding(holding_id):
        return api_error("holding not found", 404)
    return api_ok({"deleted": holding_id})


# --------------------------------------------------------------------------- #
# Purchases (tranches)
# --------------------------------------------------------------------------- #

def _trade_fields(p: dict, date_key: str, *, partial: bool,
                  date_required: bool = False) -> dict:
    """Validated purchase/sale fields present in `p`. With `partial=False`
    (create) shares and price are required; with `partial=True` (edit) only
    supplied keys are validated and returned."""
    fields: dict = {}
    if not partial or "shares" in p:
        fields["shares"] = _number(p, "shares", required=True, positive=True)
    if not partial or "price_per_share" in p:
        fields["price_per_share"] = _number(p, "price_per_share", required=True,
                                            minimum=0)
    if not partial or "price_currency" in p:
        fields["price_currency"] = _price_currency(p)
    if not partial or "fees" in p:
        fields["fees"] = _number(p, "fees", minimum=0) or 0.0
    if not partial or "fx_rate" in p:
        fields["fx_rate"] = _number(p, "fx_rate", positive=True)  # nullable
    if not partial or date_key in p:
        fields[date_key] = _date(p, date_key, required=date_required,
                                 max_future_days=TRADE_MAX_FUTURE_DAYS)
    if not partial or "note" in p:
        fields["note"] = _text(p, "note")
    return fields


@bp.post("/holdings/<int:holding_id>/purchases")
def add_purchase(holding_id: int):
    if not repo.get_holding(holding_id):
        return api_error("holding not found", 404)
    f = _trade_fields(_payload(), "purchase_date", partial=False)
    f["fx_rate"] = _resolve_fx_rate(f["price_currency"], f["fx_rate"],
                                    f["purchase_date"])
    pid = repo.create_purchase(holding_id=holding_id, **f)
    return api_ok(repo.get_purchase(pid), 201)


@bp.put("/purchases/<int:purchase_id>")
def edit_purchase(purchase_id: int):
    existing = repo.get_purchase(purchase_id)
    if not existing:
        return api_error("purchase not found", 404)
    fields = _trade_fields(_payload(), "purchase_date", partial=True)
    if "shares" in fields or "purchase_date" in fields:
        hid = existing["holding_id"]
        sales = repo.list_sales(holding_id=hid)
        if sales:
            others = [p for p in repo.list_purchases(holding_id=hid) if p["id"] != purchase_id]
            _check_no_oversell(
                hid,
                sales,
                purchases=others + [{**existing, **fields}],
                message="cannot update purchase: existing sale(s) depend on these shares",
            )
    return api_ok(repo.update_purchase(
        purchase_id, _rate_after_edit(existing, fields, "purchase_date")))


@bp.delete("/purchases/<int:purchase_id>")
def remove_purchase(purchase_id: int):
    existing = repo.get_purchase(purchase_id)
    if not existing:
        return api_error("purchase not found", 404)
    hid = existing["holding_id"]
    sales = repo.list_sales(holding_id=hid)
    if sales:
        remaining = [p for p in repo.list_purchases(holding_id=hid) if p["id"] != purchase_id]
        _check_no_oversell(
            hid,
            sales,
            purchases=remaining,
            message=(
                "cannot delete purchase: existing sale(s) depend on these shares — "
                "keep purchase tranches so realised profit can be calculated "
                "(delete the sale first if needed)"
            ),
        )
    repo.delete_purchase(purchase_id)
    return api_ok({"deleted": purchase_id})


# --------------------------------------------------------------------------- #
# Sales (disposals / partial sells)
# --------------------------------------------------------------------------- #

def _check_no_oversell(
    holding_id: int,
    sales: list[dict],
    purchases: list[dict] | None = None,
    *,
    message: str | None = None,
) -> None:
    """Reject a sale ledger that disposes of more shares than were held at any
    point (the engine would otherwise silently clamp it)."""
    tranches = purchases if purchases is not None else repo.list_purchases(holding_id=holding_id)
    rows = repo.list_splits(holding_id)
    bad = first_oversell(*splits.restate(tranches, sales, rows))
    if bad:
        if message:
            raise InvalidInput(message)
        when, available = bad
        for s in rows:  # say it in the shares of that day
            if when and when < (parse_date(s["split_date"]) or when):
                available *= s["old_shares"] / s["new_shares"]
        raise InvalidInput(
            f"not enough shares: only {available:g} held"
            + (f" on {when.isoformat()}" if when else ""))


@bp.post("/holdings/<int:holding_id>/sales")
def add_sale(holding_id: int):
    if not repo.get_holding(holding_id):
        return api_error("holding not found", 404)
    # A date is required: share matching is chronological, and an undated sale
    # can't be placed (it used to be silently ignored).
    f = _trade_fields(_payload(), "sale_date", partial=False, date_required=True)
    _check_no_oversell(holding_id, repo.list_sales(holding_id=holding_id) + [f])
    f["fx_rate"] = _resolve_fx_rate(f["price_currency"], f["fx_rate"], f["sale_date"])
    sid = repo.create_sale(holding_id=holding_id, **f)
    return api_ok(repo.get_sale(sid), 201)


@bp.put("/sales/<int:sale_id>")
def edit_sale(sale_id: int):
    existing = repo.get_sale(sale_id)
    if not existing:
        return api_error("sale not found", 404)
    fields = _trade_fields(_payload(), "sale_date", partial=True,
                           date_required=True)
    if "shares" in fields or "sale_date" in fields:
        hid = existing["holding_id"]
        others = [s for s in repo.list_sales(holding_id=hid) if s["id"] != sale_id]
        _check_no_oversell(hid, others + [{**existing, **fields}])
    return api_ok(repo.update_sale(sale_id, _rate_after_edit(existing, fields, "sale_date")))


@bp.delete("/sales/<int:sale_id>")
def remove_sale(sale_id: int):
    if not repo.delete_sale(sale_id):
        return api_error("sale not found", 404)
    return api_ok({"deleted": sale_id})


# --------------------------------------------------------------------------- #
# Share splits
# --------------------------------------------------------------------------- #

@bp.errorhandler(splits.SplitError)
def _split_refused(exc: splits.SplitError):
    return api_error(str(exc), 400)


@bp.get("/splits/suggested")
def suggested_splits():
    return api_ok(splits.suggestions())


@bp.post("/holdings/<int:holding_id>/splits")
def add_split(holding_id: int):
    """`{split_date, new_shares, old_shares, ignore?, adjust_levels?}`: 3 and 1 for
    "3 for 1". Without `adjust_levels`, a target and stop set before the split move with it."""
    holding = repo.get_holding(holding_id)
    if not holding:
        return api_error("holding not found", 404)
    p = _payload()
    new, old = (_number(p, k, required=True, positive=True) or 0.0 for k in ("new_shares", "old_shares"))
    if not 1 / 1000 <= new / old <= 1000:
        raise InvalidInput("a split can be at most 1,000 for 1")
    flags = {k: p[k] for k in ("ignore", "adjust_levels") if k in p}
    if not all(isinstance(v, bool) for v in flags.values()):
        raise InvalidInput("ignore and adjust_levels must be true or false")
    day = _date(p, "split_date", required=True, max_future_days=TRADE_MAX_FUTURE_DAYS) or ""
    return api_ok(splits.record(holding, day, new, old, **flags), 201)


@bp.delete("/splits/<int:split_id>")
def remove_split(split_id: int):
    split = repo.get_split(split_id)
    if not split:
        return api_error("split not found", 404)
    splits.remove(split)
    return api_ok({"deleted": split_id})


# --------------------------------------------------------------------------- #
# Dividends (manual entry / correction of received income)
# --------------------------------------------------------------------------- #

def _dividend_fields(p: dict, *, partial: bool, holding_currency: str) -> dict:
    fields: dict = {}
    for key in ("ex_date", "pay_date"):
        if not partial or key in p:
            fields[key] = _date(p, key, max_future_days=DIVIDEND_MAX_FUTURE_DAYS)
    if not partial or "amount_per_share" in p:
        fields["amount_per_share"] = _number(p, "amount_per_share", minimum=0)
    if not partial or "amount_received_gbp" in p:
        fields["amount_received_gbp"] = _number(p, "amount_received_gbp", minimum=0)
    if not partial or "tax_withheld_gbp" in p:
        fields["tax_withheld_gbp"] = _number(p, "tax_withheld_gbp", minimum=0)
    if not partial or "shares_at_record" in p:
        fields["shares_at_record"] = _number(p, "shares_at_record", positive=True)
    if not partial or "currency" in p:
        # Per-share amounts are in the instrument's native currency; default
        # to the holding's (GBp for UK trusts), never blindly to USD. Case is
        # preserved: 'GBp' (pence) must not become 'GBP' (pounds).
        raw = p.get("currency")
        if raw in (None, ""):
            fields["currency"] = holding_currency
        else:
            cur = norm_quote_currency(raw)
            if cur is None:
                raise InvalidInput("currency must be a 3-letter code (or GBp for pence)")
            fields["currency"] = cur
    if not partial or "frequency" in p:
        freq = p.get("frequency") or None
        if freq is not None and freq not in FREQUENCIES:
            raise InvalidInput(
                "frequency must be monthly, quarterly, semiannual or annual")
        fields["frequency"] = freq
    if not partial or "status" in p:
        status = str(p.get("status") or ("" if partial else "received")).lower()
        if status not in DIVIDEND_STATUSES:
            raise InvalidInput("status must be announced, projected, or received")
        fields["status"] = status
    if not partial or "note" in p:
        fields["note"] = _text(p, "note")
    return fields


def _shares_of_that_day(holding_id: int, d: dict) -> dict:
    """For a dividend typed as an amount per share from before a split: that amount was for
    the shares of the time, so keep how many those were."""
    if (d["status"] != "received" or d["amount_per_share"] is None
            or d["amount_received_gbp"] is not None or d["shares_at_record"] is not None):
        return {}
    held = splits.shares_on(holding_id, d["ex_date"] or d["pay_date"])
    return {"shares_at_record": held} if held else {}


@bp.post("/holdings/<int:holding_id>/dividends")
def add_dividend(holding_id: int):
    h = repo.get_holding(holding_id)
    if not h:
        return api_error("holding not found", 404)
    f = _dividend_fields(_payload(), partial=False,
                         holding_currency=h.get("currency") or "USD")
    if (f["status"] == "received" and f["amount_per_share"] is None
            and f["amount_received_gbp"] is None):
        return api_error(
            "received dividend needs amount_received_gbp or amount_per_share")
    f.update(_shares_of_that_day(holding_id, f))
    did = repo.create_dividend(holding_id=holding_id, source="manual", **f)
    return api_ok(repo.get_dividend(did), 201)


@bp.put("/dividends/<int:dividend_id>")
def edit_dividend(dividend_id: int):
    existing = repo.get_dividend(dividend_id)
    if not existing:
        return api_error("dividend not found", 404)
    h = repo.get_holding(existing["holding_id"]) or {}
    fields = _dividend_fields(_payload(), partial=True,
                              holding_currency=h.get("currency") or "USD")
    now = {**existing, **fields}
    if (now["status"] == "received" and now["amount_per_share"] is None
            and now["amount_received_gbp"] is None):
        return api_error("enter what you received, or the amount per share")
    fields.update(_shares_of_that_day(existing["holding_id"], now))
    return api_ok(repo.update_dividend(dividend_id, fields))


@bp.put("/dividends/<int:dividend_id>/dismissed")
def dismiss_dividend(dividend_id: int):
    """`{dismissed: true|false}`: stop (or resume) asking about a past dividend
    that wasn't paid to this portfolio."""
    existing = repo.get_dividend(dividend_id)
    if not existing:
        return api_error("dividend not found", 404)
    dismissed = _payload().get("dismissed")
    if not isinstance(dismissed, bool):
        return api_error("dismissed must be true or false")
    if existing["status"] == "received":
        return api_error("a received dividend can't be dismissed; delete it instead")
    return api_ok(repo.set_dividend_dismissed(dividend_id, dismissed))


@bp.put("/dividends/<int:dividend_id>/tax")
def settle_dividend_tax(dividend_id: int):
    """`{deduct: true|false}`, for a payment that `GET /dividends/before-tax` lists:
    take the foreign tax off it, or confirm that the amount is what arrived."""
    deduct = _payload().get("deduct")
    if not isinstance(deduct, bool):
        return api_error("deduct must be true or false")
    row = dashboard.settle_dividend_tax(dividend_id, deduct)
    if row is None:
        return api_error("that dividend has no tax to settle", 404)
    return api_ok(row)


@bp.delete("/dividends/<int:dividend_id>")
def remove_dividend(dividend_id: int):
    if not repo.delete_dividend(dividend_id):
        return api_error("dividend not found", 404)
    return api_ok({"deleted": dividend_id})
