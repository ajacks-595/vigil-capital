"""Trading 212 sync regressions from the 2026-12-29 review: no doubled dividends,
long histories, account type and currency, partial fills, corporate actions, and
reconciliation with the broker's own share counts."""
from datetime import datetime, timedelta, timezone

import pytest

from app import repository as repo
from app.services import t212

TODAY = datetime.now(timezone.utc).date()


def D(days):
    return (TODAY + timedelta(days=days)).isoformat()


class Broker:
    """The API at HTTP level: newest-first pages of 50 and a per-minute limit."""

    def __init__(self):
        self.currency, self.positions, self.orders, self.dividends = "GBP", [], [], []
        self.transactions, self.cash, self.forbidden = [], None, set()
        self.totals = {}  # totalValue and investments, when a test needs them
        self.per_minute, self.used, self.now, self.pages = 20, 0, 1_700_000_000.0, 0

    def next_minute(self):
        self.now += 60
        self.used = 0

    def get(self, url, params=None, **_kw):
        if "/history/" not in url:
            body = ({"currency": self.currency, "cash": self.cash, **self.totals}
                    if "summary" in url else self.positions)
            return Reply(200, body)
        reset = {"x-ratelimit-reset": str(self.now + 45)}
        if self.used >= self.per_minute:
            return Reply(429, {}, reset)
        self.used += 1
        self.pages += 1
        kind = url.split("/history/")[1].split("?")[0]
        if kind in self.forbidden:
            return Reply(403, {})
        items = getattr(self, kind)
        start = int(url.split("cursor=")[1]) if "cursor=" in url else 0
        more = start + 50 < len(items)
        return Reply(200, {
            "items": items[start:start + 50],
            "nextPagePath": f"{url.split('.com')[1].split('?')[0]}?cursor={start + 50}"
                            if more else None,
        }, {"x-ratelimit-remaining": str(self.per_minute - self.used), **reset})


class Reply:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        return self._body


@pytest.fixture
def broker(monkeypatch):
    b = Broker()
    monkeypatch.setattr(t212.requests, "get", b.get)
    monkeypatch.setattr(t212, "_now", lambda: b.now)
    monkeypatch.setattr(t212, "_sleep", lambda s: None)
    return b


@pytest.fixture
def client(tmp_path, yahoo):
    return _app(tmp_path).test_client()


def _app(tmp_path, **config):
    from app import create_app
    from tests.conftest import PROXY_LOGIN, signed_in
    return signed_in(create_app({"DB_PATH": str(tmp_path / "t212.db"), "T212_API_KEY": "k",
                                 "T212_API_SECRET": "s", **PROXY_LOGIN, **config}))


def order(i, qty=1.0, net=-10.0, days=-10, side="BUY", status="FILLED", kind="TRADE",
          ticker="NVDA_US_EQ", **fill):
    return {"order": {"id": i, "side": side, "status": status, "currency": "USD",
                      "instrument": {"ticker": ticker, "currency": "USD"}},
            "fill": {"id": i, "type": kind, "quantity": qty, "filledAt": D(days) + "T10:00:00Z",
                     "walletImpact": {"currency": "GBP", "netValue": net}, **fill}}


def sync(c, status=200):
    r = c.post("/api/sync/t212", json={})
    assert r.status_code == status, r.get_json()
    return r.get_json()["data"] if status == 200 else r.get_json()["error"]


def ledger(c):
    with c.application.app_context():
        return repo.list_purchases(), repo.list_sales()


# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("mine,theirs,rows,note", [
    # Confirmed at the projected amount; the broker paid it after tax, a day later.
    ({"pay_date": D(-5), "amount_received_gbp": 80}, (D(-4), 68.0), 1, "was £80.00"),
    ({"pay_date": D(-5), "amount_received_gbp": 68}, (D(-5), 68.0), 1, None),
    # A different payment: too far apart, or nothing like the same amount.
    ({"pay_date": D(-40), "amount_received_gbp": 68}, (D(-5), 68.0), 2, None),
    ({"pay_date": D(-5), "amount_received_gbp": 5}, (D(-5), 68.0), 2, None),
])
def test_a_dividend_already_confirmed_is_not_added_again(client, broker, mine, theirs, rows, note):
    hid = client.post("/api/holdings", json={"ticker": "NVDA"}).get_json()["data"]["id"]
    client.post(f"/api/holdings/{hid}/dividends", json=mine)
    broker.dividends = [{"ticker": "NVDA_US_EQ", "reference": "r1", "amount": theirs[1],
                         "quantity": 100, "paidOn": theirs[0] + "T09:00:00Z"}]
    sync(client)
    sync(client)
    with client.application.app_context():
        got = repo.list_dividends(status="received")
    assert len(got) == rows
    adopted = next(d for d in got if d["external_id"])
    assert adopted["amount_received_gbp"] == 68.0  # what was really paid
    assert (note in (adopted["note"] or "")) if note else "was" not in (adopted["note"] or "")


