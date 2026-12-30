"""Share splits: the sums, matching a broker's count, asking about typed holdings."""
from datetime import date

import pytest

from app import repository as repo
from app.core.portfolio import restate_for_splits, section104_pool
from app.services import splits
from tests.test_review_2026_12 import D, TODAY, add, ok, portfolio
from tests.test_t212_review import broker, client, order, payment, sync  # noqa: F401 - fixtures


def split(days, ratio):
    return {"date": D(days), "ratio": ratio}


def held(c, ticker=None):
    rows = [h for h in portfolio(c)["holdings"] if ticker in (None, h["ticker"])]
    return rows[0] if rows else None


def rows(c, hid):
    return ok(c.get(f"/api/holdings/{hid}"))["splits"]


# --------------------------------------------------------------------------- #
# The sums
# --------------------------------------------------------------------------- #

def test_trades_before_a_split_are_restated_and_cost_the_same():
    bought = [{"shares": 10, "price_per_share": 30, "price_currency": "GBP", "purchase_date": d}
              for d in ("2026-01-05", "2026-03-02", None)]
    three = [{"split_date": "2026-03-02", "new_shares": 3, "old_shares": 1}]
    got = restate_for_splits(bought, three, "purchase_date", date(2026, 6, 1))
    # On the day itself the shares are already new ones; undated counts as the earliest.
    assert [(p["shares"], p["price_per_share"]) for p in got] == [(30, 10), (10, 30), (30, 10)]
    assert restate_for_splits(bought, three, "purchase_date", date(2026, 3, 1)) == bought  # not yet
    assert bought[0]["shares"] == 10  # the records themselves are untouched
    sold = [{"shares": 5, "price_per_share": 40, "sale_date": None}]
    assert restate_for_splits(sold, three, "sale_date", date(2026, 6, 1)) == sold


def test_a_gain_across_a_split():
    three = [{"split_date": "2026-03-02", "new_shares": 3, "old_shares": 1}]
    today = date(2026, 6, 1)
    pool = section104_pool(
        restate_for_splits([{"shares": 10, "price_per_share": 30, "price_currency": "GBP",
                             "purchase_date": "2026-01-05"}], three, "purchase_date", today),
        restate_for_splits([{"shares": 15, "price_per_share": 12, "price_currency": "GBP",
                             "sale_date": "2026-04-01"}], three, "sale_date", today), 0.8)
    assert (pool["shares"], pool["cost_gbp"], pool["realised_gain_gbp"]) == (15, 150, 30)


@pytest.mark.parametrize("ratio,expected", [
    (3.0, (3, 1)), (0.8888888888888888, (8, 9)), (0.125, (1, 8)), (1.5, (3, 2)), (500.0, (500, 1)),
    (1.324, None), (1.281, None), (1.253, None), (1.0, None)])  # AT&T and GE spin-offs, not splits
def test_only_ratios_a_company_would_choose(ratio, expected):
    assert splits.as_shares(ratio) == expected


# --------------------------------------------------------------------------- #
# Trading 212
# --------------------------------------------------------------------------- #

def position(qty, ticker="NVDA_US_EQ"):
    return {"quantity": qty, "instrument": {"ticker": ticker}}


def test_a_split_the_broker_confirms_is_recorded_once(client, broker, yahoo):  # noqa: F811
    broker.orders, broker.positions = [order(1, qty=2, net=-60, days=-100)], [position(6)]
    yahoo.splits["NVDA"] = [split(-400, 5.0), split(-50, 3.0)]  # the first was before the purchase
    got = sync(client)
    assert got["mismatches"] == [] and [(s["ticker"], s["new_shares"], s["old_shares"]) for s in got["splits"]] == [("NVDA", 3, 1)]
    h = held(client)
    assert (h["shares"], h["cost_gbp"], h["current_value_gbp"]) == (6, 60, 6 * 50 * .8)
    again = sync(client)
    assert again["splits"] == [] and again["mismatches"] == [] and len(rows(client, h["id"])) == 1


