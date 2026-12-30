"""News service: per-ticker Yahoo Finance news, merged across held tickers,
deduped by link, newest-first, cached for ~30 minutes.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from .. import cache
from ..repository import get_setting_int
from . import market
from .parallel import map_in_app_context

logger = logging.getLogger(__name__)


def _ttl_seconds() -> int:
    return get_setting_int("news_cache_minutes", 30) * 60


def _fetch_one(symbol: str, per_ticker: int) -> list[dict]:
    try:
        return market.fetch_news(symbol, limit=per_ticker)
    except Exception as exc:  # noqa: BLE001 - one bad ticker shouldn't sink the feed
        logger.debug("news fetch failed for %s: %s", symbol, exc)
        return []


def _fetch_all(tickers: list[str], per_ticker: int) -> list[dict]:
    batches = map_in_app_context(lambda s: _fetch_one(s, per_ticker), tickers)
    return [item for batch in batches for item in batch]


def get_feed(tickers: list[str], per_ticker: int = 8) -> dict:
    """Return {items: [...], stale: bool, fetched_at: iso}.

    Cached under a key derived from the sorted ticker set so a portfolio change
    naturally invalidates the merged feed.
    """
    tickers = sorted({t.upper() for t in tickers if t})
    if not tickers:
        return {"items": [], "stale": False, "fetched_at": None}

    key = "news:" + ",".join(tickers)
    try:
        result = cache.cached_call(
            key, _ttl_seconds(), lambda: _merge(_fetch_all(tickers, per_ticker)))
        return {
            "items": result["value"],
            "stale": result["stale"],
            "fetched_at": result["fetched_at"],
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("news feed unavailable: %s", exc)
        return {"items": [], "stale": True, "fetched_at": None}


def _merge(items: list[dict]) -> list[dict]:
    seen = set()
    deduped = []
    for it in items:
        link = it.get("link")
        if not link or link in seen:
            continue
        seen.add(link)
        deduped.append(it)
    # Newest first. Normalise the mixed timestamp forms (ISO with 'Z' or
    # '+00:00', or a bare date) to a single tz-aware datetime so same-second
    # items order correctly; undated items sort last.
    deduped.sort(key=_published_key, reverse=True)
    return deduped


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _published_key(row: dict) -> datetime:
    raw = row.get("published_ts") or row.get("published")
    if not raw:
        return _EPOCH
    s = str(raw).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(str(raw)[:10], "%Y-%m-%d")
        except (ValueError, TypeError):
            return _EPOCH
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
