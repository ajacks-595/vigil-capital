"""Regressions from the second outside review of 2026-12-30: alerts after a share split,
dividends and trades kept apart between brokers, and what an outage used to lose."""
import os
import shutil
import subprocess
import threading

import pytest

from app import cache
from app import repository as repo
from app.services import notify, t212
from tests.test_review_2026_12 import D, add, calendar, ok, portfolio, refresh
from tests.test_t212_review import (  # noqa: F401 - fixtures
    _app,
    broker,
    client,
    income,
    ledger,
    order,
    payment,
    received,
    sync,
)


def position(qty, ticker="NVDA_US_EQ"):
    return {"quantity": qty, "instrument": {"ticker": ticker}}


def held(c, ticker="NVDA", account="GIA"):
    return next((h for h in portfolio(c)["holdings"]
                 if (h["ticker"], h["account_type"]) == (ticker, account)), None)


def touched(c, hid, days):
    """Make the target and stop-loss that many days old."""
    with c.application.app_context():
        repo.get_db().execute("UPDATE holdings SET levels_set_at = ? WHERE id = ?",
                              (D(days) + "T09:00:00Z", hid))
        repo.commit()


@pytest.fixture
def messages(monkeypatch):
    """What the webhook is sent, delivered at once."""
    sent = []
    monkeypatch.setattr(notify, "_post", lambda kind, url, text: (sent.append(text), (True, "sent"))[1])
    monkeypatch.setattr(notify, "_spawn", lambda run, *args: run(*args))
    return sent


def webhook(c):
    ok(c.put("/api/settings", json={"notify_webhook_type": "discord",
                                    "notify_webhook_url": "https://hooks.example.com/x"}))


# --------------------------------------------------------------------------- #
# R07: the target and stop-loss after a share split
# --------------------------------------------------------------------------- #

def test_a_split_from_the_broker_moves_the_target_and_stop(client, broker, yahoo, messages):  # noqa: F811
    broker.orders, broker.positions = [order(1, qty=2, net=-800, days=-100)], [position(2)]
    yahoo.quotes["NVDA"] = {"price_usd": 500.0}
    sync(client)
    webhook(client)
    hid = held(client)["id"]
    ok(client.put(f"/api/holdings/{hid}", json={"target_price": 700, "stop_loss": 400}))
    touched(client, hid, -30)
    broker.positions, yahoo.splits["NVDA"] = [position(20)], [{"date": D(-1), "ratio": 10.0}]
    yahoo.quotes["NVDA"] = {"price_usd": 50.0}
    refresh(client)  # syncs, too
    h = held(client)
    assert (h["shares"], h["target_price"], h["stop_loss"], h["alert_state"]) == (20, 70, 40, "none")
    assert messages == []


def test_levels_set_since_the_split_are_left_alone(client, broker, yahoo):  # noqa: F811
    """A share bought before a split years ago, with a stop chosen from today's price."""
    hid = received(client)
    ok(client.put(f"/api/holdings/{hid}", json={"stop_loss": 40}))
    broker.orders, broker.positions = [order(1, qty=2, net=-800, days=-900)], [position(20)]
    yahoo.splits["NVDA"] = [{"date": D(-500), "ratio": 10.0}]
    assert len(sync(client)["splits"]) == 1
    assert held(client)["stop_loss"] == 40


def test_recording_a_suggested_split_moves_them_too(live, yahoo):
    hid = add(live, shares=10, price=30, bought=-100, target_price=90, stop_loss=60)
    touched(live, hid, -30)
    body = {"split_date": D(-5), "new_shares": 3, "old_shares": 1}
    got = ok(live.post(f"/api/holdings/{hid}/splits", json=body), 201)
    assert (got["target_price"], got["stop_loss"]) == (30, 20)
    # Taken out and put back, they aren't divided twice.
    ok(live.delete(f"/api/splits/{got['id']}"))
    assert ok(live.post(f"/api/holdings/{hid}/splits", json=body), 201)["stop_loss"] is None
    assert held(live, "AAA")["stop_loss"] == 20


