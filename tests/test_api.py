"""API endpoint tests: envelope shape, CRUD, computed portfolio, exports."""
from datetime import datetime, timedelta, timezone

from tests.conftest import add_holding


def _envelope(resp):
    assert resp.is_json
    body = resp.get_json()
    assert set(body.keys()) == {"success", "data", "error"}
    return body


def test_health(client):
    body = _envelope(client.get("/api/health"))
    assert body["success"] is True
    assert body["data"]["status"] == "ok"


def test_create_and_list_holding(client):
    r = add_holding(client, "MAIN")
    assert r.status_code == 201
    body = _envelope(r)
    assert body["data"]["ticker"] == "MAIN"

    listing = _envelope(client.get("/api/holdings"))
    assert len(listing["data"]) == 1


def test_duplicate_ticker_rejected(client):
    add_holding(client, "ARCC")
    r = add_holding(client, "ARCC")
    assert r.status_code == 409
    assert _envelope(r)["success"] is False


def test_invalid_ticker_rejected(client):
    r = client.post("/api/holdings", json={"ticker": "no spaces!"})
    assert r.status_code == 400


def test_portfolio_computes_values(client):
    add_holding(client, "MAIN", shares=100, price=20.0, target_price=60, stop_loss=40)
    body = _envelope(client.get("/api/portfolio"))
    data = body["data"]
    assert "summary" in data and "holdings" in data and "benchmarks" in data
    h = data["holdings"][0]
    # 100 @ £20 = £2000 cost; price $50 * 0.8 fx = £4000 value
    assert h["cost_gbp"] == 2000.0
    assert h["current_value_gbp"] == 4000.0
    assert h["price_gain_gbp"] == 2000.0
    assert h["allocation_pct"] == 100.0
    assert h["alert_state"] == "none"
    assert data["summary"]["total_value_gbp"] == 4000.0


def test_add_tranche_weighted_average(client):
    r = add_holding(client, "O", shares=10, price=50.0)
    hid = r.get_json()["data"]["id"]
    client.post(f"/api/holdings/{hid}/purchases",
                json={"shares": 10, "price_per_share": 70, "price_currency": "GBP"})
    body = _envelope(client.get("/api/portfolio"))
    h = body["data"]["holdings"][0]
    assert h["shares"] == 20.0
    assert h["cost_gbp"] == 10 * 50 + 10 * 70  # 1200
    assert h["avg_cost_gbp_per_share"] == 60.0


def test_record_dividend_and_income(client):
    r = add_holding(client, "MAIN")
    hid = r.get_json()["data"]["id"]
    dr = client.post(f"/api/holdings/{hid}/dividends",
                     json={"amount_received_gbp": 80.0, "status": "received",
                           "pay_date": "2026-06-10"})
    assert dr.status_code == 201
    body = _envelope(client.get("/api/portfolio"))
    h = body["data"]["holdings"][0]
    assert h["dividends_received_gbp"] == 80.0
    assert body["data"]["summary"]["income_all_time_gbp"] == 80.0


def test_received_dividend_requires_amount(client):
    r = add_holding(client, "MAIN")
    hid = r.get_json()["data"]["id"]
    bad = client.post(f"/api/holdings/{hid}/dividends",
                      json={"status": "received"})
    assert bad.status_code == 400


def test_targets_drive_alert_state(client):
    # price is stubbed at $50; stop at 55 → breached.
    add_holding(client, "MAIN", target_price=100, stop_loss=55)
    body = _envelope(client.get("/api/portfolio"))
    assert body["data"]["holdings"][0]["alert_state"] == "stop_breached"


def test_delete_holding(client):
    r = add_holding(client, "MAIN")
    hid = r.get_json()["data"]["id"]
    assert client.delete(f"/api/holdings/{hid}").status_code == 200
    assert len(client.get("/api/holdings").get_json()["data"]) == 0


