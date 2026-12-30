"""Regression tests for VCAP-01, VCAP-02, and VCAP-03."""
from app.repository import (
    create_dividend,
    create_holding,
    create_purchase,
    create_sale,
    insert_dividend_if_new,
    insert_purchase_if_new,
    list_dividends,
    list_purchases,
    list_snapshots,
    upsert_snapshot,
)


def test_vcap01_manual_rows_adopted_on_t212_sync(app):
    with app.app_context():
        hid = create_holding(ticker="BARC.L", name="Barclays", currency="GBp", account_type="GIA", book="dividend")
        create_purchase(holding_id=hid, shares=100, price_per_share=200, price_currency="GBp", purchase_date="2026-10-01")
        create_dividend(holding_id=hid, pay_date="2026-10-15", amount_received_gbp=20.0, status="received")

        assert insert_purchase_if_new(
            holding_id=hid, shares=100, price_per_share=2.0, price_currency="GBP",
            purchase_date="2026-10-01", external_id="t212-ord-1",
        ) is None
        assert insert_dividend_if_new(
            holding_id=hid, pay_date="2026-10-15", amount_received_gbp=20.0,
            status="received", external_id="t212-div-1",
        ) is None

        purchases = list_purchases(holding_id=hid)
        divs = list_dividends(holding_id=hid)
        assert len(purchases) == 1 and purchases[0]["external_id"] == "t212-ord-1"
        assert len(divs) == 1 and divs[0]["external_id"] == "t212-div-1"


def test_vcap02_tax_years_include_swing_book(client, app, monkeypatch):
    with app.app_context():
        hid = create_holding(ticker="SWG.L", name="Swing", currency="GBP", account_type="GIA", book="swing")
        create_purchase(holding_id=hid, shares=100, price_per_share=10.0, price_currency="GBP", purchase_date="2026-06-01")
        create_sale(holding_id=hid, shares=100, price_per_share=25.0, price_currency="GBP", sale_date="2026-07-01")

    from app.services import dashboard
    monkeypatch.setattr(dashboard.price_service, "get_market_map", lambda *_a, **_k: {})
    monkeypatch.setattr(dashboard.fx_service, "get_fx", lambda: {"gbp_per_usd": 0.8, "stale": False})

    r = client.get("/api/portfolio?book=dividend")
    assert r.status_code == 200
    ty = r.get_json()["data"]["tax_years"]
    total_gain = sum(row.get("realised_gain_gbp", 0) for row in ty)
    assert total_gain == 1500.0


def test_vcap03_snapshots_isolated_by_book(app):
    with app.app_context():
        upsert_snapshot(date="2026-12-25", book="dividend", total_value_gbp=400, total_cost_gbp=350, price_gain_gbp=50, total_return_gbp=60, income_all_time_gbp=10)
        upsert_snapshot(date="2026-12-25", book="all", total_value_gbp=4400, total_cost_gbp=3350, price_gain_gbp=1050, total_return_gbp=1060, income_all_time_gbp=10)
        div_snaps = list_snapshots(book="dividend")
        all_snaps = list_snapshots(book="all")
        assert len(div_snaps) == 1 and div_snaps[0]["total_value_gbp"] == 400
        assert len(all_snaps) == 1 and all_snaps[0]["total_value_gbp"] == 4400
