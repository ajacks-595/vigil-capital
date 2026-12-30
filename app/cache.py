"""DB-backed TTL cache for external (yfinance/FX) calls.

Stored in the `cache` table so it survives container restarts — a reboot does not
immediately hammer yfinance. Values are JSON. A `stale` flag is surfaced to
callers so the UI can show "showing cached data" when a live fetch failed.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from .db import get_db, utcnow_iso


def _parse_iso(ts: str) -> datetime:
    # Stored as "...Z"; treat as UTC.
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def get_entry(key: str, conn: sqlite3.Connection | None = None) -> dict | None:
    """Return the raw cache entry {value, fetched_at, ttl_seconds, age, fresh}."""
    db = conn or get_db()
    row = db.execute(
        "SELECT value, fetched_at, ttl_seconds FROM cache WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["value"])
    except (ValueError, TypeError):
        return None
    try:
        age = (datetime.now(timezone.utc)
               - _parse_iso(row["fetched_at"])).total_seconds()
    except (ValueError, TypeError):
        # A malformed timestamp must read as a miss so cached_call refetches and
        # self-heals, rather than raising before the fetch is even attempted.
        return None
    return {
        "value": value,
        "fetched_at": row["fetched_at"],
        "ttl_seconds": row["ttl_seconds"],
        "age_seconds": age,
        "fresh": age < row["ttl_seconds"],
    }


# After a failed fetch, don't try that key again for this long. Without it every
# page load during an outage would wait on Yahoo again for every ticker.
FAILURE_BACKOFF_SECONDS = 120
_FAIL = "fail:"


class UpstreamBackoff(RuntimeError):
    """A recent fetch failed and there is no older value to serve."""


def is_fresh(key: str, conn: sqlite3.Connection | None = None) -> bool:
    """Would a read of `key` be answered without a fetch? True for a fresh entry,
    and also while a recent failure is backing off."""
    return _within_ttl(key, conn) or _within_ttl(_FAIL + key, conn)


def _within_ttl(key: str, conn: sqlite3.Connection | None = None) -> bool:
    """Cheap freshness check (no JSON decode)."""
    db = conn or get_db()
    row = db.execute(
        "SELECT fetched_at, ttl_seconds FROM cache WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return False
    try:
        age = (datetime.now(timezone.utc)
               - _parse_iso(row["fetched_at"])).total_seconds()
    except (ValueError, TypeError):
        return False
    return age < row["ttl_seconds"]


def set_value(key: str, value: Any, ttl_seconds: int,
              conn: sqlite3.Connection | None = None) -> None:
    db = conn or get_db()
    db.execute(
        "INSERT INTO cache(key, value, fetched_at, ttl_seconds) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "fetched_at=excluded.fetched_at, ttl_seconds=excluded.ttl_seconds",
        # allow_nan=False: a NaN/inf must never be cached (it is not valid JSON
        # and would later break the browser); the caller's fetch fails instead.
        (key, json.dumps(value, allow_nan=False), utcnow_iso(), int(ttl_seconds)),
    )
    db.commit()


def claim_attempt(key: str, limit: int, ttl_seconds: int) -> int | None:
    """Count one more attempt under `key` and return the number so far, or None once
    `limit` have been used up. Read and written in one transaction, so attempts made at
    the same moment in different workers are all counted."""
    db = get_db()
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        entry = get_entry(key, conn=db)
        used = int(entry["value"].get("n", 0)) if entry and entry["fresh"] else 0
        if used < limit:
            set_value(key, {"n": used + 1}, ttl_seconds, conn=db)  # commits
            return used + 1
        return None
    finally:
        db.rollback()


def delete(key: str, conn: sqlite3.Connection | None = None) -> None:
    db = conn or get_db()
    db.execute("DELETE FROM cache WHERE key IN (?, ?)", (key, _FAIL + key))
    db.commit()


def clear_prefix(prefix: str, conn: sqlite3.Connection | None = None) -> int:
    """Delete all cache keys starting with `prefix`. Returns rows removed."""
    db = conn or get_db()
    cur = db.execute("DELETE FROM cache WHERE substr(key, 1, length(?)) = ?",
                     (prefix, prefix))
    _clear_backoff(db, prefix)
    db.commit()
    return cur.rowcount


def clear_backoff(prefix: str, conn: sqlite3.Connection | None = None) -> None:
    """Let keys starting with `prefix` be fetched again straight away."""
    db = conn or get_db()
    _clear_backoff(db, prefix)
    db.commit()


def _clear_backoff(db: sqlite3.Connection, prefix: str) -> None:
    db.execute("DELETE FROM cache WHERE substr(key, 1, length(?)) = ?",
               (_FAIL + prefix, _FAIL + prefix))


# Short-lived bookkeeping rows that nothing reads once they have expired.
_TRANSIENT_PREFIXES = (_FAIL, "authfail:", "notified:", "news:")


def prune(conn: sqlite3.Connection | None = None) -> int:
    """Drop transient rows that expired more than a week ago. Prices, FX and
    dividend entries are kept: they are the fallback when Yahoo is down."""
    db = conn or get_db()
    removed = 0
    for prefix in _TRANSIENT_PREFIXES:
        removed += db.execute(
            "DELETE FROM cache WHERE substr(key, 1, length(?)) = ? AND "
            "strftime('%s', fetched_at) + ttl_seconds < strftime('%s', 'now') - 604800",
            (prefix, prefix)).rowcount
    db.commit()
    return removed


# Backdating fetched_at makes an entry stale without discarding its value.
_EXPIRED = "1970-01-01T00:00:00Z"


def expire(key: str, conn: sqlite3.Connection | None = None) -> None:
    """Force the next read of `key` to refetch, keeping the old value so it can
    still be served (flagged stale) if the refetch fails."""
    db = conn or get_db()
    db.execute("UPDATE cache SET fetched_at = ? WHERE key = ?", (_EXPIRED, key))
    db.execute("DELETE FROM cache WHERE key = ?", (_FAIL + key,))
    db.commit()


def expire_prefix(prefix: str, conn: sqlite3.Connection | None = None) -> int:
    """`expire` every key starting with `prefix`. Returns rows touched."""
    db = conn or get_db()
    cur = db.execute(
        "UPDATE cache SET fetched_at = ? WHERE substr(key, 1, length(?)) = ?",
        (_EXPIRED, prefix, prefix))
    _clear_backoff(db, prefix)
    db.commit()
    return cur.rowcount


def cached_call(key: str, ttl_seconds: int, fetch: Callable[[], Any],
                conn: sqlite3.Connection | None = None) -> dict:
    """Core cache-aside helper.

    Returns {"value": <data>, "stale": bool, "fetched_at": iso, "source": ...}.

    - Fresh cache hit  -> return cached value, stale=False.
    - Miss / expired   -> call fetch(); on success store + return fresh;
                          on failure fall back to any stale cached value
                          (stale=True), else re-raise. Either way the key then
                          backs off for FAILURE_BACKOFF_SECONDS; a manual
                          refresh (`expire`) clears that.
    """
    db = conn or get_db()
    entry = get_entry(key, conn=db)
    if entry and entry["fresh"]:
        return {
            "value": entry["value"],
            "stale": False,
            "fetched_at": entry["fetched_at"],
            "source": "cache",
        }
    stale = None if entry is None else {
        "value": entry["value"],
        "stale": True,
        "fetched_at": entry["fetched_at"],
        "source": "stale",
    }
    if _within_ttl(_FAIL + key, conn=db):
        if stale is not None:
            return stale
        raise UpstreamBackoff(f"{key}: last fetch failed, retrying shortly")
    try:
        value = fetch()
    except Exception:
        set_value(_FAIL + key, {}, FAILURE_BACKOFF_SECONDS, conn=db)
        if stale is not None:  # serve stale on upstream failure
            return stale
        raise
    set_value(key, value, ttl_seconds, conn=db)
    return {
        "value": value,
        "stale": False,
        "fetched_at": utcnow_iso(),
        "source": "live",
    }
