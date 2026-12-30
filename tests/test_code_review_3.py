"""Regressions from the third outside review of 2026-12-30: the value history and alerts
around a share split, what a restore accepts, a price without a currency, and two small ones."""
import json
import os
import sqlite3

import pytest

from app import cache
from app import repository as repo
from app.services import connections
from tests.test_code_review_2 import held, messages, position, webhook  # noqa: F401 - fixture
from tests.test_review_2026_12 import D, add, ok, portfolio
from tests.test_t212_review import broker, client, order, sync  # noqa: F401 - fixtures


def sql(c, query, *args):
    with c.application.app_context():
        repo.get_db().execute(query, args)
        repo.commit()


def next_price(c, yahoo, ticker, price):
    """The price a while later, with everything else as Vigil had it cached."""
    yahoo.quotes[ticker] = {"price_usd": price}
    with c.application.app_context():
        cache.expire(f"price:{ticker}")


def hour_later(c):
    sql(c, "UPDATE cache SET fetched_at = strftime('%Y-%m-%dT%H:%M:%SZ', fetched_at, '-61 minutes') "
           "WHERE key LIKE 'splits:%' OR key LIKE 'jump:%'")


def history(c, book="all"):
    return [(r["date"], r["total_value_gbp"]) for r in ok(c.get(f"/api/snapshots?days=0&book={book}"))]


# --------------------------------------------------------------------------- #
# R09: the value history on the day of a split
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("levels", [{}, {"stop_loss": 350}])
def test_a_split_leaves_no_crash_in_the_history(live, yahoo, levels):
    yahoo.quotes["AAA"] = {"price_usd": 400.0}
    hid = add(live, shares=10, price=300, **levels)
    for book in ("all", "dividend"):
        portfolio(live, book)
    ok(live.get("/api/splits/suggested"))  # Yahoo's list is cached for a day, still without it
    assert history(live) == [(D(0), 3200)]
    yahoo.splits["AAA"] = [{"date": D(0), "ratio": 10.0}]
    next_price(live, yahoo, "AAA", 41.0)
    for book in ("all", "dividend"):
        assert portfolio(live, book)["holdings"][0]["split_waiting"]["new_shares"] == 10
        assert history(live, book) == [(D(0), 3200)]
    with live.application.app_context():  # the background check, too
        from app.services import dashboard
        assert dashboard.run_checks()["snapshots"] == []
    ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(0), "new_shares": 10, "old_shares": 1}), 201)
    portfolio(live)
    assert history(live) == [(D(0), 3280)]


def test_nor_if_yahoo_lists_it_later_than_the_price(live, yahoo):
    yahoo.quotes["AAA"] = {"price_usd": 400.0}
    add(live, shares=10, price=300)
    portfolio(live)
    next_price(live, yahoo, "AAA", 41.0)
    assert portfolio(live)["holdings"][0]["split_waiting"] is None
    assert history(live) == [(D(0), 3200)]  # a fall like that waits an hour for an explanation
    yahoo.splits["AAA"] = [{"date": D(0), "ratio": 10.0}]
    hour_later(live)
    assert portfolio(live)["holdings"][0]["split_waiting"]["new_shares"] == 10
    assert history(live) == [(D(0), 3200)]


def test_a_real_fall_is_recorded(live, yahoo):
    yahoo.quotes["AAA"] = {"price_usd": 400.0}
    add(live, shares=10, price=300)
    portfolio(live)
    next_price(live, yahoo, "AAA", 385.0)  # an ordinary day, at once
    portfolio(live)
    assert history(live) == [(D(0), 3080)]
    next_price(live, yahoo, "AAA", 300.0)  # a bad one, an hour later
    asked = yahoo.calls["splits"]
    for _ in range(3):
        portfolio(live)
    assert history(live) == [(D(0), 3080)] and yahoo.calls["splits"] <= asked + 1
    hour_later(live)
    for _ in range(3):
        portfolio(live)
    assert history(live) == [(D(0), 2400)] and yahoo.calls["splits"] <= asked + 2


def test_an_old_unanswered_split_doesnt_stop_the_history(live, yahoo):
    yahoo.splits["AAA"] = [{"date": D(-40), "ratio": 10.0}]
    add(live, shares=10)
    portfolio(live)
    assert len(ok(live.get("/api/splits/suggested"))) == 1 and len(history(live)) == 1