def test_no_false_alarm_before_the_split_is_recorded(live, yahoo, messages):
    webhook(live)
    yahoo.quotes["AAA"] = {"price_usd": 500.0}
    hid = add(live, shares=10, price=300, bought=-100, stop_loss=400)
    touched(live, hid, -30)
    assert held(live, "AAA")["alert_state"] == "none"
    ok(live.get("/api/splits/suggested"))  # Yahoo's list is now cached, without the split
    yahoo.quotes["AAA"], yahoo.splits["AAA"] = {"price_usd": 50.0}, [{"date": D(0), "ratio": 10.0}]
    with live.application.app_context():
        cache.expire_prefix("price:")
        cache.expire_prefix("splits:")
    for _ in range(2):
        h = held(live, "AAA")
        assert h["alert_state"] == "none" and h["split_waiting"]["new_shares"] == 10
    text, = messages
    assert "10 for 1" in text and "stop-loss breached" not in text
    # Settled as "already counted", the alert is real again.
    ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(0), "new_shares": 10, "old_shares": 1, "ignore": True}), 201)
    assert held(live, "AAA")["alert_state"] == "stop_breached" and "stop-loss breached" in messages[1]


@pytest.mark.parametrize("split_day,edited", [(-40, -60), (-3, -1)])
def test_an_old_or_seen_split_doesnt_silence_alerts(live, yahoo, split_day, edited):
    hid = add(live, shares=10, price=300, bought=-100, stop_loss=400)
    touched(live, hid, edited)
    yahoo.splits["AAA"] = [{"date": D(split_day), "ratio": 10.0}]
    h = held(live, "AAA")
    assert h["alert_state"] == "stop_breached"
    assert (h["split_waiting"] or {}).get("held_alert") is None


# --------------------------------------------------------------------------- #
# R08: the same share at another broker
# --------------------------------------------------------------------------- #

def test_a_dividend_from_another_broker_is_kept(client, broker):  # noqa: F811
    hid = received(client, {"pay_date": D(-10), "amount_received_gbp": 20.0, "note": "other broker"})
    ok(client.post(f"/api/holdings/{hid}/purchases", json={
        "shares": 50, "price_per_share": 8, "purchase_date": D(-300)}), 201)
    broker.orders, broker.dividends = [order(1, qty=60, net=-500, days=-200)], [payment("r1", 24.0, -9)]
    broker.positions = [position(60)]
    assert len(sync(client)["conflicts"]) == 1
    assert (None, D(-10), 20.0, False) in income(client)  # untouched while the question is open
    got = ok(client.put(f"/api/holdings/{hid}/trades-source", json={"use": "both"}))
    assert sorted(income(client)) == [(None, D(-10), 20.0, False), (None, D(-9), 24.0, True)]
    line, = [x for x in got["needs_review"] if "dividend" in x]
    assert "NVDA" in line and "both are counted" in line
    again = sync(client)
    assert len(income(client)) == 2 and again["needs_review"] == []  # said once


def test_replacing_a_typed_dividend_is_reported(client, broker):  # noqa: F811
    received(client, {"pay_date": D(-10), "amount_received_gbp": 20.0},
             {"pay_date": D(-40), "amount_received_gbp": 9.0})
    broker.dividends = [payment("r1", 17.0, -9), payment("r2", 9.0, -40)]
    got = sync(client)
    assert got["dividends_matched"] == [
        {"ticker": "NVDA", "account_type": "GIA", "pay_date": D(-9), "was_gbp": 20.0, "now_gbp": 17.0}]
    assert sync(client)["dividends_matched"] == []


# --------------------------------------------------------------------------- #
# R01: a dividend typed in late, with the date left on the day it was typed
# --------------------------------------------------------------------------- #

