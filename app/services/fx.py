"""FX service: live GBP/USD with caching and graceful degradation.

Never raises — if yfinance and the cache both fail, returns a sane default rate
flagged stale so the dashboard stays usable offline (values are clearly marked
as cached/approximate in the UI).
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable

from .. import cache
from ..repository import commit, get_setting_int, list_trades_missing_fx, set_trade_fx
from . import market

logger = logging.getLogger(__name__)

FX_KEY = "fx:GBPUSD"
# Sensible fallback if we have literally no data (≈ mid-2020s GBP/USD).
DEFAULT_USD_PER_GBP = 1.27


def _ttl_seconds() -> int:
    return get_setting_int("price_cache_minutes", 20) * 60


def get_fx() -> dict:
    """Return {gbp_per_usd, usd_per_gbp, stale, fetched_at}."""
    try:
        result = cache.cached_call(
            FX_KEY, _ttl_seconds(), market.fetch_fx_gbp_per_usd)
        val = result["value"]
        return {
            "gbp_per_usd": val["gbp_per_usd"],
            "usd_per_gbp": val["usd_per_gbp"],
            "stale": result["stale"],
            "fetched_at": result["fetched_at"],
            "fallback": False,
        }
    except Exception as exc:  # noqa: BLE001 - last-resort fallback
        logger.warning("FX unavailable, using default rate: %s", exc)
        return {
            "gbp_per_usd": 1.0 / DEFAULT_USD_PER_GBP,
            "usd_per_gbp": DEFAULT_USD_PER_GBP,
            "stale": True,
            "fetched_at": None,
            # Signals a made-up rate: values are indicative only and must not
            # be recorded into the daily snapshot history.
            "fallback": True,
        }


# Quoted in hundredths of the real currency, as London stocks are in pence.
_SUBUNITS = {"ILA": ("ILS", 0.01), "ZAC": ("ZAR", 0.01)}


def get_rates(currencies: Iterable[str | None]) -> tuple[dict[str, float], bool]:
    """({CURRENCY: gbp_per_unit}, stale) for quote currencies other than USD and
    sterling. One whose rate can't be fetched is simply absent, and the engine
    then shows the holding as unpriced instead of valuing it at the wrong rate."""
    rates: dict[str, float] = {}
    stale = False
    for cur in sorted({(c or "").strip().upper() for c in currencies}):
        if cur in ("GBP", "GBX", "USD") or not re.fullmatch(r"[A-Z]{3}", cur):
            continue
        base, scale = _SUBUNITS.get(cur, (cur, 1.0))
        try:
            result = cache.cached_call(
                f"fx:{base}GBP", _ttl_seconds(),
                lambda b=base: market.fetch_rate_to_gbp(b))
            rates[cur] = result["value"]["gbp_per_unit"] * scale
            stale = stale or result["stale"]
        except Exception as exc:  # noqa: BLE001
            logger.warning("no GBP rate for %s: %s", cur, exc)
    return rates, stale


_BACKFILL_KEY = "fxbackfill"
_BACKFILL_EVERY = 60 * 60


def backfill_trade_rates() -> int:
    """Store the historical rate for USD trades that were saved without one.

    A trade entered on the day it happened has no closing rate yet. Until a rate is
    stored its cost basis uses today's rate, so it drifts and hides the currency
    gain or loss. Tried at most once an hour. Returns how many were filled in."""
    trades = list_trades_missing_fx()
    if not trades or cache.is_fresh(_BACKFILL_KEY):
        return 0
    cache.set_value(_BACKFILL_KEY, {"pending": len(trades)}, _BACKFILL_EVERY)
    rates = {d: get_fx_on_date(d) for d in sorted({t["date"] for t in trades})}
    filled = 0
    for t in trades:
        rate = rates[t["date"]]
        if rate is not None:
            set_trade_fx(t["table"], t["id"], rate)
            filled += 1
    if filled:
        commit()
        logger.info("stored the historical FX rate for %d trade(s)", filled)
    return filled


def get_fx_on_date(date_str: str) -> float | None:
    """gbp_per_usd on a historical date (for USD purchase cost basis), or None
    if unavailable. Cached forever-ish by date (a past rate never changes)."""
    try:
        result = cache.cached_call(
            f"fxdate:{date_str}", 60 * 60 * 24 * 3650,
            lambda: market.fetch_fx_on_date(date_str))
        return result["value"].get("gbp_per_usd")
    except Exception as exc:  # noqa: BLE001
        logger.info("historical FX unavailable for %s: %s", date_str, exc)
        return None