def test_settings_roundtrip(client):
    put = client.put("/api/settings", json={"benchmark_mortgage": "6.5"})
    assert _envelope(put)["data"]["benchmark_mortgage"] == "6.5"
    got = client.get("/api/settings").get_json()["data"]
    assert got["benchmark_mortgage"] == "6.5"


def test_calendar_and_news_and_allocation(client):
    add_holding(client, "MAIN")
    assert _envelope(client.get("/api/dividends/calendar"))["success"]
    assert _envelope(client.get("/api/news"))["success"]
    assert _envelope(client.get("/api/allocation"))["success"]


def test_calendar_keeps_dividend_between_ex_and_pay(client):
    # A dividend must stay on the calendar after ex until it is paid.
    today = datetime.now(timezone.utc).date()
    hid = client.post("/api/holdings", json={"ticker": "ARCC"}).get_json()["data"]["id"]
    # (a) ex passed, pay still upcoming -> present and flagged awaiting_payment.
    client.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": (today - timedelta(days=1)).isoformat(),
        "pay_date": (today + timedelta(days=14)).isoformat(),
        "amount_per_share": 0.48, "status": "announced"})
    # (b) already paid (pay date in the past) -> excluded.
    client.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": (today - timedelta(days=40)).isoformat(),
        "pay_date": (today - timedelta(days=25)).isoformat(),
        "amount_per_share": 0.48, "status": "announced"})
    rows = [r for r in _envelope(client.get("/api/dividends/calendar?days=120"))["data"]
            if r["ticker"] == "ARCC"]
    assert len(rows) == 1
    assert rows[0]["awaiting_payment"] is True


def test_csv_exports(client):
    add_holding(client, "MAIN")
    h = client.get("/api/export/holdings.csv")
    assert h.status_code == 200
    assert "text/csv" in h.content_type
    assert b"ticker" in h.data and b"MAIN" in h.data
    d = client.get("/api/export/dividends.csv")
    assert d.status_code == 200


def test_sparklines_and_benchmark(client):
    add_holding(client, "MAIN")
    sp = _envelope(client.get("/api/sparklines"))["data"]
    assert "MAIN" in sp
    assert sp["MAIN"]["points"] == [10.0, 11.0]
    assert sp["MAIN"]["change_pct"] == 10.0  # (11-10)/10
    bench = _envelope(client.get("/api/benchmark?days=365"))["data"]
    assert bench["ticker"] == "SPY" and len(bench["points"]) == 2


def test_backup_restore_roundtrip(client):
    add_holding(client, "MAIN", shares=10, price=5)
    backup = client.get("/api/backup").get_json()   # raw JSON (not enveloped)
    assert backup["tables"]["holdings"]
    hid = client.get("/api/holdings").get_json()["data"][0]["id"]
    client.delete(f"/api/holdings/{hid}")
    assert client.get("/api/holdings").get_json()["data"] == []
    assert client.post("/api/restore", json=backup).status_code == 200
    restored = client.get("/api/holdings").get_json()["data"]
    assert [h["ticker"] for h in restored] == ["MAIN"]
    detail = client.get(f"/api/holdings/{restored[0]['id']}").get_json()["data"]
    assert len(detail["purchases"]) == 1  # child rows restored too


def test_restore_rejects_junk(client):
    assert client.post("/api/restore", json={"nope": 1}).status_code == 400


def test_notify_test_unconfigured_is_400(client):
    assert client.post("/api/notify/test", json={}).status_code == 400


def test_settings_accept_benchmark_and_webhook(client):
    put = client.put("/api/settings", json={
        "benchmark_ticker": "ISF.L", "notify_webhook_type": "discord",
        "notify_webhook_url": "https://example.invalid/hook"})
    data = _envelope(put)["data"]
    assert data["benchmark_ticker"] == "ISF.L"
    assert data["notify_webhook_type"] == "discord"