def test_a_dividend_dated_the_day_it_was_typed_is_not_doubled(client, broker):  # noqa: F811
    received(client, {"pay_date": D(0), "amount_received_gbp": 20.0})
    broker.dividends = [payment("r1", 20.0, -25)]
    sync(client)
    assert income(client) == [(None, D(-25), 20.0, True)]


def test_a_payment_already_here_isnt_mixed_up_with_a_new_one(client, broker):  # noqa: F811
    broker.dividends = [payment("r1", 20.0, -25)]
    sync(client)
    hid = ok(client.get("/api/holdings"))[0]["id"]
    ok(client.post(f"/api/holdings/{hid}/dividends", json={
        "pay_date": D(0), "amount_received_gbp": 20.0}), 201)
    with client.application.app_context():  # typed later than the import, by the clock
        repo.get_db().execute("UPDATE dividends SET created_at = ? WHERE external_id IS NOT NULL",
                              (D(-20) + "T00:00:00Z",))
        repo.commit()
    sync(client)
    assert len(income(client)) == 2


# --------------------------------------------------------------------------- #
# R02: a holding typed in under the wrong account
# --------------------------------------------------------------------------- #

def in_isa(tmp_path):
    return _app(tmp_path, T212_ACCOUNT_TYPE="ISA").test_client()


def mistyped(c):
    return ok(c.post("/api/holdings", json={
        "ticker": "NVDA", "shares": 10, "price_per_share": 8, "purchase_date": D(-100),
        "account_type": "GIA", "target_price": 90}), 201)["id"]


def test_a_share_typed_under_the_other_account_is_asked_about(tmp_path, yahoo, broker):  # noqa: F811
    c = in_isa(tmp_path)
    hid = mistyped(c)
    broker.orders, broker.positions = [order(1, qty=10, net=-80, days=-100)], [position(10)]
    broker.dividends = [payment("r1", 5.0, -9)]
    for _ in range(2):  # until it is answered
        ask, = sync(c)["conflicts"]
        assert (ask["kind"], ask["holding_id"], ask["account_type"], ask["broker_account"]) == (
            "account", hid, "GIA", "ISA")
        assert [h["account_type"] for h in portfolio(c)["holdings"]] == ["GIA"]  # counted once
    got = ok(c.put(f"/api/holdings/{hid}/trades-source", json={"use": "move"}))
    assert got["conflicts"] == [] and got["mismatches"] == []
    h, = portfolio(c)["holdings"]
    assert (h["id"], h["account_type"], h["shares"], h["target_price"]) == (hid, "ISA", 10, 90)
    assert [p["external_id"] for p in ledger(c)[0]] == ["t212:order:1:fill:1"] and len(income(c)) == 1


def test_or_it_really_is_in_both(tmp_path, yahoo, broker):  # noqa: F811
    c = in_isa(tmp_path)
    hid = mistyped(c)
    broker.orders, broker.positions = [order(1, qty=10, net=-80, days=-100)], [position(10)]
    sync(c)
    assert ok(c.put(f"/api/holdings/{hid}/trades-source", json={"use": "apart"}))["conflicts"] == []
    assert held(c)["shares"] == held(c, account="ISA")["shares"] == 10
    assert sync(c)["conflicts"] == []


@pytest.mark.parametrize("use", ["move", "apart", "broker", "sideways"])
def test_an_answer_needs_its_question(client, broker, use):  # noqa: F811
    hid = received(client)
    r = client.put(f"/api/holdings/{hid}/trades-source", json={"use": use})
    assert r.status_code == (200 if use in ("broker", "apart") else 400)
    assert ok(client.get("/api/holdings"))[0]["account_type"] == "GIA"


def test_the_same_trades_in_both_accounts_are_reported_every_time(tmp_path, yahoo, broker):  # noqa: F811
    """As an earlier version left it: imported, with a notice shown once."""
    c = in_isa(tmp_path)
    broker.orders, broker.positions = [order(1, qty=10, net=-80, days=-100)], [position(10)]
    sync(c)
    mistyped(c)
    for _ in range(2):
        line, = sync(c)["needs_review"]
        assert "NVDA" in line and "counted twice" in line