def test_sold_shares_and_other_books_dont_hold_it_back(live, yahoo):
    yahoo.splits["SOLD"] = yahoo.splits["SWNG"] = [{"date": D(-1), "ratio": 10.0}]
    add(live, "AAA", shares=10)
    add(live, "SWNG", shares=10, book="swing")
    sold = add(live, "SOLD", shares=10)
    ok(live.post(f"/api/holdings/{sold}/sales", json={"shares": 10, "price_per_share": 9, "sale_date": D(-9)}), 201)
    portfolio(live, "dividend")
    portfolio(live)
    assert len(history(live, "dividend")) == 1 and history(live) == []


def test_yahoos_split_list_comes_with_the_dividends(monkeypatch):
    """One download holds both, so looking at every holding costs nothing more."""
    from types import SimpleNamespace

    from app.services import market
    monkeypatch.setattr(market, "make_ticker", lambda s: SimpleNamespace(
        get_info=lambda: {"currency": "USD"}, dividends={"2026-01-05": 1.0}, splits={"2026-02-02": 4.0}))
    assert market.fetch_dividend_meta("AAA")["splits"] == [{"date": "2026-02-02", "ratio": 4.0}]


def test_and_is_kept_from_there(live, yahoo):
    yahoo.meta["AAA"] = {"splits": [{"date": D(-50), "ratio": 4.0}]}
    add(live, shares=10)
    portfolio(live)
    assert len(ok(live.get("/api/splits/suggested"))) == 1 and not yahoo.calls.get("splits")


# --------------------------------------------------------------------------- #
# R10: any edit after a split counted as setting the target and stop-loss
# --------------------------------------------------------------------------- #

def levels_set(c, hid, days):
    sql(c, "UPDATE holdings SET levels_set_at = ?, updated_at = ? WHERE id = ?",
        *[D(days) + "T09:00:00Z"] * 2, hid)


@pytest.mark.parametrize("edit", [
    {"notes": "only this"}, {"book": "swing"}, {"notes": "all fields", "target_price": "500", "stop_loss": "350"}])
def test_an_edit_that_leaves_the_levels_alone_brings_no_alarm(live, yahoo, messages, edit):  # noqa: F811
    webhook(live)
    yahoo.quotes["AAA"] = {"price_usd": 400.0}
    hid = add(live, shares=10, price=300, target_price=500, stop_loss=350)
    levels_set(live, hid, -30)
    portfolio(live)
    yahoo.splits["AAA"] = [{"date": D(-2), "ratio": 10.0}]
    next_price(live, yahoo, "AAA", 41.0)
    ok(live.put(f"/api/holdings/{hid}", json=edit))
    h = held(live, "AAA")
    assert h["alert_state"] == "none" and h["split_waiting"]
    text, = messages
    assert "10 for 1" in text
    made = ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(-2), "new_shares": 10, "old_shares": 1}), 201)
    assert (made["target_price"], made["stop_loss"], made["levels_kept"]) == (50, 35, False)


def test_a_new_stop_after_the_split_is_a_real_one(live, yahoo, messages):  # noqa: F811
    webhook(live)
    yahoo.quotes["AAA"] = {"price_usd": 400.0}
    hid = add(live, shares=10, price=300, stop_loss=350)
    levels_set(live, hid, -30)
    portfolio(live)
    yahoo.splits["AAA"] = [{"date": D(-2), "ratio": 10.0}]
    next_price(live, yahoo, "AAA", 41.0)
    ok(live.put(f"/api/holdings/{hid}", json={"stop_loss": 45}))
    h = held(live, "AAA")
    assert h["alert_state"] == "stop_breached" and h["split_waiting"]
    text, = messages
    assert "stop-loss breached" in text
    assert ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(-2), "new_shares": 10, "old_shares": 1}), 201)["levels_kept"] is True