def test_security_headers(client):
    resp = client.get("/api/health")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert "Content-Security-Policy" in resp.headers
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
    assert resp.headers.get("Cross-Origin-Resource-Policy") == "same-origin"
    # API responses hold financial data, so browsers and proxies must not store
    # them; static files keep Flask's own revalidation policy.
    assert client.get("/api/portfolio").headers["Cache-Control"] == "no-store"
    assert client.get("/static/js/app.js").headers["Cache-Control"] != "no-store"


def test_unknown_api_route_json_404(client):
    r = client.get("/api/does-not-exist")
    assert r.status_code == 404
    assert r.get_json()["success"] is False


def test_settings_rejects_non_numeric(client):
    bad = client.put("/api/settings", json={"price_cache_minutes": "abc"})
    assert bad.status_code == 400
    assert bad.get_json()["success"] is False
    # A good value still works.
    ok = client.put("/api/settings", json={"price_cache_minutes": "15"})
    assert ok.status_code == 200


def test_csv_formula_injection_neutralised(client):
    # A note starting with '=' must be prefixed so spreadsheets don't run it.
    r = add_holding(client, "MAIN")
    hid = r.get_json()["data"]["id"]
    client.post(f"/api/holdings/{hid}/dividends",
                json={"amount_received_gbp": 5, "status": "received",
                      "note": "=HYPERLINK(1)"})
    csv_out = client.get("/api/export/dividends.csv").get_data(as_text=True)
    assert "'=HYPERLINK(1)" in csv_out      # apostrophe-prefixed
    assert ",=HYPERLINK(1)" not in csv_out   # never a raw leading '='


def test_leading_equals_ticker_rejected(client):
    r = client.post("/api/holdings", json={"ticker": "=CMD"})
    assert r.status_code == 400


def _patch_gbp_quote(monkeypatch):
    """Point the price service at a GBp (pence) quote, à la BRSC.L."""
    import app.services.prices as prices
    gbp_market = {
        "price_usd": 1450.0, "name": "BlackRock Smaller Cos", "currency": "GBp",
        "price_source": "live", "stale": False, "annual_dividend_usd": 30.0,
        "annual_dividend_source": "info", "frequency": "semiannual",
        "upcoming_ex_date": None, "upcoming_pay_date": None,
        "last_amount_per_share": 15.0, "dividend_stale": False,
    }
    monkeypatch.setattr(
        prices, "get_market_map",
        lambda tickers: {t.upper(): dict(gbp_market) for t in tickers})
    monkeypatch.setattr(prices, "get_market", lambda s: dict(gbp_market))
    monkeypatch.setattr(
        prices, "get_quote",
        lambda s: {"price_usd": 1450.0, "name": "BlackRock Smaller Cos",
                   "currency": "GBp", "stale": False, "price_source": "live"})


def test_gbp_pence_holding_values_no_fx(client, monkeypatch):
    # UK trust quoted in pence: 200 sh bought at £14; live quote 1450p (£14.50).
    _patch_gbp_quote(monkeypatch)
    add_holding(client, "BRSC.L", shares=200, price=14.0)
    h = _envelope(client.get("/api/portfolio"))["data"]["holdings"][0]
    assert h["quote_currency"] == "GBp"
    assert h["cost_gbp"] == 2800.0
    assert h["current_value_gbp"] == 2900.0      # 200 * 1450p / 100, NOT via FX
    assert h["price_gain_gbp"] == 100.0
    assert h["projected_annual_income_gbp"] == 60.0  # 30p * 200 / 100


def test_pence_purchase_via_api(client):
    # A purchase priced in pence (GBp) is accepted and costed as ÷100, no FX.
    hid = client.post("/api/holdings", json={"ticker": "BRSC.L"}).get_json()["data"]["id"]
    pr = client.post(f"/api/holdings/{hid}/purchases",
                     json={"shares": 2400, "price_per_share": 268.95,
                           "price_currency": "GBp"})
    assert pr.status_code == 201
    assert pr.get_json()["data"]["price_currency"] == "GBp"
    h = _envelope(client.get("/api/portfolio"))["data"]["holdings"][0]
    assert h["cost_gbp"] == 6454.8  # 2400 * 268.95 / 100