def test_long_history_completes_over_several_syncs(client, broker):
    broker.orders = [order(i, days=-1 - i % 300) for i in range(2300, 0, -1)]  # 46 pages
    for fetched in (1000, 2000):
        message = sync(client, 429)
        assert f"{fetched} records fetched so far" in message
        assert ledger(client)[0] == []  # nothing half-imported
        broker.next_minute()
    assert sync(client)["purchases_added"] == 2300
    # From then on only the newest page is read.
    broker.next_minute()
    broker.pages = 0
    broker.orders.insert(0, order(9999, days=-1))
    assert sync(client)["purchases_added"] == 1
    assert broker.pages == 4  # new page, one known page, dividends, interest


def test_incremental_sync_reads_past_a_page_of_new_orders(client, broker):
    broker.orders = [order(i) for i in range(120, 0, -1)]
    sync(client)
    broker.orders = [order(i) for i in range(300, 120, -1)] + broker.orders
    assert sync(client)["purchases_added"] == 180


def test_restore_makes_the_next_sync_read_everything(client, broker):
    broker.orders = [order(i) for i in range(120, 0, -1)]
    sync(client)
    backup = client.get("/api/backup").get_json()
    backup["tables"]["purchases"] = [
        p for p in backup["tables"]["purchases"] if not p["external_id"].startswith("t212:order:5:")]
    assert client.post("/api/restore", json=backup).status_code == 200
    assert sync(client)["purchases_added"] == 1


def test_failed_sync_leaves_nothing_behind(client, broker, monkeypatch):
    broker.positions = [{"quantity": 1, "instrument": {"ticker": "NVDA_US_EQ"}}]
    broker.orders = [order(1), order(2)]
    monkeypatch.setattr(repo, "merge_doubled_dividends", lambda *a: 1 / 0)
    assert client.post("/api/sync/t212", json={}).status_code == 502
    assert client.get("/api/holdings").get_json()["data"] == [] and ledger(client) == ([], [])


@pytest.mark.parametrize("kind", ["GIA", "ISA"])
def test_new_holdings_get_the_account_type(tmp_path, yahoo, broker, kind):
    c = _app(tmp_path, T212_ACCOUNT_TYPE=kind).test_client()
    broker.orders = [order(1)]
    sync(c)
    assert c.get("/api/holdings").get_json()["data"][0]["account_type"] == kind


def test_unknown_account_type_is_refused(tmp_path, yahoo, broker):
    assert "T212_ACCOUNT_TYPE" in sync(_app(tmp_path, T212_ACCOUNT_TYPE="SIPP").test_client(), 400)


def test_non_sterling_account_is_refused(client, broker):
    broker.currency, broker.orders = "EUR", [order(1)]
    assert "EUR" in sync(client, 400)
    assert ledger(client) == ([], [])


def test_part_filled_order_keeps_its_filled_shares(client, broker):
    broker.orders = [order(1, qty=4, net=-400, status="CANCELLED"),
                     {"order": {"id": 2, "side": "BUY", "status": "CANCELLED",
                                "ticker": "NVDA_US_EQ", "quantity": 9}}]  # never filled
    assert sync(client)["purchases_added"] == 1
    assert [p["shares"] for p in ledger(client)[0]] == [4]


@pytest.mark.parametrize("kind", ["STOCK_SPLIT", "SPIN_OFF", "SCRIP_STOCK_DIVIDENDS"])
def test_corporate_actions_are_reported_not_traded(client, broker, kind):
    broker.orders = [order(2, qty=-9, net=0, side="", kind=kind, days=-2),
                     order(1, qty=10, net=-800)]
    broker.positions = [{"quantity": 1, "instrument": {"ticker": "NVDA_US_EQ"}}]
    got = sync(client)
    assert ledger(client)[1] == []  # no sale for nothing
    assert len(got["needs_review"]) == 1 and "NVDA: 9 shares" in got["needs_review"][0]
    assert got["mismatches"] == [{"ticker": "NVDA", "vigil_shares": 10.0, "broker_shares": 1.0}]


def test_matching_share_counts_report_nothing(client, broker):
    broker.orders = [order(2, qty=4, net=500, side="SELL", days=-2), order(1, qty=10, net=-800)]
    broker.positions = [{"quantity": 6, "instrument": {"ticker": "NVDA_US_EQ"}}]
    got = sync(client)
    assert got["mismatches"] == [] and got["needs_review"] == []


def test_dollar_fill_price_is_stored_as_dollars(client, broker, yahoo):
    yahoo.fx_on_date[D(-10)] = 0.75
    broker.orders = [order(1, qty=10, walletImpact=None, price=100.0)]
    sync(client)
    h = client.get("/api/portfolio").get_json()["data"]["holdings"][0]
    assert h["cost_gbp"] == 750.0  # 10 x $100 at that day's rate, not £1,000


def test_other_currencies_are_left_for_the_user(client, broker):
    broker.orders = [order(1, walletImpact={"currency": "EUR", "netValue": -10})]
    got = sync(client)
    assert ledger(client)[0] == [] and "settled in EUR" in got["needs_review"][0]


# --------------------------------------------------------------------------- #
# Found by the first sync with a real account, 2026-12-30
# --------------------------------------------------------------------------- #