# --------------------------------------------------------------------------- #
# R03: shares moved to the broker, or from a spin-off, and typed in
# --------------------------------------------------------------------------- #

def test_a_typed_transfer_doesnt_hold_back_new_orders(client, broker):  # noqa: F811
    broker.orders, broker.positions = [order(1, qty=10, net=-80, days=-100)], [position(15)]
    assert len(sync(client)["mismatches"]) == 1
    hid = held(client)["id"]
    ok(client.post(f"/api/holdings/{hid}/purchases", json={
        "shares": 5, "price_per_share": 7, "purchase_date": D(-60), "note": "transfer"}), 201)
    got = sync(client)
    assert got["conflicts"] == [] and got["mismatches"] == []
    broker.orders.insert(0, order(2, qty=3, net=-30, days=-1))
    broker.positions = [position(18)]
    got = sync(client)
    assert (got["conflicts"], got["purchases_added"], got["mismatches"]) == ([], 1, [])
    assert held(client)["shares"] == 18


def test_a_first_import_with_a_transfer_and_a_typed_order(client, broker):  # noqa: F811
    hid = received(client)
    for n, when in ((5, -60), (10, -99)):
        ok(client.post(f"/api/holdings/{hid}/purchases", json={
            "shares": n, "price_per_share": 7, "purchase_date": D(when)}), 201)
    broker.orders, broker.positions = [order(2, qty=3, net=-30, days=-1), order(1, qty=10, net=-80, days=-100)], [position(18)]
    got = sync(client)
    assert (got["conflicts"], got["purchases_added"], held(client)["shares"]) == ([], 1, 18)


def test_a_typed_trade_that_fits_nothing_is_still_asked_about(client, broker):  # noqa: F811
    broker.orders, broker.positions = [order(1, qty=10, net=-80, days=-100)], [position(10)]
    sync(client)
    hid = held(client)["id"]
    ok(client.post(f"/api/holdings/{hid}/purchases", json={
        "shares": 5, "price_per_share": 7, "purchase_date": D(-60)}), 201)
    broker.orders.insert(0, order(2, qty=3, net=-30, days=-1))
    broker.positions = [position(13)]
    ask, = sync(client)["conflicts"]
    assert ask["kind"] == "trades" and held(client)["shares"] == 15


# --------------------------------------------------------------------------- #
# R04, R06, 08, 10, 16, 23
# --------------------------------------------------------------------------- #

def test_before_tax_uses_the_rate_of_the_day(live, yahoo):
    """£170 net of $250 at 0.80. At today's 0.68 that would look like the gross amount."""
    yahoo.fx, yahoo.fx_on_date = 0.68, {D(-100): 0.8, D(-70): 0.8}
    hid = add(live, currency="USD")
    for when, got in ((-100, 170.0), (-70, 200.0), (-40, 170.0)):  # net, gross, no rate known
        ok(live.post(f"/api/holdings/{hid}/dividends", json={
            "pay_date": D(when), "amount_per_share": 2.5, "currency": "USD",
            "amount_received_gbp": got}), 201)
    assert [r["date"] for r in ok(live.get("/api/dividends/before-tax"))] == [D(-70)]


@pytest.mark.parametrize("remove", ["holding", "purchase"])
def test_what_is_deleted_comes_back_whole(client, broker, remove):  # noqa: F811
    broker.orders = [order(i, days=-i, ticker="OLD_US_EQ" if i > 100 else "NVDA_US_EQ") for i in range(1, 121)]
    broker.orders.insert(0, order(500, days=-1, ticker="OLD_US_EQ"))
    sync(client)
    hid = held(client, "OLD")["id"]
    if remove == "holding":
        ok(client.delete(f"/api/holdings/{hid}"))
    else:
        old = [p for p in ledger(client)[0] if p["holding_id"] == hid and "500" not in p["external_id"]]
        ok(client.delete(f"/api/purchases/{old[0]['id']}"))
    assert sync(client)["purchases_added"] == (21 if remove == "holding" else 1)


