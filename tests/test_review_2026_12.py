"""Regressions for the 2026-12-29 review: data that went missing or drifted, sold
positions that stayed live, the dividend lifecycle, outages, and odd input."""
import multiprocessing
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app import cache
from app import repository as repo

TODAY = datetime.now(timezone.utc).date()


def D(days):
    return (TODAY + timedelta(days=days)).isoformat()


def ok(resp, status=200):
    assert resp.status_code == status, resp.get_json()
    return resp.get_json()["data"]


def add(c, ticker="AAA", shares=100, price=20, currency="GBP", bought=-200, **extra):
    return ok(c.post("/api/holdings", json={
        "ticker": ticker, "shares": shares, "price_per_share": price,
        "price_currency": currency, "purchase_date": None if bought is None else D(bought), **extra}), 201)["id"]


def sell(c, hid, shares=100, when=-1):
    ok(c.post(f"/api/holdings/{hid}/sales", json={
        "shares": shares, "price_per_share": 25, "sale_date": D(when)}), 201)


def portfolio(c, book="all"):
    return ok(c.get(f"/api/portfolio?book={book}"))


def calendar(c):
    return ok(c.get("/api/dividends/calendar?days=150"))


def unconfirmed(c):
    return ok(c.get("/api/dividends/unconfirmed"))


def refresh(c):
    ok(c.post("/api/refresh", json={}))


# --------------------------------------------------------------------------- #
# Snapshot history survives being keyed by book
# --------------------------------------------------------------------------- #

OLD_SCHEMA = """
CREATE TABLE holdings(id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL UNIQUE,
  name TEXT, currency TEXT NOT NULL DEFAULT 'USD', account_type TEXT NOT NULL DEFAULT 'GIA',
  target_price REAL, stop_loss REAL, alert_threshold_pct REAL NOT NULL DEFAULT 5.0,
  notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE snapshots(date TEXT PRIMARY KEY, total_value_gbp REAL, total_cost_gbp REAL,
  price_gain_gbp REAL, total_return_gbp REAL, income_all_time_gbp REAL,
  created_at TEXT NOT NULL);
"""


def _old_db(path, days=10):
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.executemany("INSERT INTO snapshots VALUES(?,?,1,1,1,1,'x')",
                   [(D(-i), 100 + i) for i in range(1, days + 1)])
    db.commit()
    db.close()


def test_migrated_history_is_what_the_chart_asks_for(tmp_path):
    from app import create_app
    from tests.conftest import PROXY_LOGIN, signed_in
    path = str(tmp_path / "old.db")
    _old_db(path)
    c = signed_in(create_app({"DB_PATH": path, **PROXY_LOGIN})).test_client()
    rows = ok(c.get("/api/snapshots?days=365&book=dividend"))  # the chart's request
    assert [r["total_value_gbp"] for r in rows] == [100 + i for i in range(10, 0, -1)]
    create_app({"DB_PATH": path})  # idempotent
    assert len(ok(c.get("/api/snapshots?days=0&book=dividend"))) == 10


def test_restoring_an_old_backup_keeps_the_chart(live):
    snaps = [{"date": D(-i), "total_value_gbp": 5.0, "created_at": "x"} for i in (3, 2, 1)]
    ok(live.post("/api/restore", json={"version": 1, "tables": {
        "holdings": [], "purchases": [], "sales": [], "dividends": [], "snapshots": snaps}}))
    assert len(ok(live.get("/api/snapshots?days=0&book=dividend"))) == 3


def test_whole_portfolio_values_do_not_enter_the_dividend_history(live):
    """Once a swing book exists, an `all` value is not the dividend book's value."""
    add(live, "SWNG", book="swing")
    with live.application.app_context():
        for day in (D(-5), D(0)):
            repo.upsert_snapshot(date=day, book="all", total_value_gbp=9, total_cost_gbp=1,
                                 price_gain_gbp=1, total_return_gbp=1, income_all_time_gbp=0)
    from app.db import init_db
    init_db(live.application.config["DB_PATH"])
    assert [r["date"] for r in ok(live.get("/api/snapshots?days=0&book=dividend"))] == [D(-5)]


