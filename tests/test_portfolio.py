"""Unit tests for the pure calculation engine (app/core/portfolio.py).

Pure stdlib — runnable without Flask/yfinance:
    python3 tests/test_portfolio.py
    (also collected by pytest)
"""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.portfolio import (  # noqa: E402
    _tax_year_rows,
    alert_state,
    compute_holding,
    compute_portfolio,
    compute_realised_series,
    gbp_conversion_factor,
    position_open_date,
    purchase_cost_gbp,
    sale_proceeds_gbp,
    section104_pool,
    tax_year_label,
    tax_year_start,
    upcoming_dividend_view,
    xirr,
)

SETTINGS = {"benchmark_mortgage": "5.0", "benchmark_isa": "3.6"}
BENCH = {"mortgage_pct": 5.0, "isa_pct": 3.6}


def holding(**kw):
    base = dict(id=1, ticker="MAIN", name="Main Street", account_type="GIA",
                currency="USD", target_price=None, stop_loss=None,
                alert_threshold_pct=5.0)
    base.update(kw)
    return base


class TestCostBasis(unittest.TestCase):
    def test_gbp_purchase_includes_fees(self):
        cost, approx = purchase_cost_gbp(
            {"shares": 100, "price_per_share": 20, "price_currency": "GBP", "fees": 10},
            fx_gbp_per_usd=0.8)
        self.assertAlmostEqual(cost, 2010.0)
        self.assertFalse(approx)

    def test_usd_purchase_with_rate_not_approximate(self):
        cost, approx = purchase_cost_gbp(
            {"shares": 10, "price_per_share": 30, "price_currency": "USD",
             "fx_rate": 0.78, "fees": 5}, fx_gbp_per_usd=0.8)
        self.assertAlmostEqual(cost, 10 * 30 * 0.78 + 5)  # 239.0
        self.assertFalse(approx)

    def test_usd_purchase_without_rate_uses_current_and_flags(self):
        cost, approx = purchase_cost_gbp(
            {"shares": 10, "price_per_share": 30, "price_currency": "USD"},
            fx_gbp_per_usd=0.8)
        self.assertAlmostEqual(cost, 10 * 30 * 0.8)  # 240.0
        self.assertTrue(approx)

    def test_pence_purchase_divides_by_100_no_fx(self):
        # UK buy quoted in pence: 2400 sh @ 268.95p = £6454.80 (no FX applied).
        cost, approx = purchase_cost_gbp(
            {"shares": 2400, "price_per_share": 268.95, "price_currency": "GBp"},
            fx_gbp_per_usd=0.8)
        self.assertAlmostEqual(cost, 2400 * 268.95 / 100)  # 6454.80
        self.assertFalse(approx)

    def test_pence_gbx_alias_and_case_sensitivity(self):
        # 'GBX' is treated as pence too...
        gbx, _ = purchase_cost_gbp(
            {"shares": 100, "price_per_share": 500, "price_currency": "GBX"}, 0.8)
        self.assertAlmostEqual(gbx, 100 * 500 / 100)  # 500.0
        # ...but 'GBP' (pounds, all-caps) is NOT divided by 100.
        gbp, _ = purchase_cost_gbp(
            {"shares": 100, "price_per_share": 5, "price_currency": "GBP"}, 0.8)
        self.assertAlmostEqual(gbp, 500.0)


class TestAlertState(unittest.TestCase):
    def test_states(self):
        self.assertEqual(alert_state(50, 60, 40, 5), "none")
        self.assertEqual(alert_state(58, 60, 40, 5), "approaching_target")  # >=57
        self.assertEqual(alert_state(61, 60, 40, 5), "target_hit")
        self.assertEqual(alert_state(41, 60, 40, 5), "approaching_stop")    # <=42
        self.assertEqual(alert_state(39, 60, 40, 5), "stop_breached")
        self.assertEqual(alert_state(None, 60, 40, 5), "none")

    def test_breach_priority(self):
        # Degenerate overlapping bands: a breach must win over "approaching".
        self.assertEqual(alert_state(40, 41, 40, 10), "stop_breached")


class TestComputeHolding(unittest.TestCase):
    def _market(self, **kw):
        base = dict(price_usd=50.0, name="Main Street",
                    annual_dividend_usd=4.0, annual_dividend_source="info",
                    price_source="live", stale=False)
        base.update(kw)
        return base

    def test_full_holding(self):
        h = holding(target_price=60, stop_loss=40)
        purchases = [{"shares": 100, "price_per_share": 20,
                      "price_currency": "GBP", "fees": 0}]
        dividends = [{"status": "received", "amount_received_gbp": 80.0,
                      "pay_date": "2026-06-10"}]
        c = compute_holding(h, purchases, dividends, self._market(), 0.8, BENCH)

        self.assertAlmostEqual(c["cost_gbp"], 2000.0)
        self.assertAlmostEqual(c["avg_cost_gbp_per_share"], 20.0)
        self.assertAlmostEqual(c["current_value_gbp"], 4000.0)   # 100*50*0.8
        self.assertAlmostEqual(c["price_gain_gbp"], 2000.0)
        self.assertAlmostEqual(c["price_gain_pct"], 100.0)
        self.assertAlmostEqual(c["dividends_received_gbp"], 80.0)
        self.assertAlmostEqual(c["total_return_gbp"], 2080.0)
        self.assertAlmostEqual(c["total_return_pct"], 104.0)
        self.assertAlmostEqual(c["projected_gross_income_gbp"], 320.0)  # 4*100*0.8
        self.assertAlmostEqual(c["projected_annual_income_gbp"], 272.0)  # less 15% US tax
        self.assertAlmostEqual(c["yield_on_cost_pct"], 13.6)
        self.assertAlmostEqual(c["yield_on_value_pct"], 6.8)
        self.assertTrue(c["beats_mortgage"])
        self.assertTrue(c["beats_isa"])
        self.assertEqual(c["alert_state"], "none")

    def test_missing_price_keeps_dividends(self):
        h = holding()
        purchases = [{"shares": 100, "price_per_share": 20, "price_currency": "GBP"}]
        dividends = [{"status": "received", "amount_received_gbp": 80.0}]
        c = compute_holding(h, purchases, dividends, self._market(price_usd=None),
                            0.8, BENCH)
        self.assertIsNone(c["current_value_gbp"])
        self.assertIsNone(c["price_gain_gbp"])
        self.assertAlmostEqual(c["total_return_gbp"], 80.0)
        self.assertAlmostEqual(c["dividends_received_gbp"], 80.0)

    def test_no_purchases_no_crash(self):
        c = compute_holding(holding(), [], [], self._market(), 0.8, BENCH)
        self.assertAlmostEqual(c["cost_gbp"], 0.0)
        self.assertIsNone(c["avg_cost_gbp_per_share"])
        self.assertIsNone(c["yield_on_cost_pct"])
        self.assertFalse(c["beats_mortgage"])

    def test_estimated_received_from_per_share(self):
        # No explicit GBP amount → estimate from $/share * shares * fx.
        h = holding()
        purchases = [{"shares": 100, "price_per_share": 20, "price_currency": "GBP"}]
        dividends = [{"status": "received", "amount_per_share": 1.0,
                      "shares_at_record": 100}]
        c = compute_holding(h, purchases, dividends, self._market(), 0.8, BENCH)
        self.assertAlmostEqual(c["dividends_received_gbp"], 68.0)  # 1*100*0.8 less 15%


