"""Unit and integration tests for optional read-only Trading 212 sync."""
import base64
from datetime import datetime, timedelta, timezone

import requests

from tests.conftest import make_app

TODAY = datetime.now(timezone.utc).date()


def _d(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


class _FakeResponse:
    def __init__(self, status_code: int, payload, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_zero_config_leaves_app_fully_working(client):
    from app.services import t212

    with client.application.app_context():
        assert t212.is_configured() is False

    html = client.get("/").get_data(as_text=True)
    assert 'id="sync-t212-btn" hidden' in html

    r = client.post("/api/sync/t212", json={})
    assert r.status_code == 400
    assert "not configured" in r.get_json()["error"].lower()

    # Regular refresh still works with zero T212 config.
    ref = client.post("/api/refresh", json={})
    assert ref.status_code == 200
    assert "t212" not in ref.get_json()["data"]


def test_ticker_normalization():
    from app.services.t212 import normalize_t212_ticker

    assert normalize_t212_ticker("AAPL_US_EQ") == "AAPL"
    assert normalize_t212_ticker("BRK_B_US_EQ") == "BRK-B"
    assert normalize_t212_ticker("VUSA_l_EQ") == "VUSA.L"
    assert normalize_t212_ticker("BRSCl_EQ") == "BRSC.L"
    assert normalize_t212_ticker("SAPd_EQ") == "SAP.DE"
    assert normalize_t212_ticker("ASMLa_EQ") == "ASML.AS"
    assert normalize_t212_ticker("NVDA") == "NVDA"
    assert normalize_t212_ticker("=BAD") is None
    assert normalize_t212_ticker("") is None


def test_sync_basic_auth_pagination_idempotency_and_no_double_fx(
    tmp_path, monkeypatch
):
    from app.services import t212

    app = make_app(
        tmp_path,
        monkeypatch,
        T212_API_KEY="my-api-key",
        T212_API_SECRET="my-api-secret",
        T212_ENV="demo",
        T212_DEFAULT_BOOK="swing",
    )
    client = app.test_client()

    # Sync button is visible on the dashboard shell when configured.
    html = client.get("/").get_data(as_text=True)
    assert 'id="sync-t212-btn" hidden' not in html
    assert 'data-t212-configured="true"' in html

    calls: list[tuple[str, dict, dict | None]] = []
    sleeps: list[float] = []
    now_ts = 1_700_000_000.0

    expected_auth = "Basic " + base64.b64encode(
        b"my-api-key:my-api-secret"
    ).decode("ascii")

    buy_date = _d(20)
    sell_date = _d(5)
    div_date = _d(3)

    def fake_get(url, headers=None, params=None, timeout=None, allow_redirects=False):
        assert allow_redirects is False
        calls.append((url, dict(headers or {}), params))
        assert headers["Authorization"] == expected_auth
        assert url.startswith("https://demo.trading212.com/api/v0/equity/")

        if url.endswith("/equity/account/summary"):
            return _FakeResponse(
                200,
                {
                    "id": 42,
                    "currency": "GBP",
                    "totalValue": 2500.0,
                    "cash": {"availableToTrade": 500.0},
                },
            )
        if url.endswith("/equity/positions"):
            return _FakeResponse(
                200,
                [
                    {
                        "quantity": 5.0,
                        "instrument": {
                            "ticker": "NVDA_US_EQ",
                            "name": "NVIDIA Corp",
                            "currency": "USD",
                        },
                    }
                ],
            )
        if "/equity/history/orders" in url:
            if params is not None:
                # Page 1 triggers rate-limit sleep because remaining=0 and nextPagePath!=None
                return _FakeResponse(
                    200,
                    {
                        "items": [
                            {
                                "order": {
                                    "id": 1001,
                                    "side": "BUY",
                                    "status": "FILLED",
                                    "instrument": {
                                        "ticker": "NVDA_US_EQ",
                                        "name": "NVIDIA Corp",
                                        "currencyCode": "USD",
                                    },
                                },
                                "fill": {
                                    "id": 5001,
                                    "quantity": 10.0,
                                    "price": 100.0,  # USD quote, ignored in favour of GBP walletImpact
                                    "filledAt": f"{buy_date}T14:30:00Z",
                                    "walletImpact": {
                                        "currency": "GBP",
                                        "netValue": -800.0,
                                        "taxes": [],
                                    },
                                },
                            },
                            {
                                # Cancelled order must be ignored.
                                "order": {
                                    "id": 1002,
                                    "side": "BUY",
                                    "status": "CANCELLED",
                                    "ticker": "NVDA_US_EQ",
                                    "filledQuantity": 0,
                                }
                            },
                        ],
                        "nextPagePath": "/api/v0/equity/history/orders?limit=50&cursor=page2",
                    },
                    headers={
                        "x-ratelimit-remaining": "0",
                        "x-ratelimit-reset": str(now_ts + 2.5),
                    },
                )
            # Page 2
            return _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "order": {
                                "id": 1003,
                                "side": "SELL",
                                "status": "FILLED",
                                "ticker": "NVDA_US_EQ",
                            },
                            "fill": {
                                "id": 5003,
                                "quantity": 5.0,
                                "filledAt": f"{sell_date}T15:00:00Z",
                                "walletImpact": {
                                    "currency": "GBP",
                                    "netValue": 1000.0,
                                    "taxes": [
                                        {"name": "FX_FEE", "quantity": -1.5, "currency": "GBP"}
                                    ],
                                },
                            },
                        }
                    ],
                    "nextPagePath": None,
                },
                headers={"x-ratelimit-remaining": "4"},
            )
        if "/equity/history/dividends" in url:
            return _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "ticker": "NVDA_US_EQ",
                            "reference": "div-nvda-1",
                            "amount": 12.50,  # GBP actual received
                            "grossAmountPerShare": 0.25,
                            "quantity": 50.0,
                            "paidOn": f"{div_date}T10:00:00Z",
                        }
                    ],
                    "nextPagePath": None,
                },
            )
        if "/equity/history/transactions" in url:
            return _FakeResponse(200, {"items": [], "nextPagePath": None})
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(t212.requests, "get", fake_get)
    monkeypatch.setattr(t212, "_now", lambda: now_ts)
    monkeypatch.setattr(t212, "_sleep", lambda s: sleeps.append(s))

    # Pre-create NVDA with custom target/stop and dividend book to verify
    # sync NEVER overwrites existing user metadata.
    # Actually let's test default book creation on NVDA here and custom metadata
    # preservation on a second ticker, or verify NVDA gets default book='swing'.
    resp1 = client.post("/api/sync/t212", json={})
    assert resp1.status_code == 200
    d1 = resp1.get_json()["data"]
    assert d1["synced"] is True
    assert d1["env"] == "demo"
    assert d1["holdings_created"] == 1
    assert d1["purchases_added"] == 1
    assert d1["sales_added"] == 1
    assert d1["dividends_added"] == 1
    assert sleeps == [2.5]  # respected x-ratelimit-remaining=0 / reset

    # Verify ONLY the 4 allowed read endpoints were called (and page 2 via cursor).
    called_paths = [c[0] for c in calls]
    assert called_paths == [
        "https://demo.trading212.com/api/v0/equity/account/summary",
        "https://demo.trading212.com/api/v0/equity/positions",
        "https://demo.trading212.com/api/v0/equity/history/orders",
        "https://demo.trading212.com/api/v0/equity/history/orders?limit=50&cursor=page2",
        "https://demo.trading212.com/api/v0/equity/history/dividends",
        "https://demo.trading212.com/api/v0/equity/history/transactions",
    ]

    # Verify ZERO double USD->GBP FX conversion!
    # FAKE_FX is 0.8. Buy was £800 for 10 shares -> £80/share.
    # Sell was 5 shares for £1000 net (+£1.50 fee -> £1001.50 gross - £1.50 = £1000 net).
    # Remaining 5 shares cost = £400.00 (NOT 400*0.8=320!).
    # Realised gain = £1000 - £400 = £600.00 (NOT FX-converted!).
    # Dividend = £12.50 (NOT 12.50*0.8=10.00!).
    pf = client.get("/api/portfolio?book=swing").get_json()["data"]
    assert len(pf["holdings"]) == 1
    nvda = pf["holdings"][0]
    assert nvda["ticker"] == "NVDA"
    assert nvda["book"] == "swing"
    assert nvda["shares"] == 5.0
    assert nvda["cost_gbp"] == 400.0
    assert nvda["realised_gain_gbp"] == 600.0
    assert nvda["dividends_received_gbp"] == 12.5

    # Set custom metadata/book on NVDA and re-sync -> must remain untouched and
    # strictly idempotent (zero duplicate purchases/sales/dividends).
    client.put(
        f"/api/holdings/{nvda['id']}",
        json={"target_price": 180.0, "stop_loss": 90.0, "book": "dividend"},
    )

    resp2 = client.post("/api/sync/t212", json={})
    assert resp2.status_code == 200
    d2 = resp2.get_json()["data"]
    assert d2["holdings_created"] == 0
    assert d2["purchases_added"] == 0
    assert d2["sales_added"] == 0
    assert d2["dividends_added"] == 0

    detail = client.get(f"/api/holdings/{nvda['id']}").get_json()["data"]
    assert detail["holding"]["book"] == "dividend"
    assert detail["holding"]["target_price"] == 180.0
    assert len(detail["purchases"]) == 1
    assert len(detail["sales"]) == 1
    assert len(detail["dividends"]) == 1


