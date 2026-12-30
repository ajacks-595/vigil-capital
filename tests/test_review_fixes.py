"""Regression tests for the 2026-10-03 repo-review findings (API + security).

Engine-level regressions live in test_portfolio.py; these exercise the HTTP
surface: validation, calendar, snapshots, refresh, settings, restore, the
security guard (Host / CSRF / login) and notifications.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import FAKE_MARKET, add_holding, make_app

TODAY = datetime.now(timezone.utc).date()


def _strict_json(resp):
    """Parse like a browser would: NaN/Infinity tokens are a hard error."""
    def reject(token):
        raise ValueError(f"non-JSON token {token}")
    return json.loads(resp.get_data(as_text=True), parse_constant=reject)


def _hid(resp):
    return resp.get_json()["data"]["id"]


def _patch_market(monkeypatch, **overrides):
    import app.services.prices as prices
    market = {**FAKE_MARKET, **overrides}
    monkeypatch.setattr(prices, "get_market_map",
                        lambda tickers: {t.upper(): dict(market) for t in tickers})
    monkeypatch.setattr(prices, "get_market", lambda s: dict(market))
    return market


# --------------------------------------------------------------------------- #
# Sales: required date, no overselling
# --------------------------------------------------------------------------- #

def test_sale_requires_date(client):
    hid = _hid(add_holding(client, "MAIN", purchase_date="2025-01-10"))
    r = client.post(f"/api/holdings/{hid}/sales",
                    json={"shares": 10, "price_per_share": 30})
    assert r.status_code == 400 and "sale_date" in r.get_json()["error"]


def test_oversell_rejected_including_backdated(client):
    hid = _hid(add_holding(client, "MAIN", shares=100, purchase_date="2025-01-10"))
    over = client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 150, "price_per_share": 30, "sale_date": "2025-06-01"})
    assert over.status_code == 400 and "only 100" in over.get_json()["error"]
    ok = client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 60, "price_per_share": 30, "sale_date": "2025-09-01"})
    assert ok.status_code == 201
    # A back-dated sale that would leave the September sale short is refused.
    back = client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 50, "price_per_share": 30, "sale_date": "2025-03-01"})
    assert back.status_code == 400
    # Editing the existing sale beyond the holding is refused too.
    sid = _hid(ok)
    assert client.put(f"/api/sales/{sid}", json={"shares": 101}).status_code == 400
    assert client.put(f"/api/sales/{sid}", json={"shares": 100}).status_code == 200
    assert client.put(f"/api/sales/{sid}", json={"sale_date": ""}).status_code == 400


# --------------------------------------------------------------------------- #
# Input validation: dates and non-finite numbers
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", ["1900-01-01", "20250110", "2025-13-01",
                                 (TODAY + timedelta(days=5)).isoformat()])
def test_trade_dates_bounded_and_strict(client, bad):
    hid = _hid(add_holding(client, "MAIN"))
    r = client.post(f"/api/holdings/{hid}/purchases", json={
        "shares": 1, "price_per_share": 1, "purchase_date": bad})
    assert r.status_code == 400


@pytest.mark.parametrize("bad", ["1e999", "NaN", "inf", "-inf"])
def test_non_finite_numbers_rejected(client, bad):
    hid = _hid(add_holding(client, "MAIN"))
    r = client.post(f"/api/holdings/{hid}/purchases",
                    json={"shares": bad, "price_per_share": 1})
    assert r.status_code == 400
    _strict_json(client.get("/api/portfolio"))


def test_negative_fees_and_fx_rate_rejected(client):
    hid = _hid(add_holding(client, "MAIN"))
    url = f"/api/holdings/{hid}/purchases"
    assert client.post(url, json={"shares": 1, "price_per_share": 1,
                                  "fees": -5}).status_code == 400
    assert client.post(url, json={"shares": 1, "price_per_share": 1,
                                  "price_currency": "USD", "fx_rate": 0}).status_code == 400
    r = client.post("/api/holdings", json={"ticker": "ARCC", "stop_loss": -1})
    assert r.status_code == 400


# --------------------------------------------------------------------------- #
# Dividend currency (pence must stay pence)
# --------------------------------------------------------------------------- #

def test_dividend_currency_case_preserved_and_defaults_to_holding(client, monkeypatch):
    _patch_market(monkeypatch, price_usd=1450.0, currency="GBp")
    hid = _hid(client.post("/api/holdings", json={
        "ticker": "BRSC.L", "shares": 1000, "price_per_share": 1400,
        "price_currency": "GBp", "purchase_date": "2025-01-01"}))
    explicit = client.post(f"/api/holdings/{hid}/dividends", json={
        "status": "received", "amount_per_share": 4.5, "currency": "GBp",
        "pay_date": "2026-06-01"})
    implicit = client.post(f"/api/holdings/{hid}/dividends", json={
        "status": "received", "amount_per_share": 4.5, "pay_date": "2026-07-01"})
    assert explicit.get_json()["data"]["currency"] == "GBp"
    assert implicit.get_json()["data"]["currency"] == "GBp"
    h = client.get("/api/portfolio").get_json()["data"]["holdings"][0]
    assert h["dividends_received_gbp"] == 90.0  # 2 x 4.5p x 1000 / 100
    bad = client.post(f"/api/holdings/{hid}/dividends", json={
        "status": "received", "amount_per_share": 1, "currency": "pounds"})
    assert bad.status_code == 400


# --------------------------------------------------------------------------- #
# Calendar, snapshots, refresh
# --------------------------------------------------------------------------- #

def test_calendar_hides_fully_sold_holding(client):
    from app import repository as repo
    hid = _hid(add_holding(client, "MAIN", shares=100, purchase_date="2025-01-01"))
    client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 100, "price_per_share": 30, "sale_date": TODAY.isoformat()})
    with client.application.app_context():
        repo.create_dividend(holding_id=hid,
                             ex_date=(TODAY + timedelta(days=10)).isoformat(),
                             amount_per_share=0.25, source="yfinance")
    cal = client.get("/api/dividends/calendar").get_json()["data"]
    assert [r for r in cal if r["ticker"] == "MAIN"] == []


def test_snapshot_skipped_while_prices_missing(client, monkeypatch):
    add_holding(client, "MAIN")
    _patch_market(monkeypatch, price_usd=None)
    client.get("/api/portfolio")
    assert client.get("/api/snapshots?days=0").get_json()["data"] == []
    _patch_market(monkeypatch)
    client.get("/api/portfolio")
    assert len(client.get("/api/snapshots?days=0").get_json()["data"]) == 1


def test_nan_quote_never_breaks_json(client, monkeypatch):
    add_holding(client, "MAIN")
    _patch_market(monkeypatch, price_usd=float("nan"))
    data = _strict_json(client.get("/api/portfolio"))["data"]
    assert data["holdings"][0]["current_value_gbp"] is None


def test_refresh_expires_instead_of_deleting(client):
    from app import cache
    with client.application.app_context():
        cache.set_value("price:MAIN", {"price_usd": 10.0, "currency": "USD"}, 3600)
    assert client.post("/api/refresh", json={}).status_code == 200
    with client.application.app_context():
        entry = cache.get_entry("price:MAIN")
        assert entry is not None and entry["fresh"] is False
        # ...so an upstream failure still serves the last good value, stale.

        def down():
            raise RuntimeError("yahoo down")
        got = cache.cached_call("price:MAIN", 60, down)
    assert got["stale"] is True and got["value"]["price_usd"] == 10.0


# --------------------------------------------------------------------------- #
# Settings validation
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("payload", [
    {"price_cache_minutes": "1e400"}, {"price_cache_minutes": "inf"},
    {"price_cache_minutes": 0}, {"benchmark_mortgage": 250},
    {"notify_webhook_type": "slack"}, {"notify_webhook_url": "ftp://x/y"},
    {"benchmark_ticker": "=CMD"},
])
def test_settings_rejects_bad_values(client, payload):
    assert client.put("/api/settings", json=payload).status_code == 400


def test_settings_blank_numeric_is_ignored(client):
    r = client.put("/api/settings", json={"benchmark_isa": "", "benchmark_ticker": "isf.l"})
    data = r.get_json()["data"]
    assert data["benchmark_isa"] == "3.6" and data["benchmark_ticker"] == "ISF.L"


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #

def test_restore_rejects_orphans_atomically(client):
    add_holding(client, "MAIN")
    backup = client.get("/api/backup").get_json()
    backup["tables"]["purchases"].append({
        "id": 99, "holding_id": 999, "shares": 1, "price_per_share": 1,
        "price_currency": "GBP", "fees": 0, "created_at": "x"})
    r = client.post("/api/restore", json=backup)
    assert r.status_code == 400 and "missing holding" in r.get_json()["error"]
    # Nothing changed: the original holding is still there.
    assert [h["ticker"] for h in client.get("/api/holdings").get_json()["data"]] == ["MAIN"]


def test_restore_type_checks_and_reseeds_settings(client):
    rest = {"purchases": [], "sales": [], "dividends": []}
    bad = {"version": 1, "tables": {**rest, "holdings": [{
        "id": 1, "ticker": "MAIN", "currency": "USD", "account_type": "GIA",
        "alert_threshold_pct": "<b>5</b>", "created_at": "x", "updated_at": "x"}]}}
    r = client.post("/api/restore", json=bad)
    assert r.status_code == 400 and "alert_threshold_pct" in r.get_json()["error"]
    good = {"version": 1, "tables": {**rest, "holdings": [{
        "id": 1, "ticker": "main", "currency": "USD", "account_type": "GIA",
        "alert_threshold_pct": 5, "created_at": "x", "updated_at": "x"}]}}
    assert client.post("/api/restore", json=good).status_code == 200
    assert client.get("/api/holdings").get_json()["data"][0]["ticker"] == "MAIN"
    settings = client.get("/api/settings").get_json()["data"]
    assert settings["price_cache_minutes"] == "20"  # defaults re-seeded


# --------------------------------------------------------------------------- #
# Error envelope, rename during an outage
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("method,path", [("GET", "/api/restore"),
                                         ("DELETE", "/api/settings"),
                                         ("POST", "/api/portfolio")])
def test_405_uses_json_envelope(client, method, path):
    r = client.open(path, method=method)
    assert r.status_code == 405 and r.is_json
    assert r.get_json() == {"success": False, "data": None,
                            "error": "method not allowed"}


def test_rename_during_outage_keeps_currency(client, monkeypatch):
    _patch_market(monkeypatch, currency="GBp", sector="Financial Services")
    hid = _hid(client.post("/api/holdings", json={"ticker": "BRSC"}))
    _patch_market(monkeypatch, price_usd=None, name=None, currency=None, sector=None)
    updated = client.put(f"/api/holdings/{hid}", json={"ticker": "BRSC.L"}).get_json()["data"]
    assert updated["ticker"] == "BRSC.L"
    assert updated["currency"] == "GBp" and updated["sector"] == "Financial Services"


# --------------------------------------------------------------------------- #
# Security guard: Host header, CSRF, login
# --------------------------------------------------------------------------- #

def test_untrusted_host_rejected(client):
    assert client.get("/api/portfolio", headers={"Host": "rebind.evil.example"}).status_code == 400
    assert client.get("/", headers={"Host": "rebind.evil.example"}).status_code == 400
    for ok in ("localhost:8765", "192.168.1.5:8765", "[::1]:8765", "127.0.0.1"):
        assert client.get("/api/health", headers={"Host": ok}).status_code == 200


def test_allowed_hosts_config(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch,
                 ALLOWED_HOSTS=["vigil.example.com", ".lan"]).test_client()
    assert c.get("/api/health", headers={"Host": "vigil.example.com"}).status_code == 200
    assert c.get("/api/health", headers={"Host": "box.lan:8765"}).status_code == 200
    assert c.get("/api/health", headers={"Host": "other.example.com"}).status_code == 400


def test_cross_site_writes_blocked(client):
    cross = {"Sec-Fetch-Site": "cross-site"}
    assert client.post("/api/refresh", headers=cross).status_code == 403
    assert client.post("/api/refresh", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert client.post("/api/refresh", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/refresh", json={},
                       headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert client.post("/api/refresh", json={},
                       headers={"Origin": "http://localhost"}).status_code == 200
    assert client.get("/api/health", headers=cross).status_code == 200  # reads OK


@pytest.fixture
def auth_client(tmp_path, monkeypatch):
    from werkzeug.security import generate_password_hash
    # Low iteration count keeps the tests fast; production hashes use 600k.
    pw_hash = generate_password_hash("correct horse battery", method="pbkdf2:sha256:1000")
    return make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH=pw_hash).test_client()


def test_auth_gates_api_and_pages(auth_client):
    assert auth_client.get("/api/health").status_code == 200  # healthcheck stays open
    r = auth_client.get("/api/portfolio")
    assert r.status_code == 401 and r.get_json()["error"] == "login required"
    page = auth_client.get("/")
    assert page.status_code == 302 and "/login" in page.headers["Location"]
    assert auth_client.get("/login").status_code == 200


def test_login_logout_and_redirect_safety(auth_client):
    bad = auth_client.post("/login", data={"password": "nope"})
    assert bad.status_code == 401
    ok = auth_client.post("/login", data={"password": "correct horse battery",
                                          "next": "//evil.example/x"})
    assert ok.status_code == 302 and ok.headers["Location"] == "/"
    assert auth_client.get("/api/portfolio").status_code == 200
    cookie = auth_client.get_cookie("vigil_session")
    assert cookie is not None and cookie.http_only and cookie.same_site == "Lax"
    auth_client.post("/logout")
    assert auth_client.get("/api/portfolio").status_code == 401


def test_login_lockout(auth_client):
    for _ in range(5):
        assert auth_client.post("/login", data={"password": "x"}).status_code == 401
    locked = auth_client.post("/login", data={"password": "correct horse battery"})
    assert locked.status_code == 429


def test_auth_uses_persistent_random_secret(tmp_path, monkeypatch):
    from werkzeug.security import generate_password_hash
    h = generate_password_hash("correct horse battery", method="pbkdf2:sha256:1000")
    a = make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH=h,
                 SECRET_KEY="vigil-dev-key-change-me")
    b = make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH=h,
                 SECRET_KEY="vigil-dev-key-change-me")
    assert a.config["SECRET_KEY"] != "vigil-dev-key-change-me"
    assert a.config["SECRET_KEY"] == b.config["SECRET_KEY"]  # shared by workers
    assert (tmp_path / ".secret_key").stat().st_mode & 0o077 == 0


def test_malformed_hash_fails_closed(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError):
        make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH="not-a-hash")


def test_cli_hash_meets_pbkdf2_minimum():
    from werkzeug.security import check_password_hash

    from app.security import hash_password
    h = hash_password("a long enough password")
    assert h.startswith("pbkdf2:sha256:600000$")
    assert check_password_hash(h, "a long enough password")
    with pytest.raises(ValueError):
        hash_password("short")


# --------------------------------------------------------------------------- #
# Notifications: background delivery, no token leaks
# --------------------------------------------------------------------------- #

def test_alerts_delivered_off_request_thread_and_deduped(client, monkeypatch):
    import app.services.notify as notify
    sent, spawned = [], []
    monkeypatch.setattr(notify, "_post",
                        lambda wtype, url, msg: (sent.append(msg) or (True, "sent")))
    monkeypatch.setattr(notify, "_spawn",
                        lambda fn, *args: (spawned.append(fn), fn(*args)))
    client.put("/api/settings", json={"notify_webhook_type": "discord",
                                      "notify_webhook_url": "https://hooks.example/abc/SECRET"})
    add_holding(client, "MAIN", stop_loss=55)  # stubbed price $50 -> breached
    client.get("/api/portfolio")
    client.get("/api/portfolio")
    assert len(spawned) == 1 and len(sent) == 1 and "stop-loss" in sent[0]


def test_webhook_errors_do_not_echo_the_url(client, monkeypatch):
    import app.services.notify as notify

    class Boom:
        @staticmethod
        def post(url, **kw):
            raise ConnectionError(f"failed to reach {url}")
    monkeypatch.setattr(notify, "requests", Boom)
    client.put("/api/settings", json={"notify_webhook_type": "discord",
                                      "notify_webhook_url": "https://hooks.example/abc/SECRET"})
    r = client.post("/api/notify/test", json={})
    assert r.status_code == 400 and "SECRET" not in r.get_data(as_text=True)


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #

def test_currency_normalisation():
    from app.validation import norm_price_currency, norm_quote_currency
    assert norm_quote_currency("GBp") == "GBp"
    assert norm_quote_currency("gbx") == "GBp"
    assert norm_quote_currency("GBP") == "GBP"
    assert norm_quote_currency("usd") == "USD"
    assert norm_quote_currency("pounds") is None
    assert norm_price_currency("GBX") == "GBp"
    assert norm_price_currency("EUR") is None


# --------------------------------------------------------------------------- #
# Client allow-list (ALLOWED_CLIENTS)
# --------------------------------------------------------------------------- #

def test_client_allow_list(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch,
                 ALLOWED_CLIENTS=["192.168.1.10", "172.16.0.0/12"]).test_client()

    def get(path, ip):
        return c.get(path, environ_base={"REMOTE_ADDR": ip})
    assert get("/api/portfolio", "192.168.1.10").status_code == 200      # the proxy
    assert get("/", "172.21.0.1").status_code == 200                  # on-host monitor
    assert get("/api/portfolio", "127.0.0.1").status_code == 200      # loopback
    assert get("/api/portfolio", "::ffff:192.168.1.10").status_code == 200
    refused = get("/api/portfolio", "192.168.1.20")
    assert refused.status_code == 403
    assert "ALLOWED_CLIENTS" in refused.get_json()["error"]
    assert get("/", "192.168.1.20").status_code == 403
    assert get("/api/health", "192.168.1.20").status_code == 200        # monitors


def test_client_allow_list_ignores_forwarded_for(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch, ALLOWED_CLIENTS=["192.168.1.10"],
                 PROXY_FIX_HOPS=1).test_client()
    via_proxy = c.get("/api/portfolio", environ_base={"REMOTE_ADDR": "192.168.1.10"},
                      headers={"X-Forwarded-For": "203.0.113.9"})
    assert via_proxy.status_code == 200
    forged = c.get("/api/portfolio", environ_base={"REMOTE_ADDR": "192.168.1.20"},
                   headers={"X-Forwarded-For": "192.168.1.10"})
    assert forged.status_code == 403


def test_bad_allowed_clients_fails_closed(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError):
        make_app(tmp_path, monkeypatch, ALLOWED_CLIENTS=["192.168.1.300"])