@pytest.mark.parametrize("count,published", [
    (2, 1.324),     # AT&T: Yahoo lists a price adjustment, and the count is right as it is
    (2, 3.0),       # the broker hasn't changed the count
    (7, 3.0),       # it has, but not by this
    (2.648, 1.324)])
def test_yahoo_alone_never_changes_a_count(client, broker, yahoo, count, published):  # noqa: F811
    broker.orders, broker.positions = [order(1, qty=2, net=-60, days=-100)], [position(count)]
    yahoo.splits["NVDA"] = [split(-50, published)]
    got = sync(client)
    assert got["splits"] == [] and held(client)["shares"] == 2
    assert [m["broker_shares"] for m in got["mismatches"]] == ([] if count == 2 else [count])


@pytest.mark.parametrize("known", [True, False])
def test_the_brokers_own_split_lines_are_settled_by_the_count(client, broker, yahoo, known):  # noqa: F811
    broker.orders = [order(3, qty=8, net=30, days=-50, kind="STOCK_SPLIT"),
                     order(2, qty=-9, net=30, days=-50, kind="STOCK_SPLIT"),
                     order(1, qty=9, net=-90, days=-100)]
    broker.positions = [position(8)]
    yahoo.splits["NVDA"] = [split(-50, 8 / 9)] if known else []
    got = sync(client)
    assert held(client)["shares"] == (8 if known else 9)
    assert len(got["needs_review"]) == (0 if known else 2) and len(got["mismatches"]) == (0 if known else 1)


def test_a_share_sold_after_its_split(client, broker, yahoo):  # noqa: F811
    broker.orders = [order(2, qty=10, net=150, side="SELL", days=-20), order(1, qty=1, net=-100, days=-100),
                     order(3, qty=1, net=-10, days=-5, ticker="AAA_US_EQ")]
    broker.positions = [position(1, "AAA_US_EQ")]
    yahoo.splits["NVDA"] = [split(-50, 10.0)]
    got = sync(client)
    assert [s["ticker"] for s in got["splits"]] == ["NVDA"]
    trades = ok(client.get("/api/realised"))["closed_trades"]
    assert [(t["shares"], t["cost_gbp"], t["realised_pnl_gbp"]) for t in trades] == [(10, 100, 50)]


def test_a_sync_survives_yahoo_being_away(client, broker, yahoo):  # noqa: F811
    broker.orders, broker.positions = [order(1, qty=2, net=-60, days=-100)], [position(6)]
    yahoo.down = {"*"}
    got = sync(client)
    assert got["purchases_added"] == 1 and got["splits"] == [] and len(got["mismatches"]) == 1


# --------------------------------------------------------------------------- #
# Holdings typed in by hand
# --------------------------------------------------------------------------- #

def suggested(c):
    return ok(c.get("/api/splits/suggested"))


def test_a_typed_holding_is_asked_about_and_can_be_settled(live, yahoo):
    hid = add(live, shares=10, price=30, bought=-100)
    yahoo.splits["AAA"] = [split(-300, 2.0), split(-50, 3.0), split(-40, 1.324)]
    ask, = suggested(live)
    assert (ask["split_date"], ask["new_shares"], ask["old_shares"], ask["shares_now"], ask["shares_then"]) == (
        D(-50), 3, 1, 10, 30)
    assert held(live)["shares"] == 10  # nothing changes until the answer
    made = ok(live.post(f"/api/holdings/{hid}/splits", json={k: ask[k] for k in (
        "split_date", "new_shares", "old_shares")}), 201)
    h = held(live)
    assert (h["shares"], h["cost_gbp"], h["avg_cost_gbp_per_share"]) == (30, 300, 10) and suggested(live) == []
    detail = ok(live.get(f"/api/holdings/{hid}"))
    assert detail["shares_held"] == 30 and detail["purchases"][0]["shares"] == 10  # as it was typed
    backup = live.get("/api/backup").get_json()
    ok(live.post("/api/restore", json=backup))
    assert held(live)["shares"] == 30
    ok(live.delete(f"/api/splits/{made['id']}"))
    assert held(live)["shares"] == 10 and len(suggested(live)) == 1