def test_invalid_purchase_currency_rejected(client):
    hid = client.post("/api/holdings", json={"ticker": "MAIN"}).get_json()["data"]["id"]
    bad = client.post(f"/api/holdings/{hid}/purchases",
                      json={"shares": 1, "price_per_share": 1, "price_currency": "EUR"})
    assert bad.status_code == 400


def test_sale_records_realised_gain_and_reduces_shares(client):
    hid = client.post("/api/holdings", json={
        "ticker": "MAIN", "shares": 200, "price_per_share": 15,
        "price_currency": "GBP"}).get_json()["data"]["id"]
    r = client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 100, "price_per_share": 25, "price_currency": "GBP",
        "sale_date": "2026-03-01"})
    assert r.status_code == 201
    data = _envelope(client.get("/api/portfolio"))["data"]
    h = data["holdings"][0]
    assert h["shares"] == 100                     # 200 bought - 100 sold
    assert h["realised_gain_gbp"] == 1000.0       # 2500 - avg£15*100
    assert "tax_years" in data
    assert data["summary"]["realised_gain_gbp"] == 1000.0


def test_sale_validation_and_csv(client):
    hid = client.post("/api/holdings", json={
        "ticker": "O", "shares": 50, "price_per_share": 10,
        "price_currency": "GBP"}).get_json()["data"]["id"]
    assert client.post(f"/api/holdings/{hid}/sales",
                       json={"shares": -1, "price_per_share": 1}).status_code == 400
    assert client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 10, "price_per_share": 20, "price_currency": "GBP",
        "sale_date": "2026-03-01"}).status_code == 201
    csv = client.get("/api/export/sales.csv")
    assert csv.status_code == 200 and b"O," in csv.data


def test_portfolio_snapshot_and_sector(client):
    add_holding(client, "MAIN")
    data = _envelope(client.get("/api/portfolio"))["data"]
    assert "sector_allocation" in data
    assert "concentration_warnings" in data["summary"]
    # loading the portfolio records a daily snapshot
    snaps = _envelope(client.get("/api/snapshots"))["data"]
    assert len(snaps) == 1 and "total_value_gbp" in snaps[0]


def test_edit_purchase_invalid_numeric_is_400(client):
    r = add_holding(client, "O", shares=10, price=5.0)
    hid = r.get_json()["data"]["id"]
    pid = client.get(f"/api/holdings/{hid}").get_json()["data"]["purchases"][0]["id"]
    assert client.put(f"/api/purchases/{pid}", json={"shares": "abc"}).status_code == 400
    assert client.put(f"/api/purchases/{pid}", json={"price_per_share": -5}).status_code == 400
    assert client.put(f"/api/purchases/{pid}", json={"fees": "x"}).status_code == 400


def test_opening_tranche_bad_price_no_orphan(client):
    r = client.post("/api/holdings", json={"ticker": "XYZ", "shares": 10,
                                           "price_per_share": -2})
    assert r.status_code == 400
    tickers = [h["ticker"] for h in client.get("/api/holdings").get_json()["data"]]
    assert "XYZ" not in tickers  # no orphan holding left behind


def test_dividend_history_bad_holding_id_is_400(client):
    assert client.get("/api/dividends/history?holding_id=abc").status_code == 400