class TestComputePortfolio(unittest.TestCase):
    def test_allocation_and_income_windows(self):
        holdings = [
            holding(id=1, ticker="MAIN"),
            holding(id=2, ticker="ARCC", name="Ares"),
        ]
        purchases = {
            1: [{"shares": 100, "price_per_share": 20, "price_currency": "GBP"}],
            2: [{"shares": 50, "price_per_share": 10, "price_currency": "GBP"}],
        }
        dividends = {
            1: [
                {"status": "received", "amount_received_gbp": 50.0, "pay_date": "2026-06-10"},
                {"status": "received", "amount_received_gbp": 40.0, "pay_date": "2026-01-15"},
                {"status": "received", "amount_received_gbp": 30.0, "pay_date": "2024-01-15"},
            ],
            2: [],
        }
        market = {
            "MAIN": {"price_usd": 50.0, "annual_dividend_usd": 4.0, "stale": False},
            "ARCC": {"price_usd": 20.0, "annual_dividend_usd": 2.0, "stale": True},
        }
        fx = {"gbp_per_usd": 0.8, "stale": False}
        result = compute_portfolio(holdings, purchases, dividends, market, fx,
                                   SETTINGS, today=date(2026, 6, 20))

        s = result["summary"]
        # MAIN value 4000, ARCC value 50*20*0.8=800 → total 4800
        self.assertAlmostEqual(s["total_value_gbp"], 4800.0)
        self.assertAlmostEqual(s["total_cost_gbp"], 2500.0)  # 2000 + 500
        self.assertAlmostEqual(s["price_gain_gbp"], 2300.0)
        self.assertAlmostEqual(s["dividends_received_gbp_all_time"], 120.0)
        self.assertAlmostEqual(s["total_return_gbp"], 2420.0)

        # Income windows relative to 2026-06-20
        self.assertAlmostEqual(s["income_30d_gbp"], 50.0)
        self.assertAlmostEqual(s["income_12m_gbp"], 90.0)
        self.assertAlmostEqual(s["income_all_time_gbp"], 120.0)

        # Projected income: MAIN 4*100*0.8=320 + ARCC 2*50*0.8=80 = 400, less 15%
        self.assertAlmostEqual(s["projected_gross_income_gbp"], 400.0)
        self.assertAlmostEqual(s["projected_withheld_gbp"], 60.0)
        self.assertAlmostEqual(s["projected_annual_income_gbp"], 340.0)
        self.assertAlmostEqual(s["blended_yield_on_cost_pct"], 13.6)  # 340/2500

        # Allocation
        alloc = {h["ticker"]: h["allocation_pct"] for h in result["holdings"]}
        self.assertAlmostEqual(alloc["MAIN"], round(4000 / 4800 * 100, 2))
        self.assertAlmostEqual(alloc["ARCC"], round(800 / 4800 * 100, 2))
        self.assertTrue(s["prices_stale"])  # ARCC stale

    def test_empty_portfolio(self):
        result = compute_portfolio([], {}, {}, {}, {"gbp_per_usd": 0.8}, SETTINGS)
        self.assertEqual(result["holdings"], [])
        self.assertAlmostEqual(result["summary"]["total_value_gbp"], 0.0)
        self.assertIsNone(result["summary"]["blended_yield_on_cost_pct"])


class TestReviewRegressions(unittest.TestCase):
    """Regressions for issues found by the adversarial review."""

    def test_explicit_zero_threshold_disables_approaching_band(self):
        h = holding(target_price=60, stop_loss=40, alert_threshold_pct=0)
        market = {"price_usd": 58.0, "annual_dividend_usd": None}
        c = compute_holding(h, [], [], market, 0.8, BENCH)
        # With a 0% band, 58 is NOT "approaching" 60.
        self.assertEqual(c["alert_state"], "none")
        self.assertEqual(c["alert_threshold_pct"], 0)

    def test_future_received_dividend_excluded(self):
        h = holding()
        purchases = [{"shares": 100, "price_per_share": 20, "price_currency": "GBP"}]
        dividends = [
            {"status": "received", "amount_received_gbp": 50.0, "pay_date": "2026-06-10"},
            {"status": "received", "amount_received_gbp": 100.0, "pay_date": "2027-01-15"},
        ]
        market = {"price_usd": 50.0, "annual_dividend_usd": 4.0}
        c = compute_holding(h, purchases, dividends, market, 0.8, BENCH,
                            today=date(2026, 6, 20))
        self.assertAlmostEqual(c["dividends_received_gbp"], 50.0)  # future excluded

    def test_total_return_composition_with_unpriced(self):
        # total_return = unrealised (priced) + realised (all) + dividends (all),
        # measured over capital invested (all). Only the unrealised part is
        # limited to priced holdings.
        holdings = [holding(id=1, ticker="MAIN"), holding(id=2, ticker="ARCC")]
        purchases = {
            1: [{"shares": 100, "price_per_share": 10, "price_currency": "GBP"}],
            2: [{"shares": 50, "price_per_share": 10, "price_currency": "GBP"}],
        }
        dividends = {
            1: [{"status": "received", "amount_received_gbp": 50.0,
                 "pay_date": "2026-06-10"}],
            2: [{"status": "received", "amount_received_gbp": 30.0,
                 "pay_date": "2026-06-10"}],  # unpriced holding
        }
        market = {
            "MAIN": {"price_usd": 11.0, "currency": "GBP", "stale": False},
            "ARCC": {"price_usd": None, "currency": "USD", "stale": True},
        }
        s = compute_portfolio(holdings, purchases, dividends, market,
                              {"gbp_per_usd": 0.8, "stale": False}, SETTINGS,
                              today=date(2026, 6, 20))["summary"]
        self.assertAlmostEqual(s["price_gain_gbp"], 100.0)      # MAIN 1100-1000
        self.assertAlmostEqual(s["total_return_gbp"], 180.0)    # 100 + 0 + 80 divs
        self.assertAlmostEqual(s["total_invested_gbp"], 1500.0)  # 1000 + 500
        self.assertAlmostEqual(s["total_return_pct"], 12.0)     # 180 / 1500
        self.assertAlmostEqual(s["dividends_received_gbp_all_time"], 80.0)

    def test_unpriced_holding_does_not_fabricate_loss(self):
        holdings = [holding(id=1, ticker="MAIN"), holding(id=2, ticker="ARCC")]
        purchases = {
            1: [{"shares": 100, "price_per_share": 20, "price_currency": "GBP"}],
            2: [{"shares": 50, "price_per_share": 10, "price_currency": "GBP"}],
        }
        market = {
            "MAIN": {"price_usd": 50.0, "annual_dividend_usd": 4.0, "stale": False},
            "ARCC": {"price_usd": None, "annual_dividend_usd": 2.0, "stale": True},
        }
        result = compute_portfolio(holdings, purchases, {}, market,
                                   {"gbp_per_usd": 0.8, "stale": False}, SETTINGS,
                                   today=date(2026, 6, 20))
        s = result["summary"]
        self.assertAlmostEqual(s["total_value_gbp"], 4000.0)   # only MAIN
        self.assertAlmostEqual(s["total_cost_gbp"], 2500.0)    # both (display)
        # Price gain compares value to the PRICED cost (2000), not all cost.
        self.assertAlmostEqual(s["price_gain_gbp"], 2000.0)    # NOT a fake loss
        self.assertAlmostEqual(s["price_gain_pct"], 100.0)
        self.assertTrue(s["values_incomplete"])
        self.assertEqual(s["unpriced_tickers"], ["ARCC"])
        alloc = {h["ticker"]: h["allocation_pct"] for h in result["holdings"]}
        self.assertAlmostEqual(alloc["MAIN"], 100.0)
        self.assertIsNone(alloc["ARCC"])