def test_when_the_levels_were_set_is_worked_out_for_older_data(tmp_path, live):
    """From 1.0.1, by an upgrade or a restore: the last edit is the best there is."""
    from app.db import init_db
    hid = add(live, shares=10, stop_loss=350)
    add(live, "BBB")
    backup = live.get("/api/backup").get_json()
    for h in backup["tables"]["holdings"]:
        del h["levels_set_at"]
        h["updated_at"] = "2026-11-20T10:00:00Z"
    ok(live.post("/api/restore", json=backup))
    assert [h["levels_set_at"] for h in ok(live.get("/api/holdings"))] == ["2026-11-20T10:00:00Z", None]
    path = str(tmp_path / "live.db")
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE holdings DROP COLUMN levels_set_at")
    db.commit()
    for _ in range(2):
        init_db(path)
    assert db.execute("SELECT levels_set_at FROM holdings ORDER BY ticker").fetchall() == [
        ("2026-11-20T10:00:00Z",), (None,)]
    db.close()
    ok(live.put(f"/api/holdings/{hid}", json={"notes": "x"}))
    assert ok(live.get("/api/holdings"))[0]["levels_set_at"] == "2026-11-20T10:00:00Z"


# --------------------------------------------------------------------------- #
# 23: a restore takes what the forms would take, and everything Vigil itself wrote
# --------------------------------------------------------------------------- #

def spoiled(c, table, row=0, **change):
    backup = c.get("/api/backup").get_json()
    backup["tables"][table][row].update(change)
    return backup


def full(c):
    hid = add(c, shares=10, price=5, target_price=9)
    ok(c.post(f"/api/holdings/{hid}/sales", json={"shares": 4, "price_per_share": 6, "sale_date": D(-20)}), 201)
    ok(c.post(f"/api/holdings/{hid}/dividends", json={"pay_date": D(-30), "amount_received_gbp": 3}), 201)
    ok(c.post(f"/api/holdings/{hid}/splits", json={"split_date": D(-50), "new_shares": 3, "old_shares": 1}), 201)
    ok(c.post("/api/accounts/ISA/interest", json={"amount_gbp": 2, "paid_date": D(-9)}), 201)
    ok(c.put("/api/accounts/ISA", json={"cash_gbp": 50, "interest_rate_pct": 4}))
    portfolio(c)
    return hid


@pytest.mark.parametrize("table,change,says", [
    ("purchases", {"purchase_date": "05/01/2026"}, "05/01/2026"),
    ("purchases", {"purchase_date": "2199-01-01"}, "2199-01-01"),
    ("purchases", {"purchase_date": 20260105}, "purchase_date"),
    ("purchases", {"fees": -5}, "fees"),
    ("purchases", {"fx_rate": 0}, "fx_rate"),
    ("sales", {"sale_date": "2026-13-01"}, "2026-13-01"),
    ("sales", {"shares": 50}, "sold"),
    ("splits", {"new_shares": 1e308, "old_shares": 1e-300}, "split"),
    ("splits", {"split_date": "soon"}, "soon"),
    ("dividends", {"pay_date": "1 May"}, "1 May"),
    ("dividends", {"amount_received_gbp": -3}, "amount_received_gbp"),
    ("dividends", {"currency": "pounds"}, "pounds"),
    ("dividends", {"frequency": "often"}, "often"),
    ("holdings", {"currency": "£"}, "currency"),
    ("holdings", {"stop_loss": -1}, "stop_loss"),
    ("holdings", {"withholding_pct": 150}, "withholding_pct"),
    ("cash_interest", {"paid_date": "yesterday"}, "yesterday"),
    ("cash_accounts", {"interest_rate_pct": 400}, "interest_rate_pct"),
    ("snapshots", {"date": "last week"}, "last week"),
])
def test_a_restore_refuses_what_the_forms_would(live, table, change, says):
    full(live)
    before = live.get("/api/backup").get_json()
    r = live.post("/api/restore", json=spoiled(live, table, **change))
    error = r.get_json()["error"]
    assert r.status_code == 400 and says in error and "nothing was changed" in error
    assert live.get("/api/backup").get_json() == before


def test_vigils_own_backup_always_restores(live):
    full(live)
    backup = live.get("/api/backup").get_json()
    ok(live.post("/api/restore", json=backup))
    assert live.get("/api/backup").get_json()["tables"]["purchases"] == backup["tables"]["purchases"]