def test_mark_received_hides_from_calendar(client):
    today = datetime.now(timezone.utc).date()
    hid = client.post("/api/holdings", json={"ticker": "ARCC"}).get_json()["data"]["id"]
    ex = (today - timedelta(days=1)).isoformat()
    pay = (today + timedelta(days=14)).isoformat()
    client.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": ex, "pay_date": pay, "amount_per_share": 0.48,
        "status": "announced"})
    before = [r for r in _envelope(client.get("/api/dividends/calendar"))["data"]
              if r["ticker"] == "ARCC"]
    assert len(before) == 1 and before[0]["awaiting_payment"] is True
    # Record the payment as received for the same ex-date...
    client.post(f"/api/holdings/{hid}/dividends", json={
        "ex_date": ex, "pay_date": pay, "amount_received_gbp": 40.0,
        "shares_at_record": 100, "status": "received"})
    # ...and it drops off the upcoming calendar.
    after = [r for r in _envelope(client.get("/api/dividends/calendar"))["data"]
             if r["ticker"] == "ARCC"]
    assert after == []


def test_ticker_correction_updates_currency(client, monkeypatch):
    # Mis-entered as a bare symbol (defaults to USD), then corrected to the LSE
    # listing — currency must flip to GBp and the old symbol must be gone.
    add_holding(client, "BRSC", shares=100, price=10.0)
    hid = client.get("/api/holdings").get_json()["data"][0]["id"]
    _patch_gbp_quote(monkeypatch)
    r = client.put(f"/api/holdings/{hid}", json={"ticker": "BRSC.L"})
    assert r.status_code == 200
    updated = r.get_json()["data"]
    assert updated["ticker"] == "BRSC.L"
    assert updated["currency"] == "GBp"
    tickers = [h["ticker"] for h in client.get("/api/holdings").get_json()["data"]]
    assert tickers == ["BRSC.L"]


def test_book_crud_and_filtering(client):
    r_sw = add_holding(client, "NVDA", shares=10, price=100.0,
                       book="swing", purchase_date="2026-05-01")
    r_dv = add_holding(client, "MAIN", shares=50, price=20.0,
                       purchase_date="2026-05-01")
    assert r_sw.status_code == 201 and r_sw.get_json()["data"]["book"] == "swing"
    assert r_dv.status_code == 201 and r_dv.get_json()["data"]["book"] == "dividend"

    bad = add_holding(client, "BAD", book="options")
    assert bad.status_code == 400

    # Edit book
    hid_sw = r_sw.get_json()["data"]["id"]
    assert client.put(f"/api/holdings/{hid_sw}", json={"book": "nope"}).status_code == 400
    assert client.put(f"/api/holdings/{hid_sw}", json={"book": "dividend"}).status_code == 200
    assert client.put(f"/api/holdings/{hid_sw}", json={"book": "swing"}).status_code == 200

    sw_pf = _envelope(client.get("/api/portfolio?book=swing"))["data"]
    dv_pf = _envelope(client.get("/api/portfolio?book=dividend"))["data"]
    assert [h["ticker"] for h in sw_pf["holdings"]] == ["NVDA"]
    assert [h["ticker"] for h in dv_pf["holdings"]] == ["MAIN"]
    assert sw_pf["book_counts"] == {"swing": 1, "dividend": 1}
    assert client.get("/api/portfolio?book=bad").status_code == 400


def test_swing_load_does_not_overwrite_snapshot(client):
    add_holding(client, "NVDA", shares=10, price=100.0, book="swing")
    add_holding(client, "MAIN", shares=10, price=20.0, book="dividend")

    # Loading swing alone does not create a snapshot.
    client.get("/api/portfolio?book=swing")
    assert client.get("/api/snapshots?days=0").get_json()["data"] == []

    # Loading dividend book records the dividend snapshot (value of MAIN = 10 * 50 * 0.8 = 400)
    # without polluting the combined 'all' book series.
    client.get("/api/portfolio?book=dividend")
    snaps = client.get("/api/snapshots?days=0&book=dividend").get_json()["data"]
    assert len(snaps) == 1
    assert snaps[0]["total_value_gbp"] == 400.0
    assert client.get("/api/snapshots?days=0&book=all").get_json()["data"] == []