# --------------------------------------------------------------------------- #
# Exchange rates
# --------------------------------------------------------------------------- #

def test_missing_trade_rate_is_filled_in_later_and_cost_stops_moving(live, yahoo):
    hid = add(live, currency="USD", bought=0)  # Yahoo has no rate for today yet
    h = portfolio(live)["holdings"][0]
    assert h["fx_approximate"] is True and h["cost_gbp"] == 1600.0
    yahoo.fx_on_date[D(0)] = 0.75
    refresh(live)
    h = portfolio(live)["holdings"][0]
    assert h["fx_approximate"] is False and h["cost_gbp"] == 1500.0
    yahoo.fx = 0.6
    refresh(live)
    assert portfolio(live)["holdings"][0]["cost_gbp"] == 1500.0
    assert ok(live.get(f"/api/holdings/{hid}"))["purchases"][0]["fx_rate"] == 0.75


def test_missing_trade_rate_is_not_requested_on_every_load(live, yahoo):
    add(live, currency="USD", bought=0)
    yahoo.calls.clear()
    for _ in range(5):
        portfolio(live)
    assert yahoo.calls.get("fx_on_date", 0) <= 1


def test_other_currencies_use_their_own_rate_or_none(live, yahoo):
    yahoo.quotes["SAP.DE"] = {"price_usd": 100.0, "currency": "EUR"}
    add(live, "SAP.DE", shares=10, price=80)
    data = portfolio(live)
    assert data["holdings"][0]["current_value_gbp"] is None  # not the dollar rate
    assert data["summary"]["unpriced_tickers"] == ["SAP.DE"]
    yahoo.rates["EUR"] = 0.87
    refresh(live)
    assert portfolio(live)["holdings"][0]["current_value_gbp"] == 870.0


def test_subunit_currencies(live, yahoo):
    from app.services import fx
    yahoo.rates.update(ZAR=0.04, ILS=0.2)
    with live.application.app_context():
        rates, _ = fx.get_rates(["ZAc", "ILA", "USD", "GBp", None])
    assert rates == pytest.approx({"ZAC": 0.0004, "ILA": 0.002})


# --------------------------------------------------------------------------- #
# Closed positions are inert
# --------------------------------------------------------------------------- #

def test_sold_position_without_a_quote_does_not_block_the_dashboard(live, yahoo):
    add(live, "LIVE")
    sell(live, add(live, "GONE"))
    yahoo.down.add("GONE")
    refresh(live)
    summary = portfolio(live)["summary"]
    assert summary["values_incomplete"] is False and summary["total_value_gbp"] == 4000.0
    assert len(ok(live.get("/api/snapshots?days=0"))) == 1


def test_sold_position_sends_no_alert_and_needs_no_quote(live, yahoo, monkeypatch):
    from app.services import notify
    sent = []
    monkeypatch.setattr(notify, "_spawn", lambda fn, *a: sent.extend(a[2]))
    ok(live.put("/api/settings", json={"notify_webhook_type": "discord",
                                       "notify_webhook_url": "https://hooks.example/x"}))
    hid = add(live, stop_loss=60)
    portfolio(live)
    assert len(sent) == 1  # still held: the stop at 60 is breached at 50
    sell(live, hid, when=-1)
    with live.application.app_context():
        cache.clear_prefix("notified:")
    yahoo.calls.clear()
    refresh(live)
    assert portfolio(live)["holdings"][0]["alert_state"] == "none" and len(sent) == 1
    ok(live.get("/api/news"))
    ok(live.get("/api/sparklines"))
    assert not {"quote", "news", "prices"} & set(yahoo.calls)


def test_missing_quote_leaves_that_holding_out_of_xirr(live, yahoo):
    add(live, "GOOD")
    good = portfolio(live)["summary"]["xirr_pct"]
    hid = add(live, "BAD")
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": D(-60), "pay_date": D(-50), "amount_received_gbp": 40}), 201)
    yahoo.down.add("BAD")
    with live.application.app_context():
        cache.delete("price:BAD")
    summary = portfolio(live)["summary"]
    assert summary["xirr_pct"] == good and summary["xirr_excluded_tickers"] == ["BAD"]