def test_even_with_shares_the_broker_never_explained(client, broker):  # noqa: F811
    """Sold shares from a spin-off: the broker lists the sale and not where they came from."""
    broker.orders = [order(1, qty=5, net=20, side="SELL", days=-5)]
    sync(client)
    backup = client.get("/api/backup").get_json()
    assert len(backup["tables"]["sales"]) == 1
    ok(client.post("/api/restore", json=backup))


def test_and_trades_with_no_date(live):
    add(live, shares=10, bought=None)
    backup = live.get("/api/backup").get_json()
    backup["tables"]["sales"] = [{"id": 1, "holding_id": 1, "shares": 4, "price_per_share": 6,
                                  "price_currency": "GBP", "fees": 0, "sale_date": None, "created_at": "x"}]
    ok(live.post("/api/restore", json=backup))
    assert held(live, "AAA")["shares"] == 6


# --------------------------------------------------------------------------- #
# 08: a price that comes without its currency
# --------------------------------------------------------------------------- #

def test_a_price_without_a_currency_keeps_the_stored_one(live, yahoo, monkeypatch):
    from types import SimpleNamespace

    from app.services import market
    yahoo.quotes["VUSD.L"] = {"price_usd": 90.0, "currency": "USD"}
    add(live, "VUSD.L", shares=100, price=70)
    assert held(live, "VUSD.L")["current_value_gbp"] == 7200
    monkeypatch.undo()  # the real fetch_quote, on a Yahoo that knows only the price
    monkeypatch.setattr(market, "make_ticker", lambda s: SimpleNamespace(
        fast_info={"last_price": 90.0}, get_info=lambda: {}, dividends={}, splits={}))
    assert market.fetch_quote("VUSD.L")["currency"] is None
    with live.application.app_context():
        cache.expire("price:VUSD.L")
    h = held(live, "VUSD.L")
    assert (h["current_price_usd"], h["quote_currency"]) == (90, "USD") and h["current_value_gbp"] > 5000
    assert ok(live.get("/api/holdings"))[0]["currency"] == "USD"


def test_a_share_nobody_gives_a_currency_for_gets_its_exchanges(live, yahoo):
    yahoo.quotes["BARC.L"] = {"price_usd": 200.0, "currency": None}
    add(live, "BARC.L", shares=100, price=1)
    assert held(live, "BARC.L")["current_value_gbp"] == 200


# --------------------------------------------------------------------------- #
# Two small ones
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("damage", ['{"lumo": {"key": "kept-key-1234"', "[]", ""])
def test_a_damaged_key_file_is_put_aside_not_overwritten(live, tmp_path, damage, caplog):
    path = tmp_path / connections.FILE
    path.write_text(damage)
    with live.application.app_context():
        assert connections.saved("lumo") == {}
        connections.save("gemini", {"key": "new-key-5678"})
        connections.save("claude", {"key": "newer-key-9012"})
    assert set(json.loads(path.read_text())) == {"gemini", "claude"}
    aside, = [p for p in tmp_path.iterdir() if p.name.startswith(connections.FILE) and p != path]
    assert aside.read_text() == damage and os.stat(aside).st_mode & 0o077 == 0
    assert aside.name in caplog.text and "key-" not in caplog.text


@pytest.mark.parametrize("edited", [False, True])
def test_a_dividend_per_share_typed_after_its_split_uses_that_days_shares(live, edited):
    hid = add(live, shares=10, price=300, account_type="SIPP")
    ok(live.post(f"/api/holdings/{hid}/splits", json={"split_date": D(-50), "new_shares": 10, "old_shares": 1}), 201)
    body = {"pay_date": D(-70), "amount_per_share": 3, "currency": "GBP"}
    if edited:
        did = ok(live.post(f"/api/holdings/{hid}/dividends", json={"pay_date": D(-70), "amount_received_gbp": 1}), 201)["id"]
        ok(live.put(f"/api/dividends/{did}", json={**body, "amount_received_gbp": ""}))
    else:
        ok(live.post(f"/api/holdings/{hid}/dividends", json=body), 201)
    assert held(live, "AAA", "SIPP")["dividends_received_gbp"] == 30  # 10 shares at £3, not 100
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "pay_date": D(-10), "amount_per_share": 0.3, "currency": "GBP"}), 201)
    assert held(live, "AAA", "SIPP")["dividends_received_gbp"] == 60  # after it, 100 at 30p