@pytest.mark.parametrize("ticker,currency", [
    ("BARC.L", "GBp"), ("SAP.DE", "EUR"), ("NESN.SW", "CHF"), ("AAPL", "USD"), ("BRK-B", "USD")])
def test_a_share_added_while_yahoo_is_down_gets_its_exchanges_currency(live, yahoo, ticker, currency):
    yahoo.down = {"*"}
    add(live, ticker)
    assert ok(live.get("/api/holdings"))[0]["currency"] == currency


def test_and_yahoo_corrects_it_later(live, yahoo):
    yahoo.down = {"*"}
    add(live, "VUSD.L")
    yahoo.down, yahoo.quotes["VUSD.L"] = set(), {"currency": "USD"}
    refresh(live)
    portfolio(live)
    assert ok(live.get("/api/holdings"))[0]["currency"] == "USD"


def test_a_quote_without_a_currency_isnt_dollars(monkeypatch):
    from types import SimpleNamespace

    from app.services import market
    monkeypatch.setattr(market, "make_ticker", lambda s: SimpleNamespace(
        fast_info={"last_price": 512.0}, get_info=lambda: {}))
    assert market.fetch_quote("BARC.L")["currency"] is None  # so the stored one is used


GOOD_META = {"annual_dividend_usd": 4.0, "annual_dividend_source": "info.dividendRate",
             "upcoming_ex_date": D(20), "upcoming_pay_date": D(40), "currency": "USD",
             "sector": "Energy", "country": "United States"}
NO_INFO = {"annual_dividend_usd": None, "annual_dividend_source": None, "upcoming_ex_date": None,
           "upcoming_pay_date": None, "currency": None, "sector": None, "country": None,
           "info_ok": False}


@pytest.mark.parametrize("bad", [
    {**NO_INFO, "history": None, "last_amount_per_share": None, "frequency": None},
    NO_INFO,
    {**GOOD_META, "history": None, "last_amount_per_share": None, "frequency": None},
    {**GOOD_META, "history": [], "last_amount_per_share": None, "frequency": None}])
def test_expected_dividends_survive_a_bad_answer(live, yahoo, bad):
    past = [{"ex_date": D(-70), "amount_per_share": 1.0}, {"ex_date": D(-160), "amount_per_share": 1.0}]
    yahoo.history["AAA"], yahoo.meta["AAA"] = past, {**GOOD_META, "history": past}
    add(live, currency="USD")
    before, due = held(live, "AAA")["projected_annual_income_gbp"], calendar(live)
    assert before == 272.0 and len(due) == 1
    yahoo.meta["AAA"] = bad
    if "history" in bad:
        yahoo.history["AAA"] = []
    refresh(live)
    assert held(live, "AAA")["projected_annual_income_gbp"] == before
    assert calendar(live) == due
    with live.application.app_context():
        entry = cache.get_entry("divmeta:AAA")
        assert entry["ttl_seconds"] <= 600  # asked again soon
    yahoo.meta["AAA"] = {**GOOD_META, "annual_dividend_usd": 8.0, "history": past}
    yahoo.history["AAA"] = past
    refresh(live)
    assert held(live, "AAA")["projected_annual_income_gbp"] == 544.0


def test_a_bad_answer_doesnt_replace_a_paid_amount_with_an_estimate(live, yahoo):
    past = [{"ex_date": D(-95), "amount_per_share": 1.0}, {"ex_date": D(-4), "amount_per_share": 0.7}]
    meta = {**GOOD_META, "upcoming_ex_date": D(-4), "last_amount_per_share": 0.7, "history": past}
    yahoo.history["AAA"], yahoo.meta["AAA"] = past, meta
    add(live, currency="USD")
    assert [r["amount_per_share"] for r in calendar(live)] == [0.7]
    yahoo.meta["AAA"], yahoo.history["AAA"] = {**meta, "history": None, "last_amount_per_share": None, "frequency": None}, []
    refresh(live)
    assert [r["amount_per_share"] for r in calendar(live)] == [0.7]