def test_already_counted_changes_nothing_and_stops_the_question(live, yahoo):
    hid = add(live, shares=30, price=10, bought=-100)
    yahoo.splits["AAA"] = [split(-50, 3.0)]
    ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(-50), "new_shares": 3, "old_shares": 1, "ignore": True}), 201)
    assert suggested(live) == [] and held(live)["shares"] == 30
    assert [s["applied"] for s in rows(live, hid)] == [0]


def test_an_old_backup_without_splits_restores(live):
    add(live)
    backup = live.get("/api/backup").get_json()
    del backup["tables"]["splits"]
    ok(live.post("/api/restore", json=backup))
    assert held(live)["shares"] == 100


def test_sales_after_a_split(live):
    hid = add(live, shares=10, price=30, bought=-100)

    def sell(n, when):
        return live.post(f"/api/holdings/{hid}/sales", json={
            "shares": n, "price_per_share": 12, "sale_date": D(when)})
    assert sell(25, -20).status_code == 400
    made = ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(-50), "new_shares": 3, "old_shares": 1}), 201)
    refused = sell(11, -60)
    assert refused.status_code == 400 and "only 10 held" in refused.get_json()["error"]  # that day's shares
    ok(sell(25, -20), 201)
    assert held(live)["shares"] == 5
    gone = live.delete(f"/api/splits/{made['id']}")
    assert gone.status_code == 400 and "depend on it" in gone.get_json()["error"]


def test_dividends_use_the_shares_of_their_day(live, yahoo):
    """Yahoo restates past amounts per share after a split, and the shares follow."""
    hid = add(live, shares=10, price=30, bought=-100, account_type="ISA")
    ok(live.post(f"/api/holdings/{hid}/dividends", json={
        "pay_date": D(-70), "amount_per_share": 3, "currency": "GBP"}), 201)  # 10 x £3
    yahoo.history["AAA"] = [{"ex_date": D(-10), "amount_per_share": 1.0}]
    ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(-50), "new_shares": 3, "old_shares": 1}), 201)
    ok(live.post("/api/refresh", json={}))
    assert held(live)["dividends_received_gbp"] == 25.5  # after 15% US tax
    assert [r["shares"] for r in ok(live.get("/api/dividends/calendar?days=150"))] == [30]


def test_the_target_and_stop_can_move_with_it(live):
    hid = add(live, shares=10, price=30, bought=-100, target_price=90, stop_loss=60)
    ok(live.post(f"/api/holdings/{hid}/splits", json={
        "split_date": D(-50), "new_shares": 3, "old_shares": 1, "adjust_levels": True}), 201)
    h = held(live)
    assert (h["target_price"], h["stop_loss"]) == (30, 20)


@pytest.mark.parametrize("body", [
    {"new_shares": 3}, {"new_shares": 3, "old_shares": 0}, {"new_shares": 2, "old_shares": 2},
    {"new_shares": 5000, "old_shares": 1}, {"split_date": "2199-01-01"}, {"split_date": ""},
    {"split_date": D(-200)}, {"ignore": "yes"}, {"new_shares": "1e999"}])
def test_a_split_that_makes_no_sense_is_refused(live, body):
    hid = add(live, shares=10, bought=-100)
    good = {"split_date": D(-50), "new_shares": 3, "old_shares": 1}
    if body == {"new_shares": 3}:
        good.pop("old_shares")
    assert live.post(f"/api/holdings/{hid}/splits", json={**good, **body}).status_code == 400
    assert rows(live, hid) == [] and held(live)["shares"] == 10


def test_the_same_split_twice_is_refused(live):
    hid = add(live, shares=10, bought=-100)
    body = {"split_date": TODAY.isoformat(), "new_shares": 3, "old_shares": 1}
    ok(live.post(f"/api/holdings/{hid}/splits", json=body), 201)
    assert live.post(f"/api/holdings/{hid}/splits", json=body).status_code == 400
    assert live.post("/api/holdings/999/splits", json=body).status_code == 404
    assert live.delete("/api/splits/999").status_code == 404
    with live.application.app_context():
        repo.delete_holding(hid)
        assert repo.list_splits() == []