def test_sync_rejects_cross_origin_next_page_path(tmp_path, monkeypatch):
    from app.services import t212

    app = make_app(
        tmp_path,
        monkeypatch,
        T212_API_KEY="key",
        T212_API_SECRET="secret",
        T212_ENV="live",
    )
    visited: list[str] = []

    def fake_get(url, **kw):
        visited.append(url)
        if url.endswith("/equity/account/summary"):
            return _FakeResponse(200, {"currency": "GBP"})
        if url.endswith("/equity/positions"):
            return _FakeResponse(200, [])
        if url.endswith("/equity/history/orders"):
            return _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "id": 77,
                            "ticker": "AAPL_US_EQ",
                            "side": "BUY",
                            "status": "FILLED",
                            "filledQuantity": 2,
                            "filledValue": 300.0,
                            "dateExecuted": _d(2),
                        }
                    ],
                    "nextPagePath": "https://evil.example/steal-basic-auth",
                },
            )
        return _FakeResponse(200, {"items": [], "nextPagePath": None})

    monkeypatch.setattr(t212.requests, "get", fake_get)
    r = app.test_client().post("/api/sync/t212", json={})
    assert r.status_code == 200
    assert r.get_json()["data"]["purchases_added"] == 1
    assert all(u.startswith("https://live.trading212.com/") for u in visited)