# --------------------------------------------------------------------------- #
# One dividend, from announcement to confirmation
# --------------------------------------------------------------------------- #

def test_dividend_is_offered_exactly_once_until_recorded(live, yahoo):
    yahoo.meta["AAA"] = {"upcoming_ex_date": D(12), "upcoming_pay_date": D(30)}
    add(live)

    def seen():
        return [(r["ex_date"], r["pay_date"]) for r in calendar(live) + unconfirmed(live)]
    assert seen() == [(D(12), D(30))]
    yahoo.meta["AAA"]["upcoming_ex_date"] = D(10)  # Yahoo revises the date
    refresh(live)
    assert seen() == [(D(10), D(30))]
    # It goes ex, then Yahoo moves on to a later dividend before this one is paid.
    yahoo.history["AAA"] = [{"ex_date": D(-5), "amount_per_share": 1.0}]
    yahoo.meta["AAA"] = {"upcoming_ex_date": D(-5), "upcoming_pay_date": D(4)}
    refresh(live)
    yahoo.meta["AAA"] = {"upcoming_ex_date": D(85), "upcoming_pay_date": None}
    refresh(live)
    assert seen() == [(D(-5), D(4)), (D(85), None)]  # the pay date is still known


@pytest.mark.parametrize("record", [
    {"ex_date": D(-20), "pay_date": D(-3)},  # from the "Received" button
    {"pay_date": D(-1)},                     # typed in, or a broker: no ex-date
    {"ex_date": D(-18), "pay_date": D(-3)},  # ex-date off by two days
])
def test_paid_dividend_waits_for_confirmation_then_disappears(live, yahoo, record):
    yahoo.history["AAA"] = [{"ex_date": D(-20), "amount_per_share": 1.0}]
    yahoo.meta["AAA"] = {"upcoming_ex_date": D(-20), "upcoming_pay_date": D(-3)}
    hid = add(live)
    assert calendar(live) == []
    [row] = unconfirmed(live)
    assert (row["ticker"], row["shares"], row["projected_amount_gbp"]) == ("AAA", 100, 68.0)  # £80 less 15% US tax
    ok(live.post(f"/api/holdings/{hid}/dividends",
                 json={**record, "amount_received_gbp": 68}), 201)
    assert calendar(live) == [] and unconfirmed(live) == []


def test_one_record_covers_only_one_of_two_nearby_dividends(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-90), "amount_per_share": 1.0},
                            {"ex_date": D(-87), "amount_per_share": 0.2}]
    hid = add(live)
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": D(-90), "pay_date": D(-70), "amount_received_gbp": 68}), 201)
    assert [r["ex_date"] for r in unconfirmed(live)] == [D(-87)]


def test_only_dividends_you_were_entitled_to_are_listed(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-d), "amount_per_share": 1.0} for d in (300, 150, 60)]
    sell(live, add(live, bought=-200), when=-100)
    assert [r["ex_date"] for r in unconfirmed(live)] == [D(-150)]


def test_undated_purchase_does_not_claim_old_dividends(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-d), "amount_per_share": 1.0} for d in (300, 150)]
    add(live, bought=None)
    assert unconfirmed(live) == []


def test_dismissing_and_undoing(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-90), "amount_per_share": 1.0}]
    hid = add(live)
    [row] = unconfirmed(live)
    url = f"/api/dividends/{row['id']}/dismissed"
    ok(live.put(url, json={"dismissed": True}))
    refresh(live)  # a sync must not bring it back
    assert unconfirmed(live) == []
    ok(live.put(url, json={"dismissed": False}))
    assert len(unconfirmed(live)) == 1
    assert live.put(url, json={"dismissed": "yes"}).status_code == 400
    assert live.put("/api/dividends/999/dismissed", json={"dismissed": True}).status_code == 404
    got = ok(live.post(f"/api/holdings/{hid}/dividends", json={"amount_received_gbp": 5}), 201)
    assert live.put(f"/api/dividends/{got['id']}/dismissed",
                    json={"dismissed": True}).status_code == 400