class TestCurrencyConversion(unittest.TestCase):
    def test_gbp_conversion_factor(self):
        # USD converts via the FX rate.
        self.assertAlmostEqual(gbp_conversion_factor("USD", 0.8), 0.8)
        # GBP is already sterling — no FX.
        self.assertAlmostEqual(gbp_conversion_factor("GBP", 0.8), 1.0)
        # Pence -> pounds is ÷100, and NEVER FX-adjusted. Case-sensitive: the
        # lowercase 'p' is what distinguishes pence ("GBp") from pounds ("GBP").
        self.assertAlmostEqual(gbp_conversion_factor("GBp", 0.8), 0.01)
        self.assertAlmostEqual(gbp_conversion_factor("GBX", 0.8), 0.01)
        # A missing currency means USD; any other currency needs its own rate and
        # is never converted at the dollar rate.
        self.assertAlmostEqual(gbp_conversion_factor(None, 0.8), 0.8)
        self.assertAlmostEqual(gbp_conversion_factor("EUR", 0.8, {"EUR": 0.87}), 0.87)
        self.assertIsNone(gbp_conversion_factor("EUR", 0.8))


class TestUKPenceStock(unittest.TestCase):
    """BRSC.L-style holding: quoted in GBp (pence), bought in GBP."""

    def test_value_and_income_use_pence_not_fx(self):
        # 200 shares bought at £14.00; live quote 1450p (= £14.50).
        h = holding(id=1, ticker="BRSC.L", currency="GBp")
        purchases = [{"shares": 200, "price_per_share": 14.0,
                      "price_currency": "GBP"}]
        # annual dividend 30p/share; a wrong USD path would multiply by 0.8.
        market = {"price_usd": 1450.0, "currency": "GBp",
                  "annual_dividend_usd": 30.0, "stale": False}
        c = compute_holding(h, purchases, [], market, 0.8, BENCH,
                            today=date(2026, 6, 20))

        self.assertEqual(c["quote_currency"], "GBp")
        self.assertAlmostEqual(c["cost_gbp"], 2800.0)          # 200 * £14
        self.assertAlmostEqual(c["current_value_gbp"], 2900.0)  # 200 * 1450p /100
        self.assertAlmostEqual(c["price_gain_gbp"], 100.0)      # NOT ~£184k via FX
        # Projected income: 30p * 200 / 100 = £60 (no FX applied).
        self.assertAlmostEqual(c["projected_annual_income_gbp"], 60.0)
        self.assertAlmostEqual(c["yield_on_cost_pct"], 2.14)  # 60/2800*100, 2dp

    def test_live_quote_currency_overrides_stale_stored_currency(self):
        # Stored currency wrongly says USD (e.g. legacy row); the live quote
        # says GBp and must win so the value is not FX-mangled.
        h = holding(id=1, ticker="BRSC.L", currency="USD")
        purchases = [{"shares": 100, "price_per_share": 10.0,
                      "price_currency": "GBP"}]
        market = {"price_usd": 500.0, "currency": "GBp", "stale": False}
        c = compute_holding(h, purchases, [], market, 0.8, BENCH,
                            today=date(2026, 6, 20))
        self.assertEqual(c["quote_currency"], "GBp")
        self.assertAlmostEqual(c["current_value_gbp"], 500.0)  # 100 * 500p /100

    def test_received_dividend_in_pence(self):
        h = holding(id=1, ticker="BRSC.L", currency="GBp")
        purchases = [{"shares": 200, "price_per_share": 14.0,
                      "price_currency": "GBP"}]
        dividends = [{"status": "received", "amount_per_share": 30.0,
                      "currency": "GBp", "shares_at_record": 200,
                      "pay_date": "2026-06-10"}]
        market = {"price_usd": 1450.0, "currency": "GBp", "stale": False}
        c = compute_holding(h, purchases, dividends, market, 0.8, BENCH,
                            today=date(2026, 6, 20))
        self.assertAlmostEqual(c["dividends_received_gbp"], 60.0)  # 30p*200/100

    def test_mixed_currency_portfolio_income_windows(self):
        # One USD stock + one GBp stock, both with a recent received dividend.
        holdings = [holding(id=1, ticker="MAIN", currency="USD"),
                    holding(id=2, ticker="BRSC.L", currency="GBp")]
        purchases = {
            1: [{"shares": 100, "price_per_share": 20, "price_currency": "GBP"}],
            2: [{"shares": 200, "price_per_share": 14, "price_currency": "GBP"}],
        }
        dividends = {
            1: [{"status": "received", "amount_per_share": 1.0, "currency": "USD",
                 "shares_at_record": 100, "pay_date": "2026-06-10"}],
            2: [{"status": "received", "amount_per_share": 30.0, "currency": "GBp",
                 "shares_at_record": 200, "pay_date": "2026-06-10"}],
        }
        market = {
            "MAIN": {"price_usd": 50.0, "currency": "USD", "stale": False},
            "BRSC.L": {"price_usd": 1450.0, "currency": "GBp", "stale": False},
        }
        result = compute_portfolio(holdings, purchases, dividends, market,
                                   {"gbp_per_usd": 0.8, "stale": False}, SETTINGS,
                                   today=date(2026, 6, 20))
        # USD: 1.0 * 100 * 0.8 = £80, £68 after US tax; GBp: 30p * 200 / 100 = £60.
        self.assertAlmostEqual(result["summary"]["income_30d_gbp"], 128.0)