def test_sync_error_handling_and_refresh_graceful_degradation(tmp_path, monkeypatch):
    from app.services import t212

    app = make_app(
        tmp_path,
        monkeypatch,
        T212_API_KEY="super-secret-key",
        T212_API_SECRET="super-secret-pass",
    )
    c = app.test_client()

    # 1. HTTP 429 -> 429 JSON error
    monkeypatch.setattr(
        t212.requests,
        "get",
        lambda *a, **k: _FakeResponse(429, {}, headers={"Retry-After": "12"}),
    )
    r429 = c.post("/api/sync/t212", json={})
    assert r429.status_code == 429
    assert "rate limit" in r429.get_json()["error"].lower()

    # Refresh still succeeds even if T212 is rate-limited.
    ref_429 = c.post("/api/refresh", json={})
    assert ref_429.status_code == 200
    assert ref_429.get_json()["data"]["t212"]["synced"] is False

    # 2. HTTP 401 from T212 -> 502 (not 401!) and never leaks credentials.
    monkeypatch.setattr(
        t212.requests,
        "get",
        lambda *a, **k: _FakeResponse(401, {}),
    )
    r_auth = c.post("/api/sync/t212", json={})
    assert r_auth.status_code == 502
    body = r_auth.get_data(as_text=True)
    assert "super-secret-key" not in body and "super-secret-pass" not in body

    # 3. Network failure -> 502
    def boom(*a, **k):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(t212.requests, "get", boom)
    r_net = c.post("/api/sync/t212", json={})
    assert r_net.status_code == 502
    assert "unreachable" in r_net.get_json()["error"].lower()

    # 4. Rate-limit wait > MAX_RATE_LIMIT_WAIT_SEC raises 429 immediately without sleeping.
    monkeypatch.setattr(t212, "_now", lambda: 1000.0)
    monkeypatch.setattr(
        t212.requests,
        "get",
        lambda url, **k: (
            _FakeResponse(200, {"currency": "GBP"})
            if url.endswith("/summary")
            else _FakeResponse(200, [])
            if url.endswith("/positions")
            else _FakeResponse(
                200,
                {"items": [], "nextPagePath": "?cursor=next"},
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1060"},
            )
        ),
    )
    assert c.post("/api/sync/t212", json={}).status_code == 429