def test_previous_pay_date_does_not_hide_the_next_dividend(live, yahoo):
    yahoo.meta["AAA"] = {"upcoming_ex_date": D(10), "upcoming_pay_date": D(-60)}
    add(live)
    assert [(r["ex_date"], r["pay_date"]) for r in calendar(live)] == [(D(10), None)]


def test_sync_keeps_a_yahoo_row_marked_received(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-30), "amount_per_share": 1.0}]
    hid = add(live)
    [row] = ok(live.get(f"/api/dividends/history?holding_id={hid}"))
    ok(live.put(f"/api/dividends/{row['id']}",
                json={"status": "received", "amount_received_gbp": 70}))
    refresh(live)
    [row] = ok(live.get(f"/api/dividends/history?holding_id={hid}"))
    assert (row["status"], row["amount_received_gbp"]) == ("received", 70)


def test_a_failed_history_download_deletes_nothing(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-d), "amount_per_share": 1.0} for d in (190, 100)]
    hid = add(live)
    yahoo.meta["AAA"] = {"history": None, "upcoming_ex_date": D(20)}
    yahoo.history["AAA"] = []
    refresh(live)
    assert len(ok(live.get(f"/api/dividends/history?holding_id={hid}"))) == 3


# --------------------------------------------------------------------------- #
# Outages and upstream traffic
# --------------------------------------------------------------------------- #

def test_outage_backs_off_and_refresh_retries_at_once(live, yahoo):
    for t in ("AAA", "BBB", "CCC"):
        add(live, t)
    portfolio(live)
    refresh(live)
    yahoo.down.add("*")
    yahoo.calls.clear()
    for _ in range(5):
        assert portfolio(live)["summary"]["prices_stale"] is True
    assert yahoo.calls["quote"] == 3  # once per ticker, not once per load
    yahoo.down.clear()
    refresh(live)
    assert portfolio(live)["summary"]["prices_stale"] is False


def test_failed_dividend_sync_is_retried_soon(live, yahoo):
    yahoo.down.add("*")
    add(live)
    portfolio(live)
    with live.application.app_context():
        assert cache.get_entry("divsync:AAA:1")["ttl_seconds"] <= 600


def test_each_ticker_costs_one_request_of_each_kind(live, yahoo):
    add(live)
    with live.application.app_context():
        for prefix in ("price:", "div", "fx:"):
            cache.clear_prefix(prefix)
    yahoo.calls.clear()
    h = portfolio(live)["holdings"][0]
    assert yahoo.calls == {"info": 1, "quote": 1, "fx": 1}
    assert h["name"] == "AAA plc"  # the name now comes with the dividend info


def test_refresh_also_renews_sparklines(live, yahoo):
    add(live)
    live.get("/api/sparklines")
    refresh(live)
    live.get("/api/sparklines")
    assert yahoo.calls["prices"] == 2


def test_prune_drops_only_expired_bookkeeping(live):
    with live.application.app_context():
        for key in ("notified:A:x", "price:A", "fail:price:A"):
            cache.set_value(key, {}, 60)
        repo.get_db().execute("UPDATE cache SET fetched_at = '2020-01-01T00:00:00Z'")
        cache.set_value("notified:B:x", {}, 60)
        assert cache.prune() == 2
        assert cache.get_entry("price:A") and cache.get_entry("notified:B:x")


# --------------------------------------------------------------------------- #
# Odd input
# --------------------------------------------------------------------------- #