def test_calendar_and_news_respect_book_filter(client):
    today = datetime.now(timezone.utc).date()
    h_sw = add_holding(client, "NVDA", shares=10, price=100.0, book="swing",
                       purchase_date="2026-01-01").get_json()["data"]["id"]
    h_dv = add_holding(client, "ARCC", shares=50, price=15.0, book="dividend",
                       purchase_date="2026-01-01").get_json()["data"]["id"]
    ex = (today + timedelta(days=5)).isoformat()
    pay = (today + timedelta(days=20)).isoformat()
    client.post(f"/api/holdings/{h_sw}/dividends", json={
        "ex_date": ex, "pay_date": pay, "amount_per_share": 0.1, "status": "announced"})
    client.post(f"/api/holdings/{h_dv}/dividends", json={
        "ex_date": ex, "pay_date": pay, "amount_per_share": 0.5, "status": "announced"})

    cal_div = _envelope(client.get("/api/dividends/calendar?book=dividend"))["data"]
    assert [r["ticker"] for r in cal_div] == ["ARCC"]
    cal_sw = _envelope(client.get("/api/dividends/calendar?book=swing"))["data"]
    assert [r["ticker"] for r in cal_sw] == ["NVDA"]


def test_realised_endpoint_filtering_and_validation(client):
    today = datetime.now(timezone.utc).date()
    recent_buy = (today - timedelta(days=20)).isoformat()
    recent_sell = (today - timedelta(days=5)).isoformat()
    old_buy = (today - timedelta(days=200)).isoformat()
    old_sell = (today - timedelta(days=150)).isoformat()

    h_sw = add_holding(client, "NVDA", shares=10, price=100.0, book="swing",
                       purchase_date=recent_buy).get_json()["data"]["id"]
    client.post(f"/api/holdings/{h_sw}/sales", json={
        "shares": 10, "price_per_share": 130.0, "price_currency": "GBP",
        "sale_date": recent_sell})

    h_dv = add_holding(client, "MAIN", shares=20, price=10.0, book="dividend",
                       purchase_date=old_buy).get_json()["data"]["id"]
    client.post(f"/api/holdings/{h_dv}/sales", json={
        "shares": 10, "price_per_share": 15.0, "price_currency": "GBP",
        "sale_date": old_sell})
    client.post(f"/api/holdings/{h_dv}/dividends", json={
        "status": "received", "amount_received_gbp": 25.0,
        "pay_date": recent_sell})

    all_res = _envelope(client.get("/api/realised?book=all&timeframe=all"))["data"]
    assert all_res["summary"]["closed_trades_count"] == 2
    assert all_res["summary"]["dividends_count"] == 1
    assert all_res["summary"]["realised_stock_gain_gbp"] == 350.0  # 300 + 50
    assert all_res["summary"]["realised_dividends_gbp"] == 25.0
    assert all_res["summary"]["total_realised_gbp"] == 375.0
    assert len(all_res["received_dividends"]) == 1
    assert all_res["received_dividends"][0]["ticker"] == "MAIN"
    assert all_res["received_dividends"][0]["amount_gbp"] == 25.0
    by_tick = {r["ticker"]: r for r in all_res["by_ticker"]}
    assert by_tick["NVDA"]["total_realised_gbp"] == 300.0
    assert by_tick["MAIN"]["total_realised_gbp"] == 75.0

    sw_30d = _envelope(client.get("/api/realised?book=swing&timeframe=30d"))["data"]
    assert sw_30d["summary"]["closed_trades_count"] == 1
    assert sw_30d["summary"]["realised_stock_gain_gbp"] == 300.0
    assert sw_30d["closed_trades"][0]["ticker"] == "NVDA"
    assert sw_30d["closed_trades"][0]["holding_days"] == 15

    assert client.get("/api/realised?book=invalid").status_code == 400
    assert client.get("/api/realised?timeframe=10y").status_code == 400

    # Expanded timeframes & period/monthly/yearly breakdowns
    assert len(all_res["periods"]) == 6
    assert [p["key"] for p in all_res["periods"]] == [
        "this_month", "last_30d", "this_year", "tax_year", "last_12m", "all_time",
    ]
    assert len(all_res["by_month"]) >= 1
    assert len(all_res["by_year"]) >= 1
    for tf in ("month", "ytd", "1y"):
        tf_res = _envelope(client.get(f"/api/realised?book=all&timeframe={tf}"))
        assert tf_res["data"]["timeframe"] == tf
        assert len(tf_res["data"]["periods"]) == 6


