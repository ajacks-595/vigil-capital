"""Price service: cached quotes, plus assembly of the per-ticker `market` dict
consumed by the calculation engine.
"""
from __future__ import annotations

import logging

from .. import cache
from ..repository import get_setting_int
from . import dividends as dividend_service
from . import market, splits
from .parallel import map_in_app_context

logger = logging.getLogger(__name__)


def _ttl_seconds() -> int:
    return get_setting_int("price_cache_minutes", 20) * 60


# A price that moves this much between two looks may be a split's doing.
_JUMP = 1.08


def _fetch_quote(symbol: str, key: str) -> dict:
    new = market.fetch_quote(symbol)
    last = ((cache.get_entry(key) or {}).get("value") or {}).get("price_usd")
    if last and new.get("price_usd") and not 1 / _JUMP < new["price_usd"] / last < _JUMP:
        splits.note_jump(symbol)
    return new


def get_quote(symbol: str) -> dict:
    """Return {price_usd, name, currency, stale, price_source}. Never raises."""
    symbol = symbol.upper()
    try:
        key = f"price:{symbol}"
        result = cache.cached_call(key, _ttl_seconds(), lambda: _fetch_quote(symbol, key))
        val = result["value"]
        # Neutralise any non-positive price that may sit in a pre-guard cache row.
        price = val.get("price_usd")
        if price is not None and price <= 0:
            price = None
        return {
            "price_usd": price,
            "name": val.get("name"),
            "currency": val.get("currency"),
            "stale": result["stale"],
            "price_source": result["source"],
            "as_of": result["fetched_at"],
        }
    except Exception as exc:  # noqa: BLE001
        # currency=None (NOT "USD"): a hard failure must not assert a currency,
        # or it would override a non-USD holding's stored currency downstream
        # and mis-convert its projected income/yields (GBp ~79x).
        logger.warning("quote unavailable for %s: %s", symbol, exc)
        return {
            "price_usd": None, "name": None, "currency": None,
            "stale": True, "price_source": "unavailable",
        }


def get_price_history(symbol: str, period: str = "1mo") -> list[dict]:
    """Cached daily closes [{date, close}] for sparklines/benchmark. Daily bars,
    so a long TTL is fine. Returns [] on failure (never raises)."""
    symbol = symbol.upper()
    ttl = get_setting_int("dividend_cache_minutes", 360) * 60
    try:
        result = cache.cached_call(
            f"hist:{symbol}:{period}", ttl,
            lambda: market.fetch_price_history(symbol, period))
        return result["value"]
    except Exception as exc:  # noqa: BLE001
        logger.info("price history unavailable for %s: %s", symbol, exc)
        return []


def get_market(symbol: str) -> dict:
    """Combined market dict for one ticker (quote + dividend meta)."""
    symbol = symbol.upper()
    quote = get_quote(symbol)
    meta = dividend_service.get_meta(symbol)
    return {
        "price_usd": quote.get("price_usd"),
        "name": quote.get("name") or meta.get("name"),
        # Prefer the live quote currency; fall back to the dividend-meta currency
        # (a separate fetch/cache) so a quote failure alone can't force USD. May
        # be None, in which case the engine falls back to the stored currency.
        "currency": quote.get("currency") or meta.get("currency"),
        "price_source": quote.get("price_source"),
        "stale": bool(quote.get("stale")),
        "price_as_of": quote.get("as_of"),
        "sector": meta.get("sector"),
        "country": meta.get("country"),
        "annual_dividend_usd": meta.get("annual_dividend_usd"),
        "annual_dividend_source": meta.get("annual_dividend_source"),
        "frequency": meta.get("frequency"),
        "upcoming_ex_date": meta.get("upcoming_ex_date"),
        "upcoming_pay_date": meta.get("upcoming_pay_date"),
        "last_amount_per_share": meta.get("last_amount_per_share"),
        "dividend_stale": bool(meta.get("stale")),
    }


def get_market_map(tickers: list[str]) -> dict[str, dict]:
    """{TICKER: market dict} for every requested ticker (deduped, uppercased).
    Tickers are fetched concurrently so a cold cache costs one round of Yahoo
    latency per few tickers rather than one per ticker."""
    unique = sorted({s.upper() for s in tickers if s})
    results = map_in_app_context(
        get_market, unique,
        needs_io=lambda t: not (cache.is_fresh(f"price:{t}")
                                and cache.is_fresh(f"divmeta:{t}")))
    return dict(zip(unique, results, strict=True))
