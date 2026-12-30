"""Dividend service: cached schedule/history fetch + DB sync.

- `get_meta` / `get_history` cache the yfinance lookups (long TTL — dividend
  schedules change slowly).
- `sync_holding` upserts yfinance rows (historical ex-dividends + the announced
  upcoming one) into the `dividends` table as `source='yfinance'`,
  `status='announced'`. It never creates/overwrites `received` or `manual`
  rows, so user-confirmed income is always preserved.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from .. import cache
from ..repository import commit as _commit
from ..repository import (
    get_setting_int,
    prune_superseded_dividends,
    set_holding_country,
    upsert_yfinance_dividend,
)
from . import market, splits

logger = logging.getLogger(__name__)


# When Yahoo answered only in part (rate-limited or down), keep the result briefly, so
# the next load retries instead of serving it for the full 6-hour TTL.
DEGRADED_META_TTL = 10 * 60


def _ttl_seconds() -> int:
    return get_setting_int("dividend_cache_minutes", 360) * 60


def _fetch_meta(symbol: str, key: str) -> dict:
    """What Yahoo says now, with the last good answer in place of anything it failed to
    say. Half an answer used to replace a whole one, and the yearly income and the
    expected dividends went with it."""
    new = market.fetch_dividend_meta(symbol)
    if (listed := new.pop("splits", None)) is not None:
        splits.keep(symbol, listed)
    last = (cache.get_entry(key) or {}).get("value") or {}
    # Its history then is the proof, or was already missing from the last answer.
    paid_before = bool(last.get("history")) or bool(last and _is_partial(last)
                                                    and last.get("last_amount_per_share"))
    if not new.get("history") and paid_before:  # an empty list is a failure too, then
        new = {**new, "history": None, **{k: last.get(k) for k in ("last_amount_per_share", "frequency")}}
        if new.get("annual_dividend_usd") is None:
            new.update({k: last.get(k) for k in ("annual_dividend_usd", "annual_dividend_source")})
    if new.get("info_ok") is False and last:
        kept = ("history", "last_amount_per_share", "frequency", "info_ok")
        new = {**last, **{k: new.get(k) for k in kept}}
    return new


def _is_partial(meta: dict) -> bool:
    return meta.get("info_ok") is False or (
        meta.get("history", ()) is None and meta.get("last_amount_per_share") is not None)


def get_meta(symbol: str) -> dict:
    symbol = symbol.upper()
    key = f"divmeta:{symbol}"
    try:
        result = cache.cached_call(key, _ttl_seconds(), lambda: _fetch_meta(symbol, key))
        out = dict(result["value"])
        if result["source"] == "live" and _is_partial(out):
            cache.set_value(key, result["value"],
                            min(DEGRADED_META_TTL, _ttl_seconds()))
        out["stale"] = result["stale"]
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("dividend meta unavailable for %s: %s", symbol, exc)
        return {
            "annual_dividend_usd": None, "annual_dividend_source": None,
            "upcoming_ex_date": None, "upcoming_pay_date": None,
            "last_amount_per_share": None, "frequency": None,
            "currency": None, "sector": None, "country": None, "stale": True,
        }


def get_history(symbol: str, meta: dict | None = None) -> list[dict] | None:
    """Past ex-dividends, or None if they couldn't be fetched. Uses the copy that
    came with `meta` when there is one."""
    symbol = symbol.upper()
    if meta and meta.get("history") is not None:
        return meta["history"]
    try:
        result = cache.cached_call(
            f"divhist:{symbol}", _ttl_seconds(),
            lambda: market.fetch_dividend_history(symbol))
        return result["value"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("dividend history unavailable for %s: %s", symbol, exc)
        return None


def sync_holding(holding_id: int, symbol: str,
                 fallback_currency: str | None = None) -> int | None:
    """Upsert yfinance dividend rows into the DB. Returns rows touched, or None if
    Yahoo was (partly) unavailable, so the caller retries soon.

    `fallback_currency` (the holding's stored quote currency) is used when
    Yahoo's `info` didn't supply one. Defaulting to USD there would relabel a
    UK holding's pence amounts as dollars (~79x overstatement once converted).
    """
    symbol = symbol.upper()
    meta = get_meta(symbol)
    fetched = get_history(symbol, meta)
    complete = fetched is not None and not meta["stale"] and not _is_partial(meta)
    history = fetched or []
    frequency = meta.get("frequency")
    if meta.get("country"):  # kept, so the tax rate doesn't depend on Yahoo being up
        set_holding_country(holding_id, str(meta["country"])[:80])
        _commit()
    # Dividend amounts are in the instrument's quote currency (GBp for UK
    # trusts). Store it so the calc engine converts to GBP correctly.
    currency = meta.get("currency") or fallback_currency or "USD"
    touched = 0

    for row in history:
        ex_date = row.get("ex_date")
        amt = row.get("amount_per_share")
        if not ex_date or amt is None:
            continue
        upsert_yfinance_dividend(
            holding_id=holding_id, ex_date=ex_date, amount_per_share=amt,
            currency=currency, frequency=frequency, status="announced",
            commit=False)
        touched += 1

    # Announced upcoming dividend. yfinance's exDividendDate/dividendDate give
    # the ex + pay dates of the current dividend.
    up_ex = meta.get("upcoming_ex_date")
    up_pay = meta.get("upcoming_pay_date")
    if up_ex and up_pay and up_pay < up_ex:
        # Yahoo often still shows the previous dividend's pay date. Attached to the
        # next one it would look already paid and never reach the calendar.
        up_pay = None
    hist_by_date: dict[str, dict] = {
        r["ex_date"]: r for r in history if r.get("ex_date")}
    if up_ex:
        if up_ex in hist_by_date:
            # It has already gone ex (so it's in the history series). Attach the
            # announced pay date so it stays on the calendar until *paid*, and
            # keep the real historical amount rather than an estimate.
            if up_pay:
                upsert_yfinance_dividend(
                    holding_id=holding_id, ex_date=str(up_ex), pay_date=up_pay,
                    amount_per_share=hist_by_date[up_ex]["amount_per_share"],
                    currency=currency, frequency=frequency, status="announced",
                    commit=False)
                touched += 1
        elif history or up_ex > datetime.now(timezone.utc).date().isoformat():
            # (Without the history, a date that has passed may have a real amount here.)
            # A genuinely future ex-date: project the amount. Prefer the regular
            # per-period rate (annual / cadence) over the last payment, which may
            # have been a special/supplemental or a cut.
            mult = market.FREQUENCY_MULTIPLIER.get(frequency) if frequency else None
            annual = meta.get("annual_dividend_usd")
            if annual is not None and mult:
                up_amt = annual / mult
            else:
                up_amt = meta.get("last_amount_per_share")
            if up_amt is not None:
                upsert_yfinance_dividend(
                    holding_id=holding_id, ex_date=up_ex, pay_date=up_pay,
                    amount_per_share=up_amt, currency=currency,
                    frequency=frequency, status="announced", commit=False)
                touched += 1

    if complete:
        now = datetime.now(timezone.utc).date()
        touched += prune_superseded_dividends(
            holding_id, known_ex=set(hist_by_date), upcoming_ex=up_ex,
            today=now.isoformat(),
            settled_before=(now - timedelta(days=7)).isoformat())
    if touched:
        _commit()  # single commit for the whole sync (one fsync, not per row)
    return touched if complete else None
