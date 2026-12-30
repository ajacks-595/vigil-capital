"""Assembles what the dashboard shows, for the API routes and the background
checks alike: portfolio payload, daily snapshot, dividend calendar, and the list
of past dividends still to be confirmed.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from .. import cache
from .. import repository as repo
from ..core.portfolio import (
    MAX_PENDING_GRACE_DAYS,
    TAX_FREE_ACCOUNTS,
    compute_portfolio,
    compute_realised_series,
    dividends_to_confirm,
    gbp_conversion_factor,
    looks_before_tax,
    parse_date,
    pending_grace_days,
    position_is_closed,
    recorded_dividend_ids,
    shares_held_before,
    upcoming_dividend_view,
    withholding_pct,
)
from . import fx as fx_service
from . import notify as notify_service
from . import prices as price_service
from . import splits
from .dividends import DEGRADED_META_TTL, sync_holding
from .parallel import map_in_app_context

logger = logging.getLogger(__name__)

# A dividend that went ex before a sale can still be paid (and need recording) for
# a while afterwards. After this, a sold holding's schedule is no longer fetched.
_SOLD_SYNC_DAYS = 120

SNAPSHOT_BOOKS = ("all", "dividend")


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


def group_by_holding(rows: list[dict]) -> dict[int, list[dict]]:
    grouped: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        grouped[r["holding_id"]].append(r)
    return grouped


def book_filter(book: str | None) -> str | None:
    return None if book in (None, "all") else book


def load_trades() -> tuple[dict[int, list[dict]], dict[int, list[dict]]]:
    """(purchases, sales) by holding, in today's shares, after filling in any missing FX
    rates."""
    fx_service.backfill_trade_rates()
    return _trades_by_holding()


def _trades_by_holding() -> tuple[dict[int, list[dict]], dict[int, list[dict]]]:
    purchases, sales = group_by_holding(repo.list_purchases()), group_by_holding(repo.list_sales())
    for hid, rows in group_by_holding(repo.list_splits()).items():
        purchases[hid], sales[hid] = splits.restate(purchases[hid], sales[hid], rows)
    return purchases, sales


def get_fx(currencies) -> dict:
    """The working GBP/USD rate plus `rates` for any other quote currency."""
    fx = dict(fx_service.get_fx())
    rates, stale = fx_service.get_rates(currencies)
    fx["rates"] = rates
    fx["stale"] = bool(fx.get("stale")) or stale
    return fx


def open_holdings(book: str | None = None) -> list[dict]:
    """Holdings still held, plus watch-list entries with no purchases. Sold ones
    need no quotes, sparklines or news."""
    purchases, sales = _trades_by_holding()
    return [h for h in repo.list_holdings(book=book_filter(book))
            if not position_is_closed(purchases.get(h["id"], []), sales.get(h["id"], []))]


# --------------------------------------------------------------------------- #
# Dividend schedule sync
# --------------------------------------------------------------------------- #

def sync_and_mark(holding: dict) -> None:
    """Sync one holding's dividend schedule and stamp a freshness marker. If Yahoo
    was unavailable the marker is short, so the sync is retried soon."""
    ttl = repo.get_setting_int("dividend_cache_minutes", 360) * 60
    try:
        done = sync_holding(holding["id"], holding["ticker"],
                            fallback_currency=holding.get("currency"))
    except Exception:  # noqa: BLE001
        logger.warning("dividend sync failed for %s", holding["ticker"], exc_info=True)
        done = None
    cache.set_value(_sync_marker(holding), {"ok": done is not None},
                    ttl if done is not None else min(DEGRADED_META_TTL, ttl))


def _sync_marker(holding: dict) -> str:
    """Per holding, not per ticker: a share held in two accounts has two schedules."""
    return f"divsync:{holding['ticker']}:{holding['id']}"


def _needs_schedule(h: dict, purchases_by: dict, sales_by: dict) -> bool:
    sales = sales_by.get(h["id"], [])
    if not position_is_closed(purchases_by.get(h["id"], []), sales):
        return True
    last = max((parse_date(s.get("sale_date")) or date.min for s in sales),
               default=date.min)
    return (today_utc() - last).days <= _SOLD_SYNC_DAYS


def ensure_dividends_synced(holdings: list[dict], purchases_by: dict,
                            sales_by: dict) -> None:
    """Lazily sync yfinance dividend rows, at most once per dividend-cache TTL per
    holding (a `divsync:<ticker>:<id>` marker). Gating on a marker rather than "has zero
    rows" means a dividend-less holding isn't re-synced on every build. Due tickers
    are synced concurrently; a share held in two accounts is asked for once."""
    due: dict[str, list[dict]] = {}
    for h in holdings:
        if _needs_schedule(h, purchases_by, sales_by) and not cache.is_fresh(_sync_marker(h)):
            due.setdefault(h["ticker"], []).append(h)
    map_in_app_context(lambda same: [sync_and_mark(h) for h in same], due.values())


# --------------------------------------------------------------------------- #
# Portfolio
# --------------------------------------------------------------------------- #

def build_portfolio(book: str | None = None) -> dict:
    wanted = book_filter(book)
    everything = repo.list_holdings()
    holdings = [h for h in everything
                if wanted is None or (h.get("book") or "dividend") == wanted]
    purchases_by, sales_by = load_trades()
    ensure_dividends_synced(holdings, purchases_by, sales_by)
    # The engine only values *received* rows; skipping the yfinance schedule
    # history keeps the hot path cheap.
    dividends_by = group_by_holding(repo.list_dividends(status="received"))
    market_map = price_service.get_market_map([
        h["ticker"] for h in holdings
        if not position_is_closed(purchases_by.get(h["id"], []),
                                  sales_by.get(h["id"], []))])
    _keep_quote_currencies(holdings, market_map)
    fx = get_fx([m.get("currency") for m in market_map.values()]
                + [h.get("currency") for h in everything]
                + [d.get("currency") for ds in dividends_by.values() for d in ds])
    settings = repo.get_settings()
    interest = repo.list_interest()
    data = compute_portfolio(
        holdings, purchases_by, dividends_by, market_map, fx, settings,
        sales_by_holding=sales_by, interest=interest)
    if wanted is not None:
        # VCAP-02: UK tax allowances apply per person across all books.
        data["tax_years"] = compute_portfolio(
            [h for h in everything if h.get("account_type") not in TAX_FREE_ACCOUNTS],
            purchases_by, dividends_by, {}, fx, settings,
            sales_by_holding=sales_by, interest=interest)["tax_years"]
    _note_splits(data, {h["id"]: h for h in holdings}, purchases_by)
    data["book_counts"] = repo.count_holdings_by_book()
    tickers = Counter(h["ticker"] for h in everything)
    data["in_two_accounts"] = sorted(t for t, n in tickers.items() if n > 1)
    return data


def _keep_quote_currencies(holdings: list[dict], market_map: dict[str, dict]) -> None:
    """Store the currency Yahoo quotes. One added while Yahoo was away has a guess."""
    changed = False
    for h in holdings:
        quoted = market_map.get(h["ticker"], {}).get("currency")
        if quoted and quoted != h["currency"]:
            repo.set_holding_currency(h["id"], quoted)
            h["currency"], changed = quoted, True
    if changed:
        repo.commit()


def _note_splits(data: dict, stored: dict[int, dict], purchases_by: dict) -> None:
    """A split that isn't recorded yet looks like a crash, or a boom: the price is for new
    shares, the number held is of old ones. The holding gets `split_waiting`, with the alert
    that it explains, if any, in place of that alert. The day's value isn't kept until it is
    known to be right (`history_waits_for`)."""
    held, unsure = [h for h in data["holdings"] if h["shares"]], set()
    splits.look_up(h["ticker"] for h in held)
    for h in data["holdings"]:
        h["split_waiting"] = None
    for h in held:
        holding = stored[h["id"]]
        split = splits.waiting(holding, purchases_by.get(h["id"], []))
        if split or splits.too_soon_to_tell(holding):
            unsure.add(h["ticker"])
        if split:
            explains = (h["alert_state"] in ("target_hit", "stop_breached")
                        and splits.levels_are_older(holding, split["split_date"]))
            h["split_waiting"] = {**split, "held_alert": h["alert_state"] if explains else None}
            if explains:
                h["alert_state"] = "none"
    data["summary"]["history_waits_for"] = sorted(unsure)


def build_realised(book: str = "all", timeframe: str = "all") -> dict:
    """Money made: sales, received dividends and interest (see the engine)."""
    holdings = repo.list_holdings()
    purchases_by, sales_by = load_trades()
    received = repo.list_dividends(status="received")
    fx = get_fx([x.get("currency") for x in (*holdings, *received)])
    return compute_realised_series(
        holdings, purchases_by, sales_by, group_by_holding(received),
        fx["gbp_per_usd"], book=book, timeframe=timeframe, rates=fx["rates"],
        us_tax_pct=us_tax_pct(), interest=repo.list_interest())


def record_snapshot(data: dict, book: str = "all") -> bool:
    """Upsert today's value-over-time snapshot from a computed portfolio.

    Skipped while any price is missing, FX is the hard-coded fallback, or a price
    may be a split's: the day's point is last-write-wins, so recording any of these
    would leave a permanent false cliff in the value history. Never raises.
    """
    try:
        s = data["summary"]
        if (s.get("values_incomplete") or s.get("fx_fallback") or s.get("history_waits_for")
                or not data["holdings"]):
            return False
        repo.upsert_snapshot(
            date=today_utc().isoformat(),
            book=book,
            total_value_gbp=s.get("total_value_gbp"),
            total_cost_gbp=s.get("total_cost_gbp"),
            price_gain_gbp=s.get("price_gain_gbp"),
            total_return_gbp=s.get("total_return_gbp"),
            income_all_time_gbp=s.get("income_all_time_gbp"),
        )
        return True
    except Exception:  # noqa: BLE001 - snapshotting must never 500 a load
        logger.warning("daily snapshot (%s) could not be recorded", book, exc_info=True)
        return False


# --------------------------------------------------------------------------- #
# Dividend calendar and confirm list
# --------------------------------------------------------------------------- #

def us_tax_pct() -> float | None:
    """The rate from Settings for US dividends (None = the engine's default)."""
    try:
        return float(repo.get_setting("us_withholding_pct"))
    except (TypeError, ValueError):
        return None


def _gross_gbp(d: dict, holding: dict, shares: float, fx: dict) -> float | None:
    """A dividend before tax. Amounts per share are always quoted that way."""
    aps = d.get("amount_per_share")
    factor = gbp_conversion_factor(
        d.get("currency") or holding.get("currency"), fx["gbp_per_usd"], fx["rates"])
    return aps * shares * factor if aps is not None and factor else None


def _dividend_view(d: dict, holding: dict, shares: float, fx: dict,
                   us_tax: float | None) -> dict:
    gross = _gross_gbp(d, holding, shares, fx)
    tax = withholding_pct(holding, None, us_tax)
    return {
        "id": d["id"], "holding_id": holding["id"], "ticker": holding["ticker"],
        "account_type": holding.get("account_type"),
        "ex_date": d.get("ex_date"), "pay_date": d.get("pay_date"),
        "amount_per_share": d.get("amount_per_share"),
        "currency": d.get("currency") or holding.get("currency") or "USD",
        # What should reach the account: after any foreign tax.
        "projected_amount_gbp": None if gross is None else round(gross * (1 - tax / 100), 2),
        "projected_gross_gbp": None if gross is None else round(gross, 2),
        "withholding_pct": tax,
        "shares": round(shares, 4), "frequency": d.get("frequency"),
    }


def _dividend_context(book: str | None):
    holdings = {h["id"]: h for h in repo.list_holdings(book=book_filter(book))}
    purchases_by, sales_by = load_trades()
    ensure_dividends_synced(list(holdings.values()), purchases_by, sales_by)
    received_by = group_by_holding(repo.list_dividends(status="received"))
    return holdings, purchases_by, sales_by, received_by


def dividend_calendar(book: str | None, days: int) -> list[dict]:
    """Upcoming and awaiting-payment dividends, next cash event first."""
    today = today_utc()
    holdings, purchases_by, sales_by, received_by = _dividend_context(book)
    # Date-bounded: never scans the full history.
    cutoff = (today - timedelta(days=MAX_PENDING_GRACE_DAYS)).isoformat()
    rows_by = group_by_holding(repo.list_upcoming_dividends(cutoff))
    fx = get_fx([h.get("currency") for h in holdings.values()]
                + [d.get("currency") for ds in rows_by.values() for d in ds])
    us_tax = us_tax_pct()
    out = []
    for hid, rows in rows_by.items():
        h = holdings.get(hid)
        if not h:
            continue
        recorded = recorded_dividend_ids(rows, received_by.get(hid, []))
        purchases = purchases_by.get(hid, [])
        for d in rows:
            on = parse_date(d.get("ex_date")) or parse_date(d.get("pay_date"))
            # Stays until it is *paid*, not just until it goes ex.
            include, awaiting = upcoming_dividend_view(
                d.get("ex_date"), d.get("pay_date"), today, days,
                pending_grace_days(d.get("frequency")))
            if d["id"] in recorded or not include or on is None:
                continue
            # Only shares held before the ex-date earn the dividend (a sale after
            # ex still gets paid; a buy on/after ex does not).
            shares = shares_held_before(purchases, sales_by.get(hid, []), on, today)
            if purchases and shares <= 0:
                continue  # position closed (or not yet opened) by the ex-date
            out.append({**_dividend_view(d, h, shares, fx, us_tax),
                        "awaiting_payment": awaiting})
    out.sort(key=lambda r: (r["pay_date"] or r["ex_date"] or ""))
    return out


def dividends_awaiting_confirmation(book: str | None) -> list[dict]:
    """Past dividends that should have been paid but aren't recorded, newest
    first, each with an estimated amount to confirm or correct."""
    today = today_utc()
    holdings, purchases_by, sales_by, received_by = _dividend_context(book)
    rows_by = group_by_holding(repo.list_announced_dividends(today.isoformat()))
    found = [
        (d, holdings[hid])
        for hid, rows in rows_by.items() if hid in holdings
        for d in dividends_to_confirm(
            rows, received_by.get(hid, []), purchases_by.get(hid, []),
            sales_by.get(hid, []), today,
            tracked_since=parse_date((holdings[hid].get("created_at") or "")[:10]))]
    fx = get_fx([d.get("currency") or h.get("currency") for d, h in found])
    us_tax = us_tax_pct()
    out = [_dividend_view(d, h, d["shares"], fx, us_tax) for d, h in found]
    out.sort(key=lambda r: (r["pay_date"] or r["ex_date"] or "", r["ticker"]), reverse=True)
    return out


def _rates_on(days: set[str]) -> dict[str, float | None]:
    """{day: pounds per dollar that day}. Today's rate stands in for the last week, which
    may have no closing rate yet, and for a record with no date."""
    recent = (today_utc() - timedelta(days=7)).isoformat()
    past = sorted(d for d in days if d and d < recent)
    found = map_in_app_context(fx_service.get_fx_on_date, past,
                               needs_io=lambda d: not cache.is_fresh(f"fxdate:{d}"))
    return {**dict.fromkeys(days, fx_service.get_fx()["gbp_per_usd"]),
            **dict(zip(past, found, strict=True))}


def dividends_before_tax() -> list[dict]:
    """Received dividends that look like the amount before foreign tax, newest first.

    Until 2026-12-29 Vigil suggested the gross amount when recording a payment, so a
    US dividend confirmed as suggested was too high by the tax. The broker's own
    records are never questioned, nor is one whose tax has been settled, nor one in
    dollars from a day whose exchange rate isn't known: today's rate would mislead."""
    today = today_utc()
    holdings = {h["id"]: h for h in repo.list_holdings()}
    us_tax = us_tax_pct()
    taxed = {hid: pct for hid, h in holdings.items()
             if (pct := withholding_pct(h, None, us_tax)) > 0}
    rows = [d for d in repo.list_dividends(status="received")
            if d["holding_id"] in taxed and d.get("amount_received_gbp")
            and d.get("tax_withheld_gbp") is None and not d.get("external_id")]
    if not rows:
        return []
    purchases_by, sales_by = load_trades()
    fx = get_fx([d.get("currency") for d in rows])
    schedule = {(a["holding_id"], a["ex_date"]): a
                for a in repo.list_dividends(source="yfinance")
                } if any(d.get("amount_per_share") is None for d in rows) else {}
    out = []
    day_rates = _rates_on({str(d.get("pay_date") or d.get("ex_date") or "") for d in rows})
    for d in rows:
        h, pct = holdings[d["holding_id"]], taxed[d["holding_id"]]
        on = parse_date(d.get("ex_date")) or parse_date(d.get("pay_date"))
        shares = d.get("shares_at_record") or shares_held_before(
            purchases_by.get(h["id"], []), sales_by.get(h["id"], []),
            on or today + timedelta(days=1), today)
        announced = d
        if d.get("amount_per_share") is None and d.get("ex_date"):
            announced = schedule.get((h["id"], d["ex_date"]), d)
        paid_in = (announced.get("currency") or h.get("currency") or "USD").upper()
        if paid_in == "USD":
            rate = day_rates.get(str(d.get("pay_date") or d.get("ex_date") or ""))
            if rate is None:
                continue
            gross = _gross_gbp(announced, h, shares or 0, {**fx, "gbp_per_usd": rate})
        else:
            gross = _gross_gbp(announced, h, shares or 0, fx)
        got = d["amount_received_gbp"]
        if gross and looks_before_tax(got, gross, pct):
            out.append({
                "id": d["id"], "holding_id": h["id"], "ticker": h["ticker"],
                "account_type": h.get("account_type"),
                "date": d.get("pay_date") or d.get("ex_date"), "withholding_pct": pct,
                "amount_gbp": round(got, 2),
                "after_tax_gbp": round(got * (1 - pct / 100), 2)})
    return out


def settle_dividend_tax(dividend_id: int, deduct: bool) -> dict | None:
    """Answer for one of `dividends_before_tax`: take the tax off the recorded
    amount, or confirm that the amount is what arrived."""
    row = next((r for r in dividends_before_tax() if r["id"] == dividend_id), None)
    if row is None:
        return None
    if not deduct:
        return repo.update_dividend(dividend_id, {"tax_withheld_gbp": 0.0})
    note = (repo.get_dividend(dividend_id) or {}).get("note")
    return repo.update_dividend(dividend_id, {
        "amount_received_gbp": row["after_tax_gbp"],
        "tax_withheld_gbp": round(row["amount_gbp"] - row["after_tax_gbp"], 2),
        "note": "; ".join(filter(None, (
            note, f"was £{row['amount_gbp']:.2f} before {row['withholding_pct']:g}% tax")))})


# --------------------------------------------------------------------------- #
# Background check
# --------------------------------------------------------------------------- #

LAST_CHECK_KEY = "checks:last"


def run_checks() -> dict:
    """One background pass: refresh whatever has expired, record today's value
    and send any target/stop alert. The same work a page load does."""
    data = build_portfolio("all")
    recorded = [b for b in SNAPSHOT_BOOKS
                if record_snapshot(data if b == "all" else build_portfolio(b), book=b)]
    notify_service.notify_alerts(data["holdings"])
    cache.prune()
    return {"holdings": len(data["holdings"]), "snapshots": recorded,
            "unpriced": data["summary"]["unpriced_tickers"]}