def payment(ref, amount, days):
    return {"ticker": "NVDA_US_EQ", "reference": ref, "amount": amount, "quantity": 100,
            "paidOn": D(days) + "T09:00:00Z"}


def received(c, *rows):
    hid = c.post("/api/holdings", json={"ticker": "NVDA"}).get_json()["data"]["id"]
    for r in rows:
        assert c.post(f"/api/holdings/{hid}/dividends", json=r).status_code == 201
    return hid


def income(c):
    with c.application.app_context():
        return [(d["ex_date"], d["pay_date"], d["amount_received_gbp"], bool(d["external_id"]))
                for d in repo.list_dividends(status="received")]


@pytest.mark.parametrize("mine", [
    {"ex_date": D(-45)},                       # "Received" stores no pay date if Yahoo has none
    {"ex_date": D(-45), "pay_date": D(-37)},   # or the user guessed one
])
def test_a_dividend_confirmed_by_its_ex_date_is_not_added_again(client, broker, mine):
    received(client, {**mine, "amount_received_gbp": 40.0})
    broker.dividends = [payment("r1", 40.01, -10)]  # five weeks later, as UK trusts pay
    sync(client)
    sync(client)
    assert income(client) == [(D(-45), D(-10), 40.01, True)]


def test_equal_monthly_payments_pair_up_in_order(client, broker):
    received(client, *({"ex_date": D(d), "amount_received_gbp": 20.0} for d in (-75, -45, -15)))
    broker.dividends = [payment(f"r{d}", 20.0, d) for d in (-1, -31, -61, -91)]  # newest first
    sync(client)
    assert {row[:2] for row in income(client)} == {
        (D(-75), D(-61)), (D(-45), D(-31)), (D(-15), D(-1)), (None, D(-91))}


def test_an_unlike_or_later_payment_is_still_added(client, broker):
    received(client, {"ex_date": D(-45), "amount_received_gbp": 40.0},
             {"ex_date": D(-5), "amount_received_gbp": 7.0})
    broker.dividends = [payment("before", 7.0, -8), payment("bigger", 90.0, -30)]
    sync(client)
    assert len(client.get("/api/dividends/history").get_json()["data"]) == 4


def test_dividends_an_earlier_sync_doubled_are_joined(client, broker):
    received(client, {"ex_date": D(-45), "amount_received_gbp": 40.0, "note": "mine"})
    broker.dividends = [payment("r1", 38.0, -10)]
    with client.application.app_context():  # as the first version left it
        repo.insert_dividend_if_new(
            holding_id=repo.list_holdings()[0]["id"], pay_date=D(-10), shares_at_record=100,
            amount_received_gbp=1.0, external_id="t212:div:r1", note="Trading 212")
        repo.get_db().execute("UPDATE dividends SET amount_received_gbp = 38 WHERE amount_received_gbp = 1")
        repo.commit()
    assert len(income(client)) == 2
    sync(client)
    assert income(client) == [(D(-45), D(-10), 38.0, True)]
    with client.application.app_context():
        note = repo.list_dividends(status="received")[0]["note"]
    assert note == "mine; was £40.00 before the Trading 212 sync"
    assert client.get("/api/portfolio").get_json()["data"]["summary"]["income_all_time_gbp"] == 38.0


def test_a_trade_paid_from_a_dollar_balance_is_imported(client, broker, yahoo):
    yahoo.fx_on_date[D(-10)] = yahoo.fx_on_date[D(-3)] = 0.8
    in_dollars = {"currency": "USD", "fxRate": 1, "taxes": []}
    broker.orders = [
        order(2, qty=4, side="SELL", days=-3, walletImpact={**in_dollars, "netValue": 60}),
        order(1, qty=10, walletImpact={**in_dollars, "netValue": -100})]
    broker.positions = [{"quantity": 6, "instrument": {"ticker": "NVDA_US_EQ"}}]
    got = sync(client)
    assert got["needs_review"] == [] and got["mismatches"] == []
    h = client.get("/api/portfolio").get_json()["data"]["holdings"][0]
    assert (h["shares"], h["cost_gbp"], h["realised_gain_gbp"]) == (6, 48.0, 16.0)


@pytest.mark.parametrize("cash,totals,expected", [
    # Card money is in the total only: 1,000 less 700 of shares, not the 25 listed.
    ({"availableToTrade": 20, "inPies": 5}, {"totalValue": 1000, "investments": {"currentValue": 700}}, 300),
    ({"availableToTrade": 300}, {"totalValue": 1000, "investments": {"currentValue": 700}}, 300),
    # The two figures a moment apart, or no total: the listed cash stands.
    ({"availableToTrade": 300}, {"totalValue": 999, "investments": {"currentValue": 700}}, 300),
    ({"availableToTrade": 300}, {"totalValue": 1000}, 300),
])
def test_cash_includes_money_only_in_the_total(client, broker, cash, totals, expected):
    broker.cash, broker.totals = cash, totals
    sync(client)
    account, = client.get("/api/accounts").get_json()["data"]
    assert account["cash_gbp"] == expected