def test_blank_fields_never_give_a_500(live):
    ok(live.put("/api/settings", json={"alert_threshold_pct": "8"}))
    hid = add(live)
    ok(live.post(f"/api/holdings/{hid}/dividends", json={"amount_received_gbp": 5}), 201)
    sell(live, hid, shares=1)
    detail = ok(live.get(f"/api/holdings/{hid}"))
    targets = {
        f"/api/holdings/{hid}": ["ticker", "name", "account_type", "book", "notes",
                                 "target_price", "stop_loss", "alert_threshold_pct"],
        f"/api/purchases/{detail['purchases'][0]['id']}": [
            "shares", "price_per_share", "price_currency", "fees", "fx_rate",
            "purchase_date", "note"],
        f"/api/sales/{detail['sales'][0]['id']}": [
            "shares", "price_per_share", "price_currency", "fees", "fx_rate",
            "sale_date", "note"],
        f"/api/dividends/{detail['dividends'][0]['id']}": [
            "ex_date", "pay_date", "amount_per_share", "amount_received_gbp",
            "shares_at_record", "currency", "frequency", "status", "note"],
    }
    for url, fields in targets.items():
        for field in fields:
            for blank in ("", None):
                r = live.put(url, json={field: blank})
                assert r.status_code in (200, 400), (url, field, blank, r.get_json())
    band = ok(live.get(f"/api/holdings/{hid}"))["holding"]["alert_threshold_pct"]
    assert band == 8  # blank means the default from Settings


@pytest.mark.parametrize("url,status", [
    ("/api/snapshots?days=99999999999", 200), ("/api/snapshots?days=-5", 200),
    ("/api/benchmark?days=99999999999", 200),
    ("/api/dividends/calendar?days=99999999999", 200),
    ("/api/dividends/history?holding_id=99999999999999999999", 400),
    ("/api/dividends/history?holding_id=%C2%B2", 400),
    ("/api/holdings/99999999999999999999", 404),
])
def test_out_of_range_numbers(live, url, status):
    assert live.get(url).status_code == status


def test_oversized_body_is_refused_with_the_envelope(live):
    live.application.config["MAX_CONTENT_LENGTH"] = 1000
    r = live.post("/api/restore", json={"tables": {}, "pad": "x" * 2000})
    assert r.status_code == 413 and r.get_json()["success"] is False


def test_adding_a_ticker_twice_at_once_is_a_409(live, monkeypatch):
    add(live)
    monkeypatch.setattr(repo, "get_holding_by_ticker", lambda *_: None)  # lost the race
    assert live.post("/api/holdings", json={"ticker": "AAA"}).status_code == 409
    other = ok(live.post("/api/holdings", json={"ticker": "BBB"}), 201)["id"]
    assert live.put(f"/api/holdings/{other}", json={"ticker": "AAA"}).status_code == 409


@pytest.mark.parametrize("target", ["/\t/evil.example", "/\n/evil.example", "/\\evil.example",
                                    "/x\\..\\\\evil.example", "//evil.example", "https://evil.example"])
def test_login_redirect_stays_local(target):
    from app.security import _safe_next
    assert _safe_next(target) == "/"
    assert _safe_next("/?tab=1#x") == "/?tab=1#x"


def test_webhook_redirect_is_a_failure_not_followed(live, monkeypatch):
    from app.services import notify
    seen = {}

    class Http:
        @staticmethod
        def post(url, **kw):
            seen.update(kw)
            return type("R", (), {"status_code": 302})()
    monkeypatch.setattr(notify, "requests", Http)
    ok(live.put("/api/settings", json={"notify_webhook_type": "discord",
                                       "notify_webhook_url": "https://hooks.example/x"}))
    assert live.post("/api/notify/test", json={}).status_code == 400
    assert seen["allow_redirects"] is False


# --------------------------------------------------------------------------- #
# Two workers starting at once
# --------------------------------------------------------------------------- #

def _init(path, barrier, results):
    from app.db import init_db
    barrier.wait()
    try:
        init_db(path)
        results.put("ok")
    except Exception as exc:  # noqa: BLE001 - reported to the parent
        results.put(repr(exc))


@pytest.mark.parametrize("old", [False, True])
def test_workers_can_start_together(tmp_path, old):
    ctx = multiprocessing.get_context("fork")
    for i in range(12):  # about a third of starts failed before the lock
        path = str(tmp_path / f"{i}.db")
        if old:
            _old_db(path, days=2)
        results, barrier = ctx.Queue(), ctx.Barrier(2)
        workers = [ctx.Process(target=_init, args=(path, barrier, results)) for _ in range(2)]
        for w in workers:
            w.start()
        assert [results.get(timeout=20) for _ in workers] == ["ok", "ok"]
        for w in workers:
            w.join()
