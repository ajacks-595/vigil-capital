"""Pytest fixtures: an app bound to a temp SQLite DB with all yfinance-touching
services stubbed, so the suite never hits the network.

Run: pip install -r requirements.txt && pytest -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FAKE_MARKET = {
    "price_usd": 50.0, "name": "Test Co", "currency": "USD",
    "sector": "Financial Services",
    "price_source": "live", "stale": False,
    "annual_dividend_usd": 4.0, "annual_dividend_source": "info",
    "frequency": "quarterly", "upcoming_ex_date": None, "upcoming_pay_date": None,
    "last_amount_per_share": 1.0, "dividend_stale": False,
}
FAKE_FX = {"gbp_per_usd": 0.8, "usd_per_gbp": 1.25, "stale": False, "fetched_at": None}


PROXY_LOGIN = {"AUTH_PROXY_HEADER": "Remote-User", "ALLOWED_CLIENTS": ["127.0.0.1"]}


def signed_in(application):
    """Make this app's test clients send what a sign-in proxy would."""
    from flask.testing import FlaskClient

    class SignedInClient(FlaskClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.environ_base["HTTP_REMOTE_USER"] = "tester"

    application.test_client_class = SignedInClient
    return application


def make_app(tmp_path, monkeypatch, **config):
    """An app on a temp DB with every yfinance-touching service stubbed.
    Extra keyword arguments override config (e.g. AUTH_PASSWORD_HASH)."""
    from app import create_app

    if not {"AUTH_PASSWORD_HASH", "AUTH_PROXY_HEADER"} & set(config):
        config = {**PROXY_LOGIN, **config}
    application = create_app({"TESTING": True,
                             "DB_PATH": str(tmp_path / "test.db"), **config})
    if config.get("AUTH_PROXY_HEADER"):
        signed_in(application)

    import app.routes.crud as crud_routes
    import app.services.dashboard as dashboard
    import app.services.fx as fx
    import app.services.market as market
    import app.services.news as news
    import app.services.prices as prices

    monkeypatch.setattr(
        prices, "get_market_map",
        lambda tickers: {t.upper(): dict(FAKE_MARKET) for t in tickers})
    monkeypatch.setattr(
        prices, "get_quote",
        lambda s: {"price_usd": 50.0, "name": "Test Co", "currency": "USD",
                   "stale": False, "price_source": "live"})
    monkeypatch.setattr(prices, "get_market", lambda s: dict(FAKE_MARKET))
    monkeypatch.setattr(
        prices, "get_price_history",
        lambda s, period="1mo": [{"date": "2026-06-01", "close": 10.0},
                                 {"date": "2026-06-02", "close": 11.0}])
    monkeypatch.setattr(fx, "get_fx", lambda: dict(FAKE_FX))
    monkeypatch.setattr(
        news, "get_feed",
        lambda tickers, **k: {"items": [], "stale": False, "fetched_at": None})

    def _no_network(*_a, **_k):
        raise market.MarketDataError("no network in tests")
    monkeypatch.setattr(market, "make_ticker", _no_network)
    # sync_holding is bound by name in these modules — patch where used.
    monkeypatch.setattr(dashboard, "sync_holding", lambda *a, **k: 0)
    monkeypatch.setattr(crud_routes, "sync_holding", lambda *a, **k: 0)
    return application


@pytest.fixture
def app(tmp_path, monkeypatch):
    yield make_app(tmp_path, monkeypatch)


@pytest.fixture
def client(app):
    return app.test_client()


def add_holding(client, ticker="MAIN", shares=100, price=20.0, **extra):
    payload = {"ticker": ticker, "shares": shares, "price_per_share": price,
               "price_currency": "GBP"}
    payload.update(extra)
    return client.post("/api/holdings", json=payload)


class FakeYahoo:
    """Stands in for app.services.market's fetchers, so the real caching, sync and
    FX code runs. Tests set quotes/meta/history per ticker and `down` for an outage;
    `calls` counts upstream requests."""

    def __init__(self):
        self.quotes, self.meta, self.history, self.splits = {}, {}, {}, {}
        self.fx, self.rates, self.fx_on_date = 0.8, {}, {}
        self.down: set = set()  # tickers, or "*" for everything
        self.calls: dict = {}

    def _hit(self, kind, key="*"):
        from app.services.market import MarketDataError
        self.calls[kind] = self.calls.get(kind, 0) + 1
        if "*" in self.down or key in self.down:
            raise MarketDataError(f"{kind} down")

    def fetch_quote(self, symbol):
        self._hit("quote", symbol)
        return {"price_usd": 50.0, "name": None, "currency": "USD",
                **self.quotes.get(symbol, {})}

    def fetch_dividend_meta(self, symbol):
        self._hit("info")
        return {"annual_dividend_usd": None, "annual_dividend_source": None,
                "upcoming_ex_date": None, "upcoming_pay_date": None,
                "last_amount_per_share": 1.0, "frequency": "quarterly",
                "currency": None, "info_ok": True, "sector": None,
                "name": f"{symbol} plc", "history": self.history.get(symbol, []),
                **self.meta.get(symbol, {})}

    def fetch_dividend_history(self, symbol, limit=40):
        self._hit("history")
        return self.history.get(symbol, [])

    def fetch_fx_gbp_per_usd(self, symbol="GBPUSD=X"):
        self._hit("fx")
        return {"usd_per_gbp": 1 / self.fx, "gbp_per_usd": self.fx}

    def fetch_rate_to_gbp(self, currency):
        self._hit("rate")
        if currency not in self.rates:
            from app.services.market import MarketDataError
            raise MarketDataError(f"no rate for {currency}")
        return {"gbp_per_unit": self.rates[currency]}

    def fetch_fx_on_date(self, day):
        self._hit("fx_on_date")
        if day not in self.fx_on_date:
            from app.services.market import MarketDataError
            raise MarketDataError(f"no rate on {day}")
        return {"gbp_per_usd": self.fx_on_date[day]}

    def fetch_price_history(self, symbol, period="1mo"):
        self._hit("prices")
        return [{"date": "2026-06-01", "close": 10.0}, {"date": "2026-06-02", "close": 11.0}]

    def fetch_splits(self, symbol):
        self._hit("splits", symbol)
        return self.splits.get(symbol, [])

    def fetch_news(self, symbol, limit=8):
        self._hit("news")
        return []


@pytest.fixture
def yahoo(monkeypatch):
    from app.services import market
    fake = FakeYahoo()
    for name in dir(fake):
        if name.startswith("fetch_"):
            monkeypatch.setattr(market, name, getattr(fake, name))
    return fake


@pytest.fixture
def live(tmp_path, yahoo):
    """A client whose services are real and only Yahoo is fake."""
    from app import create_app
    return signed_in(create_app({"DB_PATH": str(tmp_path / "live.db"),
                                 **PROXY_LOGIN})).test_client()