class TestSection104Pool(unittest.TestCase):
    def test_partial_sale_realises_average_cost_gain(self):
        # Buy 100@£10 + 100@£20 -> 200 @ avg £15. Sell 100@£25 -> realise
        # 2500 - 15*100 = £1000; 100 shares remain at £1500 cost.
        purchases = [
            {"shares": 100, "price_per_share": 10, "price_currency": "GBP",
             "purchase_date": "2026-01-01"},
            {"shares": 100, "price_per_share": 20, "price_currency": "GBP",
             "purchase_date": "2026-02-01"}]
        sales = [{"shares": 100, "price_per_share": 25, "price_currency": "GBP",
                  "sale_date": "2026-03-01"}]
        pool = section104_pool(purchases, sales, 0.8)
        self.assertAlmostEqual(pool["shares"], 100)
        self.assertAlmostEqual(pool["cost_gbp"], 1500)
        self.assertAlmostEqual(pool["avg_cost_gbp_per_share"], 15.0)
        self.assertAlmostEqual(pool["realised_gain_gbp"], 1000.0)
        self.assertAlmostEqual(pool["invested_gbp"], 3000.0)

    def test_sale_fees_reduce_proceeds(self):
        proceeds, approx = sale_proceeds_gbp(
            {"shares": 10, "price_per_share": 20, "price_currency": "GBP",
             "fees": 5}, 0.8)
        self.assertAlmostEqual(proceeds, 195.0)  # 200 - 5 fees
        self.assertFalse(approx)

    def test_oversell_is_clamped_not_negative(self):
        purchases = [{"shares": 10, "price_per_share": 10, "price_currency": "GBP",
                      "purchase_date": "2026-01-01"}]
        sales = [{"shares": 50, "price_per_share": 20, "price_currency": "GBP",
                  "sale_date": "2026-02-01"}]
        pool = section104_pool(purchases, sales, 0.8)
        self.assertAlmostEqual(pool["shares"], 0)          # clamped
        self.assertAlmostEqual(pool["realised_gain_gbp"], 100.0)  # only 10 sold

    def test_compute_holding_with_disposal(self):
        h = holding(id=1, ticker="MAIN", currency="GBP")
        purchases = [{"shares": 200, "price_per_share": 15, "price_currency": "GBP",
                      "purchase_date": "2026-01-01"}]
        sales = [{"shares": 100, "price_per_share": 25, "price_currency": "GBP",
                  "sale_date": "2026-03-01"}]
        market = {"price_usd": 30.0, "currency": "GBP", "stale": False}
        c = compute_holding(h, purchases, [], market, 0.8, BENCH,
                            today=date(2026, 7, 1), sales=sales)
        self.assertAlmostEqual(c["shares"], 100)
        self.assertAlmostEqual(c["cost_gbp"], 1500)          # remaining pool
        self.assertAlmostEqual(c["realised_gain_gbp"], 1000)
        self.assertAlmostEqual(c["current_value_gbp"], 3000)  # 100 @ £30
        self.assertAlmostEqual(c["price_gain_gbp"], 1500)     # unrealised
        self.assertAlmostEqual(c["total_return_gbp"], 2500)   # 1500 + 1000 + 0


class TestXirr(unittest.TestCase):
    def test_doubling_over_one_year(self):
        r = xirr([(date(2025, 1, 1), -1000), (date(2026, 1, 1), 2000)])
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r, 100.0, places=1)

    def test_requires_sign_change(self):
        self.assertIsNone(xirr([(date(2025, 1, 1), -100),
                                (date(2026, 1, 1), -50)]))

    def test_too_few_flows(self):
        self.assertIsNone(xirr([(date(2025, 1, 1), -100)]))

    def test_short_span_returns_none(self):
        # A 1-day hold must not annualise to an absurd figure.
        self.assertIsNone(xirr([(date(2026, 7, 1), -1000),
                                (date(2026, 7, 2), 990)]))