def test_the_page_says_how_old_the_prices_are(live, yahoo):
    add(live, "AAA")
    add(live, "BBB")
    portfolio(live)
    with live.application.app_context():
        repo.get_db().execute("UPDATE cache SET fetched_at = ? WHERE key = 'price:AAA'",
                              (D(-3) + "T10:00:00Z",))
        repo.commit()
    yahoo.down = {"AAA"}
    s = portfolio(live)["summary"]
    assert s["stale_prices"] == [{"ticker": "AAA", "as_of": D(-3) + "T10:00:00Z"}]
    assert D(0) <= s["prices_as_of"][:10] <= D(1)  # the others are up to date
    yahoo.down = {"*"}
    with live.application.app_context():
        cache.expire("price:BBB")
        repo.get_db().execute("UPDATE cache SET fetched_at = ? WHERE key = 'price:BBB'",
                              (D(-1) + "T10:00:00Z",))
        repo.commit()
    s = portfolio(live)["summary"]
    assert s["prices_as_of"] == D(-1) + "T10:00:00Z" and len(s["stale_prices"]) == 2


@pytest.mark.parametrize("spoil", [
    lambda t: t.clear(),
    lambda t: t.update(holdings=[], purchases=[], sales=[], dividends=[], splits=[]),
    lambda t: t.pop("holdings"), lambda t: t.pop("purchases"), lambda t: t.update(purchases=None),
    lambda t: t.pop("dividends"), lambda t: t.update(holdings=["x"])])
def test_an_empty_backup_wipes_nothing(live, spoil):
    add(live)
    backup = ok_json(live)
    spoil(backup["tables"])
    r = live.post("/api/restore", json=backup)
    assert r.status_code == 400 and r.get_json()["error"]
    assert held(live, "AAA")["shares"] == 100


def ok_json(c):
    return c.get("/api/backup").get_json()


def test_an_empty_backup_fits_an_empty_app(live):
    ok(live.post("/api/restore", json=ok_json(live)))


# --------------------------------------------------------------------------- #
# scripts/backup.sh, run for real
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not (shutil.which("curl") and shutil.which("bash")), reason="needs curl and bash")
def test_the_backup_script(tmp_path, yahoo):
    from werkzeug.serving import make_server

    from app import create_app
    from app.security import hash_password
    application = create_app({"DB_PATH": str(tmp_path / "b.db"),
                              "AUTH_PASSWORD_HASH": hash_password("correct horse")})
    server = make_server("127.0.0.1", 0, application, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    dest, secret = tmp_path / "out", tmp_path / "pw"

    def run(password="correct horse"):
        secret.write_text(password + "\n")
        return subprocess.run(
            ["bash", os.path.join(os.path.dirname(__file__), "..", "scripts", "backup.sh")],
            env={"PATH": os.environ["PATH"], "VIGIL_URL": f"http://127.0.0.1:{server.server_port}",
                 "VIGIL_PASSWORD_FILE": str(secret), "VIGIL_BACKUP_DIR": str(dest)},
            capture_output=True, text=True, timeout=60)

    def kept():
        return sorted(p.name for p in dest.iterdir())
    try:
        with application.app_context():
            hid = repo.create_holding(ticker="AAA")
        assert run("wrong").returncode != 0 and kept() == []
        first = run()
        assert first.returncode == 0, first.stderr
        assert len(kept()) == 2 and (dest / "latest.json").exists()
        assert (dest / kept()[1]).stat().st_mode & 0o077 == 0
        with application.app_context():
            repo.delete_holding(hid)
        files, empty = kept(), run()
        assert empty.returncode != 0 and "no holdings" in empty.stderr and kept() == files
    finally:
        server.shutdown()


assert t212  # the fixtures patch it
