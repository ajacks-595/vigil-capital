"""US dividend tax, several accounts, cash and interest, and a Trading 212 sync that
covers two accounts without counting typed-in trades twice."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app import repository as repo
from app.core.portfolio import looks_before_tax, withholding_pct
from app.services import t212
from tests.test_review_2026_12 import (
    OLD_SCHEMA,
    add,
    calendar,
    ok,
    portfolio,
    sell,
    unconfirmed,
)
from tests.test_t212_review import Broker, _app, order, sync

TODAY = datetime.now(timezone.utc).date()


def D(days):
    return (TODAY + timedelta(days=days)).isoformat()


# --------------------------------------------------------------------------- #
# How much tax is taken
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("holding, market, expected", [
    # The US taxes an ISA just the same; only a pension is exempt.
    ({"ticker": "ARCC", "currency": "USD", "account_type": "ISA"}, {}, 15),
    ({"ticker": "ARCC", "currency": "USD", "account_type": "GIA"}, {}, 15),
    ({"ticker": "ARCC", "currency": "USD", "account_type": "SIPP"}, {}, 0),
    # UK companies withhold nothing, in pence or in pounds.
    ({"ticker": "UKW.L", "currency": "GBp", "account_type": "GIA"}, {}, 0),
    # The company's country beats where its shares are listed.
    ({"ticker": "TSM", "currency": "USD"}, {"country": "Taiwan"}, 0),
    ({"ticker": "DEC.L", "currency": "GBp"}, {"country": "United States"}, 15),
    ({"ticker": "TSM", "currency": "USD", "country": "Taiwan"}, {}, 0),
    # A dollar-denominated fund listed in London isn't American.
    ({"ticker": "VUSD.L", "currency": "USD"}, {}, 0),
    # The holding's own setting wins over everything, zero included.
    ({"ticker": "TSM", "currency": "USD", "withholding_pct": 21}, {"country": "Taiwan"}, 21),
    ({"ticker": "ARCC", "currency": "USD", "withholding_pct": 0}, {}, 0),
    ({"ticker": "O", "currency": "USD", "account_type": "SIPP", "withholding_pct": 30}, {}, 30),
])
def test_tax_taken_from_dividends(holding, market, expected):
    assert withholding_pct(holding, market) == expected


def test_without_a_w8ben_the_rate_is_a_setting(live):
    hid = add(live)
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "amount_per_share": 1.0, "currency": "USD", "pay_date": D(-10)}), 201)
    assert portfolio(live)["holdings"][0]["dividends_received_gbp"] == 68.0
    ok(live.put("/api/settings", json={"us_withholding_pct": "30"}))
    h = portfolio(live)["holdings"][0]
    assert h["dividends_received_gbp"] == 56.0 and h["withholding_pct"] == 30
    assert live.put("/api/settings", json={"us_withholding_pct": "130"}).status_code == 400


def test_an_amount_you_typed_is_never_taxed_again(live):
    hid = add(live)
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "amount_received_gbp": 68, "pay_date": D(-10)}), 201)
    assert portfolio(live)["summary"]["income_all_time_gbp"] == 68.0
    money = ok(live.get("/api/realised"))
    assert money["summary"]["realised_dividends_gbp"] == 68.0
    assert money["summary"]["tax_withheld_gbp"] == 12.0  # 15% of the £80 before tax


def test_expected_dividends_are_what_should_arrive(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-60), "amount_per_share": 1.0}]
    add(live)
    row = unconfirmed(live)[0]
    assert (row["projected_gross_gbp"], row["projected_amount_gbp"], row["withholding_pct"]) == (80, 68, 15)


def test_uk_tax_year_counts_the_dividend_before_us_tax(live):
    """HMRC taxes the amount before foreign tax, with that tax as a credit."""
    hid = add(live)
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "amount_received_gbp": 850, "pay_date": D(0)}), 201)
    row = portfolio(live)["tax_years"][0]
    assert (row["dividend_income_gbp"], row["foreign_tax_gbp"]) == (1000.0, 150.0)
    ok(live.put(f"/api/holdings/{hid}", json={"account_type": "SIPP"}))
    assert portfolio(live)["tax_years"] == []  # pensions, like ISAs, aren't taxed


# --------------------------------------------------------------------------- #
# Payments recorded before Vigil knew about the tax
# --------------------------------------------------------------------------- #

def test_looks_before_tax_allows_for_exchange_rates():
    assert looks_before_tax(80, 80, 15) and looks_before_tax(77, 80, 15)
    assert not looks_before_tax(68, 80, 15) and not looks_before_tax(71, 80, 15)
    assert not looks_before_tax(80, 80, 0) and not looks_before_tax(80, 0, 15)


def _before_tax(c):
    return ok(c.get("/api/dividends/before-tax"))


def _recorded(c, hid, amount, **extra):
    return ok(c.post(f"/api/holdings/{hid}/dividends", json={
        "amount_received_gbp": amount, "amount_per_share": 1.0, "currency": "USD",
        "shares_at_record": 100, "pay_date": D(-20), **extra}), 201)["id"]


def test_a_payment_recorded_before_tax_is_offered_and_corrected_once(live, yahoo):
    yahoo.fx_on_date = {D(-20): 0.8, D(-110): 0.8}
    us, uk = add(live), add(live, "BBB.L")
    gross = _recorded(live, us, 80)
    _recorded(live, us, 68, pay_date=D(-110))  # already right
    ok(live.post(f"/api/holdings/{uk}/dividends", json={
        "amount_received_gbp": 80, "amount_per_share": 80, "currency": "GBp",
        "shares_at_record": 100, "pay_date": D(-20)}), 201)
    assert [(r["id"], r["amount_gbp"], r["after_tax_gbp"]) for r in _before_tax(live)] == [(gross, 80, 68)]
    # Nothing changes until asked.
    assert portfolio(live)["summary"]["income_all_time_gbp"] == 80 + 68 + 80
    row = ok(live.put(f"/api/dividends/{gross}/tax", json={"deduct": True}))
    assert row["amount_received_gbp"] == 68 and row["tax_withheld_gbp"] == 12
    assert "was £80.00 before 15% tax" in row["note"]
    assert _before_tax(live) == []
    assert live.put(f"/api/dividends/{gross}/tax", json={"deduct": True}).status_code == 404
    assert portfolio(live)["summary"]["income_all_time_gbp"] == 68 + 68 + 80


def test_saying_the_amount_is_right_is_remembered(live, yahoo):
    yahoo.fx_on_date = {D(-20): 0.8}
    hid = add(live)
    did = _recorded(live, hid, 80)
    assert ok(live.put(f"/api/dividends/{did}/tax", json={"deduct": False}))["amount_received_gbp"] == 80
    assert _before_tax(live) == []
    assert live.put(f"/api/dividends/{did}/tax", json={"deduct": "yes"}).status_code == 400


# --------------------------------------------------------------------------- #
# One share, several accounts
# --------------------------------------------------------------------------- #

def test_the_same_share_in_an_isa_and_outside_it(live, yahoo):
    yahoo.history["AAA"] = [{"ex_date": D(-3), "amount_per_share": 1.0}]
    add(live, account_type="ISA", shares=100, price=20)
    add(live, account_type="GIA", shares=50, price=30)
    assert live.post("/api/holdings", json={"ticker": "AAA", "account_type": "ISA"}).status_code == 409
    rows = {h["account_type"]: h for h in portfolio(live)["holdings"]}
    assert {k: (h["shares"], h["cost_gbp"]) for k, h in rows.items()} == {
        "ISA": (100, 2000), "GIA": (50, 1500)}
    # Each gets its own dividends, for its own shares.
    assert sorted((r["account_type"], r["shares"]) for r in calendar(live)) == [("GIA", 50), ("ISA", 100)]
    # Moving one onto the other is refused.
    r = live.put(f"/api/holdings/{rows['GIA']['id']}", json={"account_type": "ISA"})
    assert r.status_code == 409 and "Stocks ISA" in r.get_json()["error"]


def test_share_matching_never_crosses_accounts(live):
    """An ISA purchase must not change the taxable gain on shares outside it."""
    gia = add(live, account_type="GIA", price=10)
    sell(live, gia, shares=50)
    alone = portfolio(live)["tax_years"][0]["realised_gain_gbp"]
    add(live, account_type="ISA", price=24, bought=-1)  # within 30 days of the sale
    assert portfolio(live)["tax_years"][0]["realised_gain_gbp"] == alone == 750


def test_upgrade_keeps_everything_and_allows_a_second_account(tmp_path):
    from app.db import init_db
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO holdings(id, ticker, created_at, updated_at) VALUES (7, 'AAA', 'x', 'x')")
    db.commit()
    db.close()
    init_db(path)
    init_db(path)
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys = ON")
    assert db.execute("SELECT id, ticker, account_type FROM holdings").fetchall() == [(7, "AAA", "GIA")]
    db.execute("INSERT INTO purchases(holding_id, shares, price_per_share, created_at) VALUES (7, 1, 1, 'x')")
    db.execute("INSERT INTO holdings(ticker, account_type, created_at, updated_at) VALUES ('AAA', 'SIPP', 'x', 'x')")
    assert db.execute("SELECT MAX(id) FROM holdings").fetchone()[0] == 8
    db.execute("DELETE FROM holdings WHERE id = 7")
    assert db.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 0  # still cascades


# --------------------------------------------------------------------------- #
# Cash and interest
# --------------------------------------------------------------------------- #

def _accounts(c):
    return {a["account_type"]: a for a in ok(c.get("/api/accounts"))}


def test_cash_and_interest_by_hand(live):
    add(live, account_type="ISA")
    ok(live.put("/api/accounts/cash_isa", json={"cash_gbp": 10000, "interest_rate_pct": 4.5}))
    ok(live.put("/api/accounts/GIA", json={"cash_gbp": 100}))
    for kind, amount, when in (("CASH_ISA", 37.5, -5), ("CASH_ISA", 30, -400), ("GIA", 2.5, -5)):
        ok(live.post(f"/api/accounts/{kind}/interest",
                     json={"amount_gbp": amount, "paid_date": D(when)}), 201)
    a = _accounts(live)
    assert list(a) == ["GIA", "ISA", "CASH_ISA"]
    assert (a["ISA"]["shares_gbp"], a["ISA"]["cash_gbp"], a["ISA"]["total_gbp"]) == (4000, None, 4000)
    assert (a["CASH_ISA"]["projected_interest_gbp"], a["CASH_ISA"]["interest_12m_gbp"],
            a["CASH_ISA"]["interest_all_gbp"], a["CASH_ISA"]["total_gbp"]) == (450, 37.5, 67.5, 10000)
    money = ok(live.get("/api/realised"))
    assert money["summary"]["interest_gbp"] == money["summary"]["total_realised_gbp"] == 70
    assert money["series"][-1]["cumulative_interest_gbp"] == 70
    # Interest belongs to an account, not to a book.
    assert ok(live.get("/api/realised?book=dividend"))["summary"]["interest_gbp"] == 0
    # Only interest outside an ISA is taxable.
    assert sum(t["interest_gbp"] for t in portfolio(live)["tax_years"]) == 2.5
    # Cash is not a holding: it doesn't change the portfolio's value.
    assert portfolio(live)["summary"]["total_value_gbp"] == 4000


@pytest.mark.parametrize("method, url, body", [
    ("put", "/api/accounts/LISA", {"cash_gbp": 1}),
    ("put", "/api/accounts/ISA", {"cash_gbp": -1}),
    ("put", "/api/accounts/ISA", {}),
    ("put", "/api/accounts/ISA", {"interest_rate_pct": "1e999"}),
    ("post", "/api/accounts/ISA/interest", {"amount_gbp": 5}),
    ("post", "/api/accounts/ISA/interest", {"amount_gbp": 0, "paid_date": "2026-01-01"}),
    ("post", "/api/accounts/ISA/interest", {"amount_gbp": 5, "paid_date": "2199-01-01"}),
])
def test_bad_cash_and_interest_are_refused(live, method, url, body):
    assert getattr(live, method)(url, json=body).status_code == 400
    assert _accounts(live) == {}


def test_backup_carries_accounts_and_older_backups_restore(live):
    add(live, account_type="SIPP", withholding_pct=30)
    ok(live.put("/api/accounts/CASH_ISA", json={"cash_gbp": 500}))
    ok(live.post("/api/accounts/CASH_ISA/interest", json={"amount_gbp": 5, "paid_date": D(-1)}), 201)
    before, backup = _accounts(live), live.get("/api/backup").get_json()
    ok(live.put("/api/accounts/CASH_ISA", json={"cash_gbp": 1}))
    ok(live.post("/api/restore", json=backup))
    assert _accounts(live) == before
    assert portfolio(live)["holdings"][0]["withholding_pct"] == 30
    for table in ("cash_accounts", "cash_interest"):
        del backup["tables"][table]
    ok(live.post("/api/restore", json=backup))
    assert list(_accounts(live)) == ["SIPP"]


# --------------------------------------------------------------------------- #
# Trading 212: two accounts, interest, and trades typed in by hand
# --------------------------------------------------------------------------- #

@pytest.fixture
def brokers(monkeypatch):
    """Two accounts behind one API, told apart by the key."""
    both = {"GIA": Broker(), "ISA": Broker()}

    def get(url, params=None, headers=None, **kw):
        import base64
        key = base64.b64decode(headers["Authorization"].split()[1]).decode().split(":")[0]
        return both["ISA" if key == "isa-key" else "GIA"].get(url, params=params, **kw)
    monkeypatch.setattr(t212.requests, "get", get)
    monkeypatch.setattr(t212, "_now", lambda: both["GIA"].now)
    monkeypatch.setattr(t212, "_sleep", lambda s: None)
    return both


@pytest.fixture
def two(tmp_path, yahoo, brokers):
    return _app(tmp_path, T212_ISA_API_KEY="isa-key", T212_ISA_API_SECRET="s").test_client()


def interest(ref, amount, days=-1, kind="INTEREST_ON_FREE_CASH", currency="GBP"):
    return {"type": kind, "amount": amount, "currency": currency, "reference": ref,
            "dateTime": D(days) + "T03:00:00Z"}


def typed(c, account_type="ISA", trades=((100, -200),), ticker="NVDA"):
    hid = ok(c.post("/api/holdings", json={"ticker": ticker, "account_type": account_type}), 201)["id"]
    for shares, when in trades:
        ok(c.post(f"/api/holdings/{hid}/purchases", json={
            "shares": shares, "price_per_share": 9.9, "purchase_date": D(when)}), 201)
    return hid


def held(c):
    return {(h["ticker"], h["account_type"]): h["shares"] for h in portfolio(c)["holdings"]}


def test_two_accounts_sync_separately(two, brokers):
    brokers["GIA"].orders = [order(1, qty=5)]
    brokers["ISA"].orders = [order(2, qty=7)]
    brokers["GIA"].cash = {"availableToTrade": 100.5, "reservedForOrders": 20, "inPies": 4.5}
    brokers["ISA"].cash = {"availableToTrade": 9}
    r = sync(two)
    assert r["errors"] == [] and [a["account_type"] for a in r["accounts"]] == ["GIA", "ISA"]
    assert held(two) == {("NVDA", "GIA"): 5, ("NVDA", "ISA"): 7}
    a = _accounts(two)
    assert (a["GIA"]["cash_gbp"], a["ISA"]["cash_gbp"], a["GIA"]["cash_source"]) == (125, 9, "t212")
    assert sync(two)["purchases_added"] == 0


def test_one_account_failing_does_not_stop_the_other(two, brokers):
    brokers["GIA"].currency = "EUR"
    brokers["ISA"].orders = [order(2, qty=7)]
    r = sync(two)
    assert held(two) == {("NVDA", "ISA"): 7}
    assert r["errors"][0]["account_type"] == "GIA" and "EUR" in r["errors"][0]["error"]
    brokers["ISA"].currency = "EUR"
    assert "EUR" in sync(two, 400)


def test_two_keys_for_the_same_account_are_refused(tmp_path, yahoo, brokers):
    c = _app(tmp_path, T212_ACCOUNT_TYPE="ISA", T212_ISA_API_KEY="isa-key",
             T212_ISA_API_SECRET="s").test_client()
    assert "both" in sync(c, 400)


def test_interest_is_recorded_once_and_money_moving_is_not_income(two, brokers):
    brokers["ISA"].transactions = [
        interest("a", 1.25), interest("b", 0.4, kind="LENDING_INTEREST"),
        interest("c", 5000, kind="DEPOSIT"), interest("d", -200, kind="WITHDRAW"),
        interest("e", 3, kind="SOMETHING_NEW"), interest("f", 2, currency="USD")]
    r = sync(two)
    assert r["interest_added"] == 2 and "USD" in r["needs_review"][0]
    assert _accounts(two)["ISA"]["interest_all_gbp"] == 1.65
    brokers["ISA"].transactions.insert(0, interest("g", 1))
    assert sync(two)["interest_added"] == 1
    # The broker keeps these: no typing over them.
    assert two.put("/api/accounts/ISA", json={"cash_gbp": 5}).status_code == 400
    assert two.post("/api/accounts/ISA/interest", json={"amount_gbp": 5, "paid_date": D(-1)}).status_code == 400
    ok(two.put("/api/accounts/ISA", json={"interest_rate_pct": 3.8}))


def test_a_key_without_the_new_permission_still_syncs_the_rest(two, brokers):
    brokers["ISA"].forbidden = {"transactions"}
    brokers["ISA"].orders = [order(2, qty=7)]
    r = sync(two)
    assert held(two) == {("NVDA", "ISA"): 7}
    assert any("permission" in m for m in r["needs_review"])
    brokers["ISA"].forbidden = set()
    brokers["ISA"].transactions = [interest("a", 1.25)]
    assert sync(two)["interest_added"] == 1  # caught up once allowed


def test_interest_typed_before_the_sync_is_not_counted_twice(two, brokers):
    with two.application.app_context():
        repo.add_interest(account_type="ISA", paid_date=D(-10), amount_gbp=40, note="November")
        repo.commit()
    brokers["ISA"].transactions = [interest("new", 1, -2), interest("old", 20, -10), interest("older", 20, -30)]
    assert sync(two)["interest_added"] == 1
    assert _accounts(two)["ISA"]["interest_all_gbp"] == 41


def test_typed_trades_that_match_become_the_brokers(two, brokers):
    hid = typed(two, trades=((100, -200), (50.2, -100)))
    brokers["ISA"].orders = [order(3, qty=5, days=-3), order(2, qty=50, net=-600, days=-99),
                             order(1, qty=100, net=-1000, days=-201)]
    r = sync(two)
    assert r["conflicts"] == [] and r["mismatches"] == []
    assert held(two) == {("NVDA", "ISA"): 155}
    rows = ok(two.get(f"/api/holdings/{hid}"))["purchases"]
    assert len(rows) == 3 and all(p["external_id"] for p in rows)
    assert rows[0]["price_per_share"] == 10 and "was 9.9 GBP a share" in rows[0]["note"]


def test_typed_trades_that_do_not_match_are_never_doubled(two, brokers):
    """One typed purchase of 100 against four real ones, which is how most people
    enter a holding. Importing on top would show 200 shares."""
    hid = typed(two)
    brokers["ISA"].orders = [order(i, qty=25, net=-250, days=-10 * i) for i in range(1, 5)]
    r = sync(two)
    assert held(two) == {("NVDA", "ISA"): 100}
    assert r["conflicts"] == [{"kind": "trades", "holding_id": hid, "ticker": "NVDA", "account_type": "ISA",
                               "yours": {"trades": 1, "shares": 100}, "broker": {"trades": 4, "shares": 100}}]
    assert r["mismatches"] == [] and r["purchases_added"] == 0
    assert len(sync(two)["conflicts"]) == 1  # asked again until settled
    ok(two.put(f"/api/holdings/{hid}/trades-source", json={"use": "broker"}))
    assert held(two) == {("NVDA", "ISA"): 100}
    assert len(ok(two.get(f"/api/holdings/{hid}"))["purchases"]) == 4
    assert sync(two)["conflicts"] == []
    with two.application.app_context():  # what was replaced can still be recovered
        assert '"shares": 100' in repo.get_meta(f"replaced_trades:{hid}")


def test_typed_trades_can_be_kept_as_well(two, brokers):
    hid = typed(two)
    brokers["ISA"].orders = [order(1, qty=25)]
    assert len(sync(two)["conflicts"]) == 1
    assert two.put(f"/api/holdings/{hid}/trades-source", json={"use": "mine"}).status_code == 400
    ok(two.put(f"/api/holdings/{hid}/trades-source", json={"use": "both"}))
    assert held(two) == {("NVDA", "ISA"): 125}
    assert sync(two)["conflicts"] == []


def test_a_holding_typed_under_the_wrong_account_is_asked_about(two, brokers):
    typed(two, account_type="GIA")
    brokers["ISA"].orders = [order(1, qty=100, days=-200)]
    ask, = sync(two)["conflicts"]
    assert (ask["kind"], ask["account_type"], ask["broker_account"]) == ("account", "GIA", "ISA")
    assert held(two) == {("NVDA", "GIA"): 100}  # not counted twice meanwhile


def test_a_share_that_is_in_both_accounts_after_all(two, brokers):
    """Typed in under the ISA, which its own sync confirms after the Invest one asked."""
    typed(two)
    for i, kind in enumerate(("GIA", "ISA"), 1):
        brokers[kind].orders = [order(i, qty=100, net=-1000, days=-200)]
        brokers[kind].positions = [{"quantity": 100, "instrument": {"ticker": "NVDA_US_EQ"}}]
    r = sync(two)
    assert r["conflicts"] == [] and "sync once more" in r["needs_review"][0]
    assert sync(two)["needs_review"] == [] and held(two) == {("NVDA", "GIA"): 100, ("NVDA", "ISA"): 100}


def test_a_failed_choice_changes_nothing(two, brokers):
    hid = typed(two)
    brokers["ISA"].orders = [order(1, qty=25)]
    sync(two)
    brokers["ISA"].used = 99  # rate limited
    r = two.put(f"/api/holdings/{hid}/trades-source", json={"use": "broker"})
    assert r.status_code in (200, 429)
    assert held(two) == {("NVDA", "ISA"): 100}
    brokers["ISA"].next_minute()
    sync(two)
    assert held(two) == {("NVDA", "ISA"): 25}


def test_broker_dividend_keeps_the_shares_own_currency(two, brokers):
    brokers["ISA"].dividends = [{"ticker": "NVDA_US_EQ", "reference": "d1", "amount": 68, "quantity": 100,
                                 "grossAmountPerShare": 1.0, "tickerCurrency": "USD", "paidOn": D(-5) + "T10:00:00Z"}]
    sync(two)
    with two.application.app_context():
        d = repo.list_dividends(status="received")[0]
    assert (d["amount_received_gbp"], d["amount_per_share"], d["currency"]) == (68, 1.0, "USD")
    assert _before_tax(two) == []  # the broker's own figure is never questioned