class TestTaxYear(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(tax_year_start(date(2026, 4, 5)), 2025)  # before 6 Apr
        self.assertEqual(tax_year_start(date(2026, 4, 6)), 2026)  # on 6 Apr
        self.assertEqual(tax_year_label(2026), "2026/27")

    def test_rows_group_income_gains_and_allowances(self):
        received = [(date(2026, 6, 1), 700.0), (date(2025, 6, 1), 200.0)]
        realised = [{"date": "2026-05-01", "gain_gbp": 5000.0}]
        by = {r["tax_year"]: r for r in
              _tax_year_rows(received, realised, date(2026, 7, 1))}
        self.assertAlmostEqual(by["2026/27"]["dividend_income_gbp"], 700.0)
        self.assertAlmostEqual(by["2026/27"]["taxable_dividend_gbp"], 200.0)  # -£500
        self.assertAlmostEqual(by["2026/27"]["realised_gain_gbp"], 5000.0)
        self.assertAlmostEqual(by["2026/27"]["taxable_gain_gbp"], 2000.0)     # -£3000
        self.assertIn("2025/26", by)


class TestSectorConcentration(unittest.TestCase):
    def test_sector_allocation_and_warnings(self):
        holdings = [holding(id=1, ticker="A", sector="Financials"),
                    holding(id=2, ticker="B", sector="Financials"),
                    holding(id=3, ticker="C", sector="Tech")]
        purchases = {i: [{"shares": 1, "price_per_share": 1,
                          "price_currency": "GBP"}] for i in (1, 2, 3)}
        market = {
            "A": {"price_usd": 700, "currency": "GBP", "stale": False},
            "B": {"price_usd": 100, "currency": "GBP", "stale": False},
            "C": {"price_usd": 200, "currency": "GBP", "stale": False},
        }
        r = compute_portfolio(holdings, purchases, {}, market,
                              {"gbp_per_usd": 0.8, "stale": False}, SETTINGS,
                              today=date(2026, 7, 1))
        secs = {s["sector"]: s["pct"] for s in r["sector_allocation"]}
        self.assertAlmostEqual(secs["Financials"], 80.0)  # (700+100)/1000
        self.assertAlmostEqual(secs["Tech"], 20.0)
        types = {(w["type"], w["label"]) for w in r["summary"]["concentration_warnings"]}
        self.assertIn(("holding", "A"), types)          # 70% > 25%
        self.assertIn(("sector", "Financials"), types)  # 80% > 40%

    def test_unknown_sector_not_warned(self):
        holdings = [holding(id=1, ticker="A")]  # no sector
        purchases = {1: [{"shares": 1, "price_per_share": 1, "price_currency": "GBP"}]}
        market = {"A": {"price_usd": 100, "currency": "GBP", "stale": False}}
        r = compute_portfolio(holdings, purchases, {}, market,
                              {"gbp_per_usd": 0.8, "stale": False}, SETTINGS,
                              today=date(2026, 7, 1))
        self.assertEqual(r["sector_allocation"][0]["sector"], "Unknown")
        sector_warns = [w for w in r["summary"]["concentration_warnings"]
                        if w["type"] == "sector"]
        self.assertEqual(sector_warns, [])  # Unknown is never a sector warning


class TestUpcomingDividendView(unittest.TestCase):
    TODAY = date(2026, 7, 1)

    def _v(self, ex, pay, window=120):
        return upcoming_dividend_view(ex, pay, self.TODAY, window)

    def test_future_ex_shown_not_awaiting(self):
        self.assertEqual(self._v("2026-07-20", "2026-08-05"), (True, False))

    def test_ex_passed_pay_future_stays_and_flags_awaiting(self):
        # THE reported bug: ex has passed, pay still to come -> must remain.
        self.assertEqual(self._v("2026-06-30", "2026-07-20"), (True, True))

    def test_paid_dividend_dropped(self):
        self.assertEqual(self._v("2026-05-01", "2026-05-15"), (False, False))

    def test_no_paydate_within_grace_shown(self):
        # Went ex 10 days ago, no announced pay date -> kept via grace, awaiting.
        self.assertEqual(self._v("2026-06-21", None), (True, True))

    def test_no_paydate_beyond_grace_dropped(self):
        # Went ex 60 days ago with no pay date -> past the 45-day grace.
        self.assertEqual(self._v("2026-05-02", None), (False, False))

    def test_beyond_forward_window_dropped(self):
        self.assertEqual(self._v("2027-01-20", None), (False, False))

    def test_no_dates_dropped(self):
        self.assertEqual(self._v(None, None), (False, False))


def _buy(shares, price, d, created="a"):
    return {"shares": shares, "price_per_share": price, "price_currency": "GBP",
            "purchase_date": d, "created_at": created}


def _sell(shares, price, d, created="b"):
    return {"shares": shares, "price_per_share": price, "price_currency": "GBP",
            "sale_date": d, "created_at": created}


class TestShareMatching(unittest.TestCase):
    """HMRC order: same-day, then 30-day bed & breakfast, then the s104 pool."""

    def test_undated_legacy_sale_still_reduces_position(self):
        # Regression: an undated sale used to sort first and be ignored.
        pool = section104_pool([_buy(100, 20, "2025-01-10")],
                               [_sell(40, 30, None)], 0.8)
        self.assertAlmostEqual(pool["shares"], 60)
        self.assertAlmostEqual(pool["realised_gain_gbp"], 40 * (30 - 20))

    def test_same_day_rule_matches_before_pool(self):
        # Pool 100 @ £10; on 1 Mar buy 50 @ £20 and sell 50 @ £25 -> the sale
        # matches the same-day buy (gain 250), not the pool (would be 750).
        pool = section104_pool(
            [_buy(100, 10, "2026-01-01"), _buy(50, 20, "2026-03-01")],
            [_sell(50, 25, "2026-03-01")], 0.8)
        self.assertAlmostEqual(pool["realised_gain_gbp"], 250.0)
        self.assertAlmostEqual(pool["shares"], 100)
        self.assertAlmostEqual(pool["cost_gbp"], 1000.0)  # pool untouched

    def test_bed_and_breakfast_within_30_days(self):
        # Sell 100 @ £8 then rebuy 100 @ £8.50 nine days later: the disposal is
        # matched to the rebuy (loss £50), and the original pool cost survives.
        pool = section104_pool(
            [_buy(100, 10, "2026-01-01"), _buy(100, 8.5, "2026-03-10")],
            [_sell(100, 8, "2026-03-01")], 0.8)
        self.assertAlmostEqual(pool["realised_gain_gbp"], -50.0)
        self.assertAlmostEqual(pool["shares"], 100)
        self.assertAlmostEqual(pool["cost_gbp"], 1000.0)

    def test_rebuy_after_30_days_uses_pool(self):
        pool = section104_pool(
            [_buy(100, 10, "2026-01-01"), _buy(100, 8.5, "2026-04-15")],
            [_sell(100, 8, "2026-03-01")], 0.8)
        self.assertAlmostEqual(pool["realised_gain_gbp"], -200.0)
        self.assertAlmostEqual(pool["cost_gbp"], 850.0)

    def test_partial_bed_and_breakfast_then_pool(self):
        # 20 of the 100 sold are rebought within 30 days (DRIP-style); the other
        # 80 come from the pool at £10.
        pool = section104_pool(
            [_buy(100, 10, "2026-01-01"), _buy(20, 12, "2026-03-15")],
            [_sell(100, 15, "2026-03-01")], 0.8)
        expected = 20 * (15 - 12) + 80 * (15 - 10)
        self.assertAlmostEqual(pool["realised_gain_gbp"], expected)
        self.assertAlmostEqual(pool["shares"], 20)       # 120 bought - 100 sold
        self.assertAlmostEqual(pool["cost_gbp"], 200.0)  # 20 left from the pool
        self.assertEqual(len(pool["realised_events"]), 1)
        self.assertEqual(pool["realised_events"][0]["date"], "2026-03-01")

    def test_first_oversell(self):
        from app.core.portfolio import first_oversell
        buys = [_buy(100, 10, "2026-01-01")]
        self.assertIsNone(first_oversell(buys, [_sell(100, 1, "2026-02-01")]))
        # A back-dated sale that leaves a later sale short is caught.
        bad = first_oversell(buys, [_sell(60, 1, "2026-02-01"),
                                    _sell(60, 1, "2026-03-01")])
        self.assertEqual(bad[0], date(2026, 3, 1))
        self.assertAlmostEqual(bad[1], 40)
        # Same-day purchase counts before the same-day sale.
        self.assertIsNone(first_oversell([_buy(10, 1, "2026-05-01")],
                                         [_sell(10, 1, "2026-05-01")]))


class TestEntitledShares(unittest.TestCase):
    TODAY = date(2026, 10, 1)

    def _portfolio(self, divs, sales=None):
        h = holding()
        return compute_portfolio(
            [h], {1: [_buy(100, 20, "2025-01-10")]}, {1: divs},
            {"MAIN": {"price_usd": 50.0, "currency": "USD"}},
            {"gbp_per_usd": 0.8}, SETTINGS, today=self.TODAY,
            sales_by_holding={1: sales or []})

    def test_income_survives_a_later_full_sale(self):
        # Regression: per-share income was valued on *today's* shares (0 after
        # the sale) while the summary used purchases only — they disagreed.
        divs = [{"status": "received", "amount_per_share": 1.0, "currency": "USD",
                 "ex_date": "2025-05-20", "pay_date": "2025-06-01"}]
        r = self._portfolio(divs, [_sell(100, 30, "2026-09-01")])
        self.assertAlmostEqual(r["holdings"][0]["dividends_received_gbp"], 68.0)
        self.assertAlmostEqual(r["summary"]["income_all_time_gbp"], 68.0)
        self.assertAlmostEqual(r["summary"]["dividends_received_gbp_all_time"], 68.0)

    def test_shares_bought_after_ex_date_not_entitled(self):
        divs = [{"status": "received", "amount_per_share": 1.0, "currency": "USD",
                 "ex_date": "2024-12-01", "pay_date": "2024-12-20"}]
        r = self._portfolio(divs)
        self.assertAlmostEqual(r["holdings"][0]["dividends_received_gbp"], 0.0)


class TestIsaTaxExclusion(unittest.TestCase):
    def test_isa_income_and_gains_not_taxable(self):
        holdings = [holding(id=1, ticker="ISA1.L", account_type="ISA"),
                    holding(id=2, ticker="GIA1.L", account_type="GIA")]
        purchases = {1: [_buy(100, 10, "2025-01-01")], 2: [_buy(100, 10, "2025-01-01")]}
        sales = {1: [_sell(100, 100, "2026-07-01")], 2: [_sell(10, 20, "2026-07-01")]}
        divs = {1: [{"status": "received", "amount_received_gbp": 900.0,
                     "pay_date": "2026-06-01"}],
                2: [{"status": "received", "amount_received_gbp": 700.0,
                     "pay_date": "2026-06-01"}]}
        r = compute_portfolio(holdings, purchases, divs, {}, {"gbp_per_usd": 0.8},
                              SETTINGS, today=date(2026, 10, 1),
                              sales_by_holding=sales)
        ty = r["tax_years"][0]
        self.assertEqual(ty["tax_year"], "2026/27")
        self.assertAlmostEqual(ty["dividend_income_gbp"], 700.0)   # GIA only
        self.assertAlmostEqual(ty["taxable_dividend_gbp"], 200.0)  # 700 - 500
        self.assertAlmostEqual(ty["realised_gain_gbp"], 100.0)     # GIA only
        # ...while total income still counts both wrappers.
        self.assertAlmostEqual(r["summary"]["income_all_time_gbp"], 1600.0)


class TestXirrRobustness(unittest.TestCase):
    def test_extreme_spans_return_none_not_raise(self):
        today = date(2026, 10, 3)
        self.assertIsNone(xirr([(date(1900, 1, 1), -1000.0), (today, 1500.0)]))
        self.assertIsNone(xirr([(today, -1000.0), (date(2226, 1, 1), 1500.0)]))

    def test_undated_purchase_excludes_holding_from_xirr(self):
        today = date(2026, 10, 3)
        purchases = {1: [_buy(100, 20, None), _buy(1, 20, "2026-08-04")],
                     2: [_buy(10, 20, "2025-10-03")]}
        r = compute_portfolio(
            [holding(id=1, ticker="A"), holding(id=2, ticker="B")], purchases,
            {}, {"A": {"price_usd": 25.0, "currency": "GBP"},
                 "B": {"price_usd": 25.0, "currency": "GBP"}},
            {"gbp_per_usd": 0.8}, SETTINGS, today=today)
        by = {h["ticker"]: h for h in r["holdings"]}
        self.assertIsNone(by["A"]["xirr_pct"])
        self.assertAlmostEqual(by["B"]["xirr_pct"], 25.0, places=0)
        self.assertEqual(r["summary"]["xirr_excluded_tickers"], ["A"])
        self.assertAlmostEqual(r["summary"]["xirr_pct"], 25.0, places=0)


class TestNonFiniteValues(unittest.TestCase):
    def test_nan_price_never_reaches_payload(self):
        import json
        r = compute_portfolio(
            [holding()], {1: [_buy(100, 20, "2025-01-01")]}, {},
            {"MAIN": {"price_usd": float("nan"), "currency": "USD"}},
            {"gbp_per_usd": 0.8}, SETTINGS, today=date(2026, 10, 1))
        json.dumps(r, allow_nan=False)  # raises if any NaN/inf leaked through
        self.assertIsNone(r["holdings"][0]["current_value_gbp"])

    def test_fx_fallback_flag(self):
        r = compute_portfolio([], {}, {}, {}, {"gbp_per_usd": 0.78, "fallback": True},
                              SETTINGS)
        self.assertTrue(r["summary"]["fx_fallback"])


class TestPendingGrace(unittest.TestCase):
    def test_grace_scales_with_cadence(self):
        from app.core.portfolio import pending_grace_days
        self.assertEqual(pending_grace_days("monthly"), 21)
        self.assertEqual(pending_grace_days("quarterly"), 45)
        self.assertEqual(pending_grace_days(None), 45)
        today = date(2026, 7, 1)
        # A monthly dividend that went ex 30 days ago with no pay date is paid.
        self.assertEqual(upcoming_dividend_view("2026-06-01", None, today, 120,
                                                pending_grace_days("monthly")),
                         (False, False))


class TestSwingMetricsAndDaysHeld(unittest.TestCase):
    def test_position_open_date_and_reentry(self):
        # Open 10 on Jan 1, scale in 5 on Jan 5 -> open date stays Jan 1.
        buys = [_buy(10, 100, "2026-01-01"), _buy(5, 110, "2026-01-05")]
        self.assertEqual(position_open_date(buys, []), date(2026, 1, 1))
        # Partial sell leaves position open from Jan 1.
        self.assertEqual(
            position_open_date(buys, [_sell(10, 120, "2026-01-10")]),
            date(2026, 1, 1),
        )
        # Full close -> None.
        full_sell = [_sell(15, 120, "2026-01-10")]
        self.assertIsNone(position_open_date(buys, full_sell))
        # Re-entry after full close -> new open date.
        reentry = buys + [_buy(8, 115, "2026-02-01")]
        self.assertEqual(position_open_date(reentry, full_sell), date(2026, 2, 1))
        # Undated opening purchase -> None.
        self.assertIsNone(position_open_date([_buy(10, 100, None)], []))

    def test_days_held_and_proximity_indicators(self):
        h = holding(id=1, ticker="NVDA", book="swing", currency="USD",
                    target_price=150.0, stop_loss=100.0)
        buys = [_buy(10, 80.0, "2026-05-01")]
        market = {"price_usd": 120.0, "currency": "USD", "stale": False}
        c = compute_holding(h, buys, [], market, 0.8, BENCH, today=date(2026, 5, 20))
        self.assertEqual(c["book"], "swing")
        self.assertEqual(c["opened_date"], "2026-05-01")
        self.assertEqual(c["days_held"], 19)  # >= 14 days
        self.assertAlmostEqual(c["target_distance_pct"], 25.0)    # (150-120)/120
        self.assertAlmostEqual(c["stop_distance_pct"], 16.67)     # (120-100)/120
        self.assertAlmostEqual(c["range_position_pct"], 40.0)     # (120-100)/(150-100)

        # Price above target -> negative target distance, range > 100%
        c_hit = compute_holding(h, buys, [], {"price_usd": 160.0, "currency": "USD"},
                                0.8, BENCH, today=date(2026, 5, 20))
        self.assertEqual(c_hit["alert_state"], "target_hit")
        self.assertLess(c_hit["target_distance_pct"], 0)
        self.assertGreater(c_hit["range_position_pct"], 100.0)

        # Closed position -> days_held None, closed_trades_count 1
        c_closed = compute_holding(h, buys, [], market, 0.8, BENCH,
                                   today=date(2026, 5, 20),
                                   sales=[_sell(10, 100.0, "2026-05-10")])
        self.assertIsNone(c_closed["days_held"])
        self.assertIsNone(c_closed["opened_date"])
        self.assertEqual(c_closed["closed_trades_count"], 1)

    def test_portfolio_win_rate_summary(self):
        holdings = [
            holding(id=1, ticker="WIN", book="swing"),
            holding(id=2, ticker="LOSS", book="swing"),
        ]
        purchases = {
            1: [_buy(10, 10.0, "2026-01-01"), _buy(10, 10.0, "2026-02-01")],
            2: [_buy(10, 20.0, "2026-01-01")],
        }
        sales = {
            1: [_sell(10, 15.0, "2026-01-10"), _sell(10, 12.0, "2026-02-10")],
            2: [_sell(10, 16.0, "2026-02-15")],
        }
        r = compute_portfolio(holdings, purchases, {}, {}, {"gbp_per_usd": 0.8},
                              SETTINGS, today=date(2026, 3, 1),
                              sales_by_holding=sales)
        s = r["summary"]
        self.assertEqual(s["closed_trades_count"], 3)
        self.assertEqual(s["winning_trades"], 2)
        self.assertEqual(s["losing_trades"], 1)
        self.assertAlmostEqual(s["win_rate_pct"], 66.7)


class TestRealisedOverTime(unittest.TestCase):
    def _sample_data(self):
        holdings = [
            holding(id=1, ticker="NVDA", book="swing", currency="GBP"),
            holding(id=2, ticker="AAPL", book="swing", currency="GBP"),
            holding(id=3, ticker="MAIN", book="dividend", currency="GBP"),
        ]
        purchases = {
            1: [_buy(10, 100.0, "2026-01-10")],
            2: [_buy(20, 50.0, "2026-04-01"), _buy(10, 60.0, "2026-05-12")],
            3: [_buy(100, 10.0, "2025-12-01")],
        }
        sales = {
            1: [_sell(10, 120.0, "2026-02-15")],   # +200 (2025/26 tax year)
            # Sell 10 on 2026-05-10 -> B&B matched with 10 bought 2026-05-12 @60 -> +100
            2: [_sell(10, 70.0, "2026-05-10"), _sell(10, 65.0, "2026-06-05")],
            3: [_sell(50, 8.0, "2026-06-10")],     # -100 (loss)
        }
        dividends = {
            1: [],
            2: [{"status": "received", "amount_received_gbp": 15.0,
                 "pay_date": "2026-05-20"}],
            3: [{"status": "received", "amount_received_gbp": 40.0,
                 "pay_date": "2026-04-20"}],
        }
        return holdings, purchases, sales, dividends

    def test_chronological_cumulative_series_and_all_books(self):
        holdings, purchases, sales, dividends = self._sample_data()
        res = compute_realised_series(
            holdings, purchases, sales, dividends, 0.8,
            book="all", timeframe="all", today=date(2026, 6, 20),
        )
        # Stock gains:
        # 2026-02-15 NVDA: +200
        # 2026-04-20 MAIN div: +40
        # 2026-05-10 AAPL B&B (70-60)*10: +100
        # 2026-05-20 AAPL div: +15
        # 2026-06-05 AAPL pool (65-50)*10: +150
        # 2026-06-10 MAIN (8-10)*50: -100
        dates = [pt["date"] for pt in res["series"]]
        self.assertEqual(dates, [
            "2026-02-15", "2026-04-20", "2026-05-10",
            "2026-05-20", "2026-06-05", "2026-06-10",
        ])
        last = res["series"][-1]
        self.assertAlmostEqual(last["cumulative_stock_gain_gbp"], 350.0)
        self.assertAlmostEqual(last["cumulative_dividends_gbp"], 55.0)
        self.assertAlmostEqual(last["cumulative_total_gbp"], 405.0)

        s = res["summary"]
        self.assertEqual(s["closed_trades_count"], 4)
        self.assertEqual(s["dividends_count"], 2)
        self.assertEqual(s["winning_trades"], 3)
        self.assertEqual(s["losing_trades"], 1)
        self.assertAlmostEqual(s["win_rate_pct"], 75.0)
        self.assertAlmostEqual(s["realised_stock_gain_gbp"], 350.0)
        self.assertAlmostEqual(s["realised_dividends_gbp"], 55.0)
        self.assertAlmostEqual(s["total_realised_gbp"], 405.0)

        # Received dividends list & per-ticker breakdown
        self.assertEqual(len(res["received_dividends"]), 2)
        self.assertEqual(res["received_dividends"][0]["ticker"], "AAPL")
        self.assertAlmostEqual(res["received_dividends"][0]["amount_gbp"], 15.0)
        by_tick = {r["ticker"]: r for r in res["by_ticker"]}
        self.assertAlmostEqual(by_tick["AAPL"]["realised_stock_gain_gbp"], 250.0)
        self.assertAlmostEqual(by_tick["AAPL"]["realised_dividends_gbp"], 15.0)
        self.assertAlmostEqual(by_tick["AAPL"]["total_realised_gbp"], 265.0)
        self.assertAlmostEqual(by_tick["MAIN"]["total_realised_gbp"], -60.0)

        # Closed trades sorted newest-first with UK share-matching open dates
        self.assertEqual(res["closed_trades"][0]["ticker"], "MAIN")
        self.assertEqual(res["closed_trades"][0]["close_date"], "2026-06-10")
        aapl_bb = [t for t in res["closed_trades"]
                   if t["ticker"] == "AAPL" and t["close_date"] == "2026-05-10"][0]
        self.assertEqual(aapl_bb["open_date"], "2026-05-12")
        self.assertAlmostEqual(aapl_bb["cost_gbp"], 600.0)
        self.assertAlmostEqual(aapl_bb["realised_pnl_gbp"], 100.0)

    def test_book_and_timeframe_filters(self):
        holdings, purchases, sales, dividends = self._sample_data()
        today = date(2026, 6, 20)

        swing_tax = compute_realised_series(
            holdings, purchases, sales, dividends, 0.8,
            book="swing", timeframe="tax_year", today=today,
        )
        # UK tax year 2026/27 started 2026-04-06 -> excludes 2026-02-15 NVDA and
        # excludes MAIN (dividend book). Remaining: AAPL +100 +150 stock, +15 div.
        self.assertEqual(swing_tax["summary"]["closed_trades_count"], 2)
        self.assertAlmostEqual(swing_tax["summary"]["realised_stock_gain_gbp"], 250.0)
        self.assertAlmostEqual(swing_tax["summary"]["realised_dividends_gbp"], 15.0)
        self.assertAlmostEqual(swing_tax["summary"]["total_realised_gbp"], 265.0)

        # 30d from 2026-06-20 -> >= 2026-05-21 -> AAPL Jun 5 (+150) + MAIN Jun 10 (-100)
        last_30 = compute_realised_series(
            holdings, purchases, sales, dividends, 0.8,
            book="all", timeframe="30d", today=today,
        )
        self.assertEqual(last_30["summary"]["closed_trades_count"], 2)
        self.assertAlmostEqual(last_30["summary"]["realised_stock_gain_gbp"], 50.0)
        self.assertAlmostEqual(last_30["summary"]["realised_dividends_gbp"], 0.0)

        # 90d from 2026-06-20 -> >= 2026-03-22
        last_90 = compute_realised_series(
            holdings, purchases, sales, dividends, 0.8,
            book="dividend", timeframe="90d", today=today,
        )
        self.assertEqual(last_90["summary"]["closed_trades_count"], 1)
        self.assertAlmostEqual(last_90["summary"]["realised_stock_gain_gbp"], -100.0)
        self.assertAlmostEqual(last_90["summary"]["realised_dividends_gbp"], 40.0)
        self.assertAlmostEqual(last_90["summary"]["total_realised_gbp"], -60.0)

        # Passing timeframe="month" filters summary/series/by_month/by_year to June,
        # while `periods` still reports all 6 comparison periods for book="all".
        this_month = compute_realised_series(
            holdings, purchases, sales, dividends, 0.8,
            book="all", timeframe="month", today=today,
        )
        self.assertEqual(this_month["summary"]["closed_trades_count"], 2)
        self.assertAlmostEqual(this_month["summary"]["realised_stock_gain_gbp"], 50.0)
        self.assertAlmostEqual(this_month["summary"]["realised_dividends_gbp"], 0.0)
        self.assertEqual([r["month"] for r in this_month["by_month"]], ["2026-06"])
        self.assertEqual([r["year"] for r in this_month["by_year"]], ["2026"])

        periods = {p["key"]: p for p in this_month["periods"]}
        self.assertEqual(list(periods.keys()), [
            "this_month", "last_30d", "this_year", "tax_year", "last_12m", "all_time",
        ])
        self.assertAlmostEqual(periods["this_month"]["realised_stock_gain_gbp"], 50.0)
        self.assertAlmostEqual(periods["last_30d"]["realised_stock_gain_gbp"], 50.0)
        self.assertAlmostEqual(periods["this_year"]["realised_stock_gain_gbp"], 350.0)
        self.assertAlmostEqual(periods["this_year"]["realised_dividends_gbp"], 55.0)
        self.assertAlmostEqual(periods["tax_year"]["realised_stock_gain_gbp"], 150.0)
        self.assertAlmostEqual(periods["tax_year"]["realised_dividends_gbp"], 55.0)
        self.assertAlmostEqual(periods["last_12m"]["realised_stock_gain_gbp"], 350.0)
        self.assertAlmostEqual(periods["all_time"]["total_realised_gbp"], 405.0)

        # Monthly & yearly breakdowns under timeframe="all" sort newest-first.
        all_res = compute_realised_series(
            holdings, purchases, sales, dividends, 0.8,
            book="all", timeframe="all", today=today,
        )
        self.assertEqual(
            [m["month"] for m in all_res["by_month"]],
            ["2026-06", "2026-05", "2026-04", "2026-02"],
        )
        by_m = {m["month"]: m for m in all_res["by_month"]}
        self.assertAlmostEqual(by_m["2026-06"]["realised_stock_gain_gbp"], 50.0)
        self.assertAlmostEqual(by_m["2026-05"]["realised_stock_gain_gbp"], 100.0)
        self.assertAlmostEqual(by_m["2026-05"]["realised_dividends_gbp"], 15.0)
        self.assertAlmostEqual(by_m["2026-04"]["realised_dividends_gbp"], 40.0)
        self.assertAlmostEqual(by_m["2026-02"]["realised_stock_gain_gbp"], 200.0)
        self.assertEqual([y["year"] for y in all_res["by_year"]], ["2026"])
        self.assertAlmostEqual(all_res["by_year"][0]["total_realised_gbp"], 405.0)

    def test_cross_year_ytd_1y_tax_year_and_breakdowns(self):
        holdings = [holding(id=1, ticker="IMB.L", book="swing", currency="GBP")]
        purchases = {
            1: [
                _buy(10, 10.0, "2025-01-01"),
                _buy(10, 10.0, "2025-06-01"),
                _buy(10, 10.0, "2026-01-01"),
                _buy(10, 10.0, "2026-05-01"),
            ]
        }
        sales = {
            1: [
                _sell(10, 12.0, "2025-03-01"),  # +20 (>1y ago from 2026-06-20)
                _sell(10, 15.0, "2025-08-01"),  # +50 (within 1y, prev calendar year)
                _sell(10, 18.0, "2026-02-15"),  # +80 (YTD, prev UK tax year 2025/26)
                _sell(10, 21.0, "2026-06-10"),  # +110 (this month + YTD + tax_year 2026/27)
            ]
        }
        today = date(2026, 6, 20)

        ytd = compute_realised_series(
            holdings, purchases, sales, {}, 0.8,
            book="all", timeframe="ytd", today=today,
        )
        self.assertAlmostEqual(ytd["summary"]["realised_stock_gain_gbp"], 190.0)  # 80 + 110

        yr1 = compute_realised_series(
            holdings, purchases, sales, {}, 0.8,
            book="all", timeframe="1y", today=today,
        )
        self.assertAlmostEqual(yr1["summary"]["realised_stock_gain_gbp"], 240.0)  # 50 + 80 + 110

        all_res = compute_realised_series(
            holdings, purchases, sales, {}, 0.8,
            book="all", timeframe="all", today=today,
        )
        self.assertEqual([y["year"] for y in all_res["by_year"]], ["2026", "2025"])
        by_y = {y["year"]: y for y in all_res["by_year"]}
        self.assertAlmostEqual(by_y["2026"]["realised_stock_gain_gbp"], 190.0)
        self.assertAlmostEqual(by_y["2025"]["realised_stock_gain_gbp"], 70.0)

        periods = {p["key"]: p for p in all_res["periods"]}
        self.assertAlmostEqual(periods["this_month"]["realised_stock_gain_gbp"], 110.0)
        self.assertAlmostEqual(periods["this_year"]["realised_stock_gain_gbp"], 190.0)
        self.assertAlmostEqual(periods["tax_year"]["realised_stock_gain_gbp"], 110.0)
        self.assertAlmostEqual(periods["last_12m"]["realised_stock_gain_gbp"], 240.0)
        self.assertAlmostEqual(periods["all_time"]["realised_stock_gain_gbp"], 260.0)

    def test_empty_realised_series(self):
        res = compute_realised_series([], {}, {}, {}, 0.8)
        self.assertEqual(res["series"], [])
        self.assertEqual(res["closed_trades"], [])
        self.assertEqual(res["received_dividends"], [])
        self.assertEqual(res["by_ticker"], [])
        self.assertEqual(res["by_month"], [])
        self.assertEqual(res["by_year"], [])
        self.assertEqual(len(res["periods"]), 6)
        self.assertEqual(res["summary"]["closed_trades_count"], 0)
        self.assertEqual(res["summary"]["dividends_count"], 0)
        self.assertIsNone(res["summary"]["win_rate_pct"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