def test_delete_or_shrink_purchase_blocked_when_sale_depends_on_it(client):
    hid = add_holding(client, "IMB.L", shares=100, price=24.59,
                      purchase_date="2026-01-10").get_json()["data"]["id"]
    pid = client.get(f"/api/holdings/{hid}").get_json()["data"]["purchases"][0]["id"]
    sr = client.post(f"/api/holdings/{hid}/sales", json={
        "shares": 60, "price_per_share": 35.75, "price_currency": "GBP",
        "sale_date": "2026-02-01"})
    assert sr.status_code == 201
    sid = sr.get_json()["data"]["id"]

    # Deleting or shrinking the backing purchase below 60 shares is blocked.
    del_bad = client.delete(f"/api/purchases/{pid}")
    assert del_bad.status_code == 400
    assert "sale" in del_bad.get_json()["error"].lower()

    put_bad = client.put(f"/api/purchases/{pid}", json={"shares": 50})
    assert put_bad.status_code == 400

    # Shrinking to >= 60 is allowed.
    assert client.put(f"/api/purchases/{pid}", json={"shares": 60}).status_code == 200

    # After deleting the sale, the purchase can be deleted.
    assert client.delete(f"/api/sales/{sid}").status_code == 200
    assert client.delete(f"/api/purchases/{pid}").status_code == 200


def test_export_holdings_csv_includes_book_and_legacy_restore(client):
    add_holding(client, "NVDA", book="swing")
    add_holding(client, "MAIN", book="dividend")
    csv_all = client.get("/api/export/holdings.csv").get_data(as_text=True)
    assert "book" in csv_all.splitlines()[0]
    assert "NVDA" in csv_all and "MAIN" in csv_all
    csv_sw = client.get("/api/export/holdings.csv?book=swing").get_data(as_text=True)
    assert "NVDA" in csv_sw and "MAIN" not in csv_sw

    # Restoring a legacy backup without `book` defaults rows to 'dividend'.
    legacy_backup = {
        "version": 1,
        "tables": {
            "holdings": [{
                "id": 1, "ticker": "ARCC", "currency": "USD",
                "account_type": "GIA", "alert_threshold_pct": 5.0,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }],
            "purchases": [], "sales": [], "dividends": [],
        },
    }
    assert client.post("/api/restore", json=legacy_backup).status_code == 200
    restored = client.get("/api/holdings").get_json()["data"]
    assert len(restored) == 1 and restored[0]["book"] == "dividend"


def test_index_shell_tabs_and_csp_safety(client):
    html = client.get("/").get_data(as_text=True)
    assert "Short-Term / Swing" in html
    assert "Dividends" in html
    assert "Money Made" in html
    assert 'id="tab-income"' in html
    assert 'id="income-periods-table"' in html
    assert 'id="income-breakdown-table"' in html
    assert 'data-tf="month"' in html
    assert 'data-tf="ytd"' in html
    assert 'data-tf="1y"' in html
    assert 'id="realised-chart"' in html
    assert 'id="income-by-ticker-table"' in html
    assert 'id="closed-trades-table"' in html
    assert 'id="received-dividends-table"' in html
    assert "onclick=" not in html
    assert "style=" not in html
