"""Background checks, so alerts and the daily value point don't depend on someone
having the dashboard open.

One daemon thread per gunicorn worker. The workers compete for a file lock next to
the database, so exactly one of them does the work; if that worker is recycled, the
lock is released and another takes over within a minute. Started from wsgi.py only,
never by create_app, so tests and command-line tools don't start it.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone

from .. import cache
from . import dashboard

logger = logging.getLogger(__name__)

_POLL_SECONDS = 60
_QUIET_MINUTES = 6 * 60
_KEEP_STATUS = 60 * 60 * 24 * 30


def interval_minutes(now: datetime, configured: int) -> int:
    """Minutes between checks at `now`. The configured interval applies on weekdays
    from 07:00 to 21:30 UTC, which covers the London and New York sessions and the
    US close in summer and winter; otherwise prices don't move, so every 6 hours is
    enough to give each day its snapshot."""
    trading = now.weekday() < 5 and (7, 0) <= (now.hour, now.minute) <= (21, 30)
    return configured if trading else max(configured, _QUIET_MINUTES)


def last_check() -> dict | None:
    """{ran_at, ok, ...} of the most recent background check, or None."""
    entry = cache.get_entry(dashboard.LAST_CHECK_KEY)
    return {"ran_at": entry["fetched_at"], **entry["value"]} if entry else None


def is_due(now: datetime, configured: int) -> bool:
    entry = cache.get_entry(dashboard.LAST_CHECK_KEY)
    return entry is None or entry["age_seconds"] >= interval_minutes(now, configured) * 60


def tick(app) -> bool:
    """Run a check if one is due. Returns whether it ran. Never raises."""
    try:
        with app.app_context():
            if not is_due(datetime.now(timezone.utc), app.config["CHECK_INTERVAL_MINUTES"]):
                return False
            try:
                result = {"ok": True, **dashboard.run_checks()}
            except Exception:  # noqa: BLE001
                logger.exception("background check failed")
                result = {"ok": False}
            cache.set_value(dashboard.LAST_CHECK_KEY, result, _KEEP_STATUS)
            return True
    except Exception:  # noqa: BLE001 - e.g. a locked database; try again next time
        logger.warning("background check could not run", exc_info=True)
        return False


def _loop(app, stop: threading.Event) -> None:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX dev machine, one process
        fcntl = None
    with open(f"{app.config['DB_PATH']}.checks.lock", "w") as fh:
        leading = fcntl is None
        while True:
            if not leading and fcntl is not None:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    leading = True
                    logger.info("background checks running in this worker")
                except OSError:
                    pass  # another worker is doing them
            if leading:
                tick(app)
            if stop.wait(_POLL_SECONDS):
                return


def start(app) -> threading.Event | None:
    """Start the background thread. Returns the event that stops it, or None when
    CHECK_INTERVAL_MINUTES is 0."""
    if app.config["CHECK_INTERVAL_MINUTES"] <= 0:
        logger.info("background checks are off (CHECK_INTERVAL_MINUTES=0)")
        return None
    stop = threading.Event()
    threading.Thread(target=_loop, args=(app, stop), name="checks", daemon=True).start()
    return stop