def test_sync_protected_by_csrf_and_auth(tmp_path, monkeypatch):
    from werkzeug.security import generate_password_hash

    pw_hash = generate_password_hash(
        "correct horse battery", method="pbkdf2:sha256:1000"
    )
    app = make_app(
        tmp_path,
        monkeypatch,
        AUTH_PASSWORD_HASH=pw_hash,
        T212_API_KEY="k",
        T212_API_SECRET="s",
    )
    c = app.test_client()

    # CSRF blocked
    assert (
        c.post("/api/sync/t212", headers={"Sec-Fetch-Site": "cross-site"}).status_code
        == 403
    )
    # Unauthenticated blocked
    assert c.post("/api/sync/t212", json={}).status_code == 401


def test_invalid_t212_env_rejected(tmp_path, monkeypatch):
    app = make_app(
        tmp_path,
        monkeypatch,
        T212_API_KEY="k",
        T212_API_SECRET="s",
        T212_ENV="staging",
    )
    r = app.test_client().post("/api/sync/t212", json={})
    assert r.status_code == 400
    assert "T212_ENV" in r.get_json()["error"]


def test_sync_handles_flat_orders_and_rate_limit_wait_zero(tmp_path, monkeypatch):
    from app.services import t212

    app = make_app(
        tmp_path,
        monkeypatch,
        T212_API_KEY="k",
        T212_API_SECRET="s",
    )
    # Test flat order shape + refresh integration when T212 succeeds.
    def fake_get(url, **kw):
        if url.endswith("/summary"):
            return _FakeResponse(200, {"currency": "GBP"})
        if url.endswith("/positions"):
            return _FakeResponse(200, [])
        if "/equity/history/orders" in url:
            return _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "id": 900,
                            "ticker": "VUSA_l_EQ",
                            "side": "BUY",
                            "status": "FILLED",
                            "filledQuantity": 4.0,
                            "filledValue": 320.0,
                            "dateExecuted": _d(4),
                        }
                    ],
                    "nextPagePath": None,
                },
            )
        return _FakeResponse(200, {"items": [], "nextPagePath": None})

    monkeypatch.setattr(t212.requests, "get", fake_get)
    ref = app.test_client().post("/api/refresh", json={})
    assert ref.status_code == 200
    data = ref.get_json()["data"]
    assert data["t212"]["synced"] is True
    assert data["t212"]["purchases_added"] == 1

    pf = app.test_client().get("/api/portfolio?book=swing").get_json()["data"]
    assert pf["holdings"][0]["ticker"] == "VUSA.L"
    assert pf["holdings"][0]["cost_gbp"] == 320.0
