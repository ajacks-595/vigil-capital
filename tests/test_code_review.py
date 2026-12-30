"""Regressions from the outside code review of 2026-12-30."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import cache, create_app
from app import repository as repo
from app.core.portfolio import compute_portfolio
from app.services import dashboard, notify, t212
from app.services.ai_providers import http

from tests.test_accounts_and_tax import brokers, two  # noqa: F401 - fixtures
from tests.test_review_2026_12 import D, add, ok, portfolio
from tests.test_t212_review import _app, broker, client, order, payment, sync  # noqa: F401 - fixtures

PASSWORD = "correct horse battery"


# --------------------------------------------------------------------------- #
# Signing in
# --------------------------------------------------------------------------- #

def _with_password(tmp_path, **config):
    app = create_app({"DB_PATH": str(tmp_path / "s.db"), **config})
    made = app.test_client().post("/setup", data={"password": PASSWORD, "repeat": PASSWORD})
    assert made.status_code == 302
    return app


def _guess(app, password="wrong", **kw):
    return app.test_client().post("/login", data={"password": password}, **kw).status_code


def test_guesses_sent_together_are_all_counted(tmp_path):
    app = _with_password(tmp_path)
    with ThreadPoolExecutor(12) as pool:
        got = list(pool.map(lambda _: _guess(app), range(12)))
    assert got.count(401) == 5 and got.count(429) == 7
    assert _guess(app, PASSWORD) == 429


def test_a_right_password_clears_the_count(tmp_path):
    app = _with_password(tmp_path)
    for _ in range(3):
        assert [_guess(app) for _ in range(4)] == [401] * 4
        assert _guess(app, PASSWORD) == 302


def test_a_made_up_client_address_does_not_reset_the_lockout(tmp_path):
    app = _with_password(tmp_path, PROXY_FIX_HOPS=1)
    got = [_guess(app, headers={"X-Forwarded-For": f"203.0.113.{i}"}) for i in range(7)]
    assert got == [401] * 5 + [429] * 2


@pytest.mark.parametrize("clients,status", [([], 400), (["127.0.0.0/8"], 302)])
def test_a_forwarded_host_counts_only_from_the_known_proxy(tmp_path, clients, status):
    app = create_app({"DB_PATH": str(tmp_path / "s.db"), "PROXY_FIX_HOPS": 1,
                      "ALLOWED_CLIENTS": clients, "ALLOWED_HOSTS": ["vigil.example"]})
    r = app.test_client().get("/", headers={"Host": "evil.example", "X-Forwarded-Host": "vigil.example"})
    assert r.status_code == status


def test_behind_a_known_proxy_each_client_is_counted_apart(tmp_path):
    app = _with_password(tmp_path, PROXY_FIX_HOPS=1, ALLOWED_CLIENTS=["127.0.0.0/8"])
    assert [_guess(app, headers={"X-Forwarded-For": "203.0.113.1"}) for _ in range(6)] == [401] * 5 + [429]
    assert _guess(app, headers={"X-Forwarded-For": "203.0.113.2"}) == 401


def test_a_filesystem_without_hard_links_still_works(tmp_path, monkeypatch):
    def refuse(*a, **kw):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "link", refuse)
    app = _with_password(tmp_path)
    assert _guess(app, PASSWORD) == 302
    saved = tmp_path / ".password_hash"
    assert saved.stat().st_mode & 0o777 == 0o600 and app.test_client().get("/setup").status_code == 302


# --------------------------------------------------------------------------- #
# Restoring a backup, and alerts
# --------------------------------------------------------------------------- #

def test_a_restore_checks_settings_as_the_panel_does(live):
    add(live)
    ok(live.put("/api/settings", json={"benchmark_isa": 4.1}))
    backup = live.get("/api/backup").get_json()
    backup["tables"]["settings"] = [{"key": k, "value": v} for k, v in {
        "benchmark_isa": "4.1", "notify_webhook_url": "file:///etc/passwd", "price_cache_minutes": "1e30",
        "ui_theme": "no-such-theme", "something_else": "x", "benchmark_mortgage": ""}.items()]
    done = ok(live.post("/api/restore", json=backup))
    assert sorted(done["settings_reset"]) == ["notify_webhook_url", "price_cache_minutes", "ui_theme"]
    now = ok(live.get("/api/settings"))
    assert (float(now["benchmark_isa"]), now["notify_webhook_url"], now["ui_theme"]) == (4.1, "", "midnight")
    assert float(now["price_cache_minutes"]) == 20 and "something_else" not in now
    assert len(portfolio(live)["holdings"]) == 1


@pytest.mark.parametrize("url,sent", [
    ("http://169.254.169.254/latest", False), ("http://[fe80::1]/x", False),
    ("http://[::ffff:169.254.169.254]/x", False),
    ("http://192.168.1.9:8065/hooks/x", True), ("http://127.0.0.1:8065/hooks/x", True)])
def test_alerts_never_go_to_a_link_local_address(monkeypatch, url, sent):
    posted = []

    class Reply:
        status_code = 200
    monkeypatch.setattr(notify.requests, "post", lambda u, **kw: posted.append(u) or Reply())
    assert notify._post("mattermost", url, "hi")[0] is sent and bool(posted) is sent


def test_notify_resolves_dns_once_and_blocks_link_local_at_connect(monkeypatch):
    import socket as _socket

    lookups = 0

    def fake_getaddrinfo(host, port, *a, **kw):
        nonlocal lookups
        lookups += 1
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(notify.socket, "getaddrinfo", fake_getaddrinfo)
    ok_res, detail = notify._post("mattermost", "http://rebind.example/hook", "hi")
    assert ok_res is False and "not allowed" in detail or "isn't allowed" in detail
    assert lookups == 1


@pytest.mark.parametrize("addr", ["169.254.169.254", "fe80::1", "::ffff:169.254.169.254"])
def test_ai_http_blocks_link_local_and_resolves_once(monkeypatch, addr):
    import socket as _socket

    lookups = 0
    family = _socket.AF_INET6 if ":" in addr else _socket.AF_INET

    def fake_getaddrinfo(host, port, *a, **kw):
        nonlocal lookups
        lookups += 1
        sockaddr = (addr, port, 0, 0) if family == _socket.AF_INET6 else (addr, port)
        return [(family, _socket.SOCK_STREAM, 6, "", sockaddr)]

    monkeypatch.setattr(http.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(http.BlockedAddress):
        http.request_json("GET", "http://ollama.example:11434/api/tags", {})
    assert lookups == 1


def test_alerts_name_the_account_and_the_currency(live, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "_spawn", lambda target, *a: sent.extend(m for _, m in a[2]))
    ok(live.put("/api/settings", json={"notify_webhook_type": "discord",
                                       "notify_webhook_url": "https://hooks.example/x"}))
    both = [{"id": i, "ticker": "CTY.L", "account_type": a, "alert_state": "target_hit",
             "current_price_usd": 512.0, "quote_currency": "GBp", "target_price": 500, "stop_loss": None}
            for i, a in ((1, "GIA"), (2, "ISA"))]
    with live.application.app_context():
        notify.notify_alerts(both)
        notify.notify_alerts(both)  # once each a day
    assert sent == [f"Vigil Capital — CTY.L ({a}): 🎯 target hit · price 512.00p (target 500.00p)"
                    for a in ("GIA", "ISA")]
    assert notify._price(171.5, "USD") == "$171.50" and notify._price(44.1, "EUR") == "44.10 EUR"


# --------------------------------------------------------------------------- #
# Trading 212
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw,expected", [
    ("BT_Al_EQ", "BT-A.L"), ("BT_A_l_EQ", "BT-A.L"), ("BRK_B_US_EQ", "BRK-B"), ("VUSA_l_EQ", "VUSA.L"),
    ("SAPd_EQ", "SAP.DE"), ("ALL_US_EQ", "ALL"), ("l_EQ", "L"), ("AIRp_EQ", "AIR.PA"), ("NOVNs_EQ", "NOVN.SW"),
    ("SPA CE_US_EQ", None)])
def test_share_classes_on_every_exchange(raw, expected):
    assert t212.normalize_t212_ticker(raw) == expected


def test_what_cannot_be_named_is_listed_not_dropped(client, broker):  # noqa: F811
    broker.positions = [{"quantity": 3, "instrument": {"ticker": "ODD ONE_EQ"}}]
    broker.orders = [order(1, ticker="ODD ONE_EQ")]
    broker.dividends = [{**payment("r1", 5, -3), "ticker": "ODD ONE_EQ"}]
    got = sync(client)
    assert len(got["needs_review"]) == 3 and all("ODD ONE_EQ" in x for x in got["needs_review"])


def test_a_finished_history_is_kept_when_a_later_one_is_cut_off(client, broker):  # noqa: F811
    broker.orders = [order(i, days=-1 - i % 300) for i in range(700, 0, -1)]           # 14 pages
    broker.dividends = [payment(f"d{i}", 1.0, -1 - i % 300) for i in range(700)]       # 14 more
    assert "sync again" in sync(client, 429)
    broker.next_minute()
    before = broker.pages
    got = sync(client)
    assert got["purchases_added"] == 700 and got["dividends_added"] == 700
    assert broker.pages - before <= 9  # the 8 dividend pages left, and one of transactions
    with client.application.app_context():
        assert cache.clear_prefix("t212resume:") == 0  # nothing left behind


def test_two_keys_for_one_account_are_caught_at_the_sync(two, brokers):  # noqa: F811
    for b in brokers.values():
        b.totals = {"id": 4242}
        b.orders = [order(1, qty=5)]
    got = sync(two)
    assert [e["account_type"] for e in got["errors"]] == ["ISA"] and "same account" in got["errors"][0]["error"]
    assert [(h["account_type"], h["shares"]) for h in portfolio(two)["holdings"]] == [("GIA", 5)]


def test_a_monthly_payment_is_not_taken_for_an_older_month(client, broker):  # noqa: F811
    hid = ok(client.post("/api/holdings", json={"ticker": "NVDA"}), 201)["id"]
    ok(client.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": D(-50), "amount_received_gbp": 20, "frequency": "monthly"}), 201)
    broker.dividends = [payment("r1", 20, -3)]  # 47 days on: the month after's
    sync(client)
    with client.application.app_context():
        assert len(repo.list_dividends(status="received")) == 2


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #

FX = {"gbp_per_usd": 0.8, "rates": {}, "stale": False}


def _held(*rows):
    holdings = [{"id": i, "ticker": t, "account_type": a, "currency": "GBP"}
                for i, (t, a, _) in enumerate(rows, 1)]
    bought = {i: [{"id": i, "shares": n, "price_per_share": 1, "price_currency": "GBP",
                   "purchase_date": D(-100)}] for i, (_, _, n) in enumerate(rows, 1)}
    market = {t: {"price_usd": 1.0, "currency": "GBP"} for t, _, _ in rows}
    return compute_portfolio(holdings, bought, {}, market, FX, {})


def test_one_company_in_two_accounts_is_one_concentration():
    s = _held(("NVDA", "GIA", 18), ("NVDA", "ISA", 18), ("AAA", "ISA", 20), ("BBB", "ISA", 22),
              ("CCC", "ISA", 22))["summary"]
    assert [(w["label"], w["pct"]) for w in s["concentration_warnings"] if w["type"] == "holding"] == [("NVDA", 36.0)]


def test_a_share_in_two_accounts_is_named_and_asked_for_once(live, yahoo, monkeypatch):
    for account, book in (("GIA", "dividend"), ("ISA", "swing")):
        add(live, account_type=account, book=book)
    assert portfolio(live)["in_two_accounts"] == ["AAA"]
    assert ok(live.get("/api/portfolio?book=swing"))["in_two_accounts"] == ["AAA"]
    assert {r["account_type"] for r in ok(live.get("/api/allocation"))} == {"GIA", "ISA"}
    asked = []
    monkeypatch.setattr(dashboard, "sync_holding", lambda hid, t, **kw: asked.append((threading.get_ident(), hid)) or [])
    with live.application.app_context():
        cache.clear_prefix("divsync:")
        dashboard.ensure_dividends_synced(repo.list_holdings(), *dashboard.load_trades())
    assert len(asked) == 2 and len({thread for thread, _ in asked}) == 1  # one after the other


def test_tax_years_are_the_same_for_every_book(live):
    for i, (account, book) in enumerate((("GIA", "dividend"), ("ISA", "dividend"), ("GIA", "swing"))):
        hid = add(live, ticker=f"AA{i}", account_type=account, book=book)
        ok(live.post(f"/api/holdings/{hid}/dividends", json={"pay_date": D(-3), "amount_received_gbp": 10}), 201)
    years = [ok(live.get(f"/api/portfolio?book={b}"))["tax_years"] for b in ("all", "dividend", "swing")]
    assert years[0] == years[1] == years[2] and years[0][0]["dividend_income_gbp"] >= 20


# --------------------------------------------------------------------------- #
# Editing trades and dividends
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("kind,date_key", [("purchases", "purchase_date"), ("sales", "sale_date")])
def test_editing_a_trade_brings_its_exchange_rate_along(live, yahoo, kind, date_key):
    yahoo.fx_on_date.update({D(-20): 0.75, D(-10): 0.70})
    hid = add(live)
    t = ok(live.post(f"/api/holdings/{hid}/{kind}", json={
        "shares": 5, "price_per_share": 10, "price_currency": "USD", date_key: D(-20)}), 201)
    assert t["fx_rate"] == 0.75

    def edit(**fields):
        return ok(live.put(f"/api/{kind}/{t['id']}", json=fields))["fx_rate"]
    assert edit(**{date_key: D(-10)}) == 0.70
    assert edit(fees=2) == 0.70
    assert edit(**{date_key: D(-20), "fx_rate": 0.81}) == 0.81  # the user's own wins
    assert edit(price_currency="GBP") is None
    assert edit(price_currency="USD") == 0.75


def test_a_received_dividend_cannot_be_edited_to_nothing(live):
    hid = add(live)
    d = ok(live.post(f"/api/holdings/{hid}/dividends", json={"pay_date": D(-3), "amount_received_gbp": 10}), 201)
    assert live.put(f"/api/dividends/{d['id']}", json={"amount_received_gbp": ""}).status_code == 400
    assert ok(live.put(f"/api/dividends/{d['id']}", json={"amount_received_gbp": 12.5}))["amount_received_gbp"] == 12.5


# --------------------------------------------------------------------------- #
# AI answers
# --------------------------------------------------------------------------- #

def test_a_silent_library_still_gives_the_page_something(monkeypatch):
    from contextlib import contextmanager
    monkeypatch.setattr(http, "PING_SECONDS", 0.05)
    closed = threading.Event()

    @contextmanager
    def slow():
        def events():
            yield "a"
            time.sleep(0.3)
            yield "b"
        try:
            yield events()
        finally:
            closed.set()
    got = list(http.with_pings(slow))
    assert got[0] == "a" and got[-1] == "b" and got.count(None) >= 3 and closed.wait(1)

    @contextmanager
    def broken():
        raise RuntimeError("no")
        yield
    with pytest.raises(RuntimeError):
        list(http.with_pings(broken))


def test_the_cost_of_an_answer_in_parts_is_the_sum(live, monkeypatch):
    from app.services import ai
    with live.application.app_context():
        chat = repo.create_ai_chat(title="t", provider="anthropic", model="claude-opus-5-6", system="s", web=1)
        part = {"content": [{"type": "text", "text": "x"}], "usage": {"output_tokens": 100_000, "stop": "end"}}
        repo.add_ai_messages(chat, [{"type": "text", "text": "q"}], [part, part])
        answer = ai.view_chat(chat)["messages"][-1]
    assert answer["cost_usd"] == pytest.approx(4.0) and answer["text"] == "xx"


def test_a_backup_script_wants_every_table():
    script = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "backup.sh")).read()
    named = json.loads(script.split("required = ")[1].split("\n")[0].replace("{", "[").replace("}", "]"))
    assert set(named) == set(repo._BACKUP_TABLES)
