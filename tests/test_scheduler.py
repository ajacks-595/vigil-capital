"""Background checks: when they run, what they do, and that only one worker does them."""
import threading
from datetime import datetime, timedelta, timezone

import pytest

from app import cache
from app.services import dashboard, notify, scheduler


def _add(c, **extra):
    r = c.post("/api/holdings", json={"ticker": "AAA", "shares": 100, "price_per_share": 20,
                                      "purchase_date": "2026-01-05", **extra})
    assert r.status_code == 201


def _data(c, url):
    return c.get(url).get_json()["data"]


@pytest.mark.parametrize("when,minutes", [
    ("2026-12-29 14:30", 15),   # Tuesday, New York open
    ("2026-12-29 21:30", 15),   # just after the winter close
    ("2026-12-29 22:00", 360),  # overnight
    ("2026-12-29 03:00", 360),
    ("2026-12-26 14:30", 360),  # Saturday
])
def test_interval(when, minutes):
    now = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    assert scheduler.interval_minutes(now, 15) == minutes
    assert scheduler.interval_minutes(now, 600) == 600  # never more often than asked


def test_check_records_the_day_and_alerts_with_no_page_open(live, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "_spawn", lambda fn, *a: sent.extend(m for _, m in a[2]))
    live.put("/api/settings", json={"notify_webhook_type": "discord",
                                    "notify_webhook_url": "https://hooks.example/x"})
    _add(live, stop_loss=60)
    app = live.application
    assert _data(live, "/api/checks")["last"] is None
    assert scheduler.tick(app) is True
    for book in ("all", "dividend"):
        assert len(_data(live, f"/api/snapshots?days=0&book={book}")) == 1
    assert len(sent) == 1 and "stop-loss breached" in sent[0]
    status = _data(live, "/api/checks")
    assert status["enabled"] and status["last"]["ok"] and status["last"]["holdings"] == 1
    assert scheduler.tick(app) is False  # not due again yet


def test_due_again_after_the_interval(live):
    app = live.application
    scheduler.tick(app)
    now = datetime.now(timezone.utc)
    with app.app_context():
        gap = scheduler.interval_minutes(now, 15)
        assert scheduler.is_due(now, 15) is False
        past = (now - timedelta(minutes=gap + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        db = dashboard.repo.get_db()
        db.execute("UPDATE cache SET fetched_at = ? WHERE key = ?",
                   (past, dashboard.LAST_CHECK_KEY))
        db.commit()
        assert scheduler.is_due(now, 15) is True


def test_failure_is_reported_and_does_not_stop_later_checks(live, monkeypatch):
    def boom():
        raise RuntimeError("no")
    monkeypatch.setattr(dashboard, "run_checks", boom)
    assert scheduler.tick(live.application) is True
    assert _data(live, "/api/checks")["last"]["ok"] is False


def test_outage_records_no_snapshot(live, yahoo):
    _add(live)
    with live.application.app_context():
        cache.clear_prefix("price:")
    yahoo.down.add("*")
    scheduler.tick(live.application)
    assert _data(live, "/api/snapshots?days=0") == []


def test_only_one_worker_runs_checks_and_another_takes_over(live, monkeypatch):
    ran, changed = [], threading.Condition()

    def tick(app):
        with changed:
            ran.append(threading.current_thread().name)
            changed.notify_all()
    monkeypatch.setattr(scheduler, "tick", tick)
    monkeypatch.setattr(scheduler, "_POLL_SECONDS", 0.01)
    stops = {n: threading.Event() for n in ("a", "b")}
    threads = {n: threading.Thread(target=scheduler._loop, args=(live.application, s), name=n)
               for n, s in stops.items()}
    for t in threads.values():
        t.start()
    try:
        with changed:
            assert changed.wait_for(lambda: len(ran) >= 5, timeout=10)
            leader = ran[0]
            assert set(ran) == {leader}
        stops[leader].set()
        threads[leader].join()
        with changed:
            assert changed.wait_for(lambda: ran[-1] != leader, timeout=10)
    finally:
        for s in stops.values():
            s.set()
        for t in threads.values():
            t.join()


def test_zero_turns_checks_off(live):
    live.application.config["CHECK_INTERVAL_MINUTES"] = 0
    assert scheduler.start(live.application) is None
    assert _data(live, "/api/checks")["enabled"] is False
