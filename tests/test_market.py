"""Unit tests for pure helpers in app/services/market.py.

These don't call yfinance, so they run locally (market.py guards its yfinance
import). Run: python3 tests/test_market.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.market import (  # noqa: E402
    _infer_frequency,
    _normalise_news_item,
    _safe_news_link,
    _ts_to_date,
    _ts_to_iso,
)


class TestSafeNewsLink(unittest.TestCase):
    def test_allows_http_https(self):
        self.assertEqual(_safe_news_link("http://x.com/a"), "http://x.com/a")
        self.assertEqual(_safe_news_link("https://x.com/a"), "https://x.com/a")

    def test_blocks_dangerous_schemes(self):
        self.assertIsNone(_safe_news_link("javascript:alert(1)"))
        self.assertIsNone(_safe_news_link("data:text/html,<script>"))
        self.assertIsNone(_safe_news_link(""))
        self.assertIsNone(_safe_news_link(None))


class TestNewsNormalisation(unittest.TestCase):
    def test_legacy_flat_schema(self):
        item = {"title": "T", "link": "https://y.com/1", "publisher": "Reuters",
                "providerPublishTime": 1_700_000_000}
        n = _normalise_news_item(item, "main")
        self.assertEqual(n["ticker"], "MAIN")
        self.assertEqual(n["title"], "T")
        self.assertEqual(n["link"], "https://y.com/1")
        self.assertEqual(n["publisher"], "Reuters")
        self.assertEqual(len(n["published"]), 10)            # YYYY-MM-DD
        self.assertIn("T", n["published_ts"])                # full ISO

    def test_new_nested_schema(self):
        item = {"content": {
            "title": "Nested", "canonicalUrl": {"url": "https://y.com/2"},
            "provider": {"displayName": "Bloomberg"},
            "pubDate": "2026-06-19T14:30:00Z"}}
        n = _normalise_news_item(item, "ARCC")
        self.assertEqual(n["title"], "Nested")
        self.assertEqual(n["link"], "https://y.com/2")
        self.assertEqual(n["publisher"], "Bloomberg")
        self.assertEqual(n["published"], "2026-06-19")
        self.assertEqual(n["published_ts"], "2026-06-19T14:30:00Z")

    def test_dangerous_link_drops_item(self):
        item = {"title": "evil", "link": "javascript:fetch('/api/holdings/1',{method:'DELETE'})"}
        self.assertIsNone(_normalise_news_item(item, "X"))

    def test_missing_title_or_link_dropped(self):
        self.assertIsNone(_normalise_news_item({"link": "https://y.com"}, "X"))
        self.assertIsNone(_normalise_news_item({"title": "no link"}, "X"))


class TestFrequencyInference(unittest.TestCase):
    def test_quarterly(self):
        dates = ["2025-03-15", "2025-06-15", "2025-09-15", "2025-12-15"]
        self.assertEqual(_infer_frequency(dates), "quarterly")

    def test_monthly(self):
        dates = ["2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01"]
        self.assertEqual(_infer_frequency(dates), "monthly")

    def test_too_few(self):
        self.assertIsNone(_infer_frequency(["2026-01-01"]))


class TestTimestamps(unittest.TestCase):
    def test_ts_to_date_and_iso(self):
        self.assertEqual(_ts_to_date(1_700_000_000), "2023-11-14")
        self.assertTrue(_ts_to_iso(1_700_000_000).startswith("2023-11-14T"))
        self.assertIsNone(_ts_to_date(None))


try:
    import defusedxml  # noqa: F401
    HAVE_DEFUSEDXML = True
except ImportError:  # the stdlib-only run skips the RSS parser tests
    HAVE_DEFUSEDXML = False

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Yahoo! Finance: ARCC News</title>
<item><title>Ares Capital &amp;amp; peers: Q3 preview</title>
  <link>https://www.example.com/arcc-q3?x=1</link>
  <pubDate>Tue, 06 Oct 2026 17:30:03 +0000</pubDate></item>
<item><title>Evil link</title><link>javascript:alert(1)</link></item>
<item><title>With source</title><link>https://news.example.org/b</link>
  <source url="https://wire.example">Wire Co</source></item>
</channel></rss>"""


@unittest.skipUnless(HAVE_DEFUSEDXML, "defusedxml not installed")
class TestRssNews(unittest.TestCase):
    def test_parses_and_sanitises_items(self):
        from app.services.market import parse_rss_news
        items = parse_rss_news(RSS, "arcc", limit=10)
        self.assertEqual(len(items), 2)  # javascript: link dropped
        first = items[0]
        self.assertEqual(first["ticker"], "ARCC")
        self.assertEqual(first["title"], "Ares Capital & peers: Q3 preview")
        self.assertEqual(first["publisher"], "example.com")
        self.assertEqual(first["published"], "2026-10-06")
        self.assertEqual(first["published_ts"], "2026-10-06T17:30:03+00:00")
        self.assertEqual(items[1]["publisher"], "Wire Co")
        self.assertIsNone(items[1]["published"])
        self.assertEqual(len(parse_rss_news(RSS, "ARCC", limit=1)), 1)

    def test_hostile_or_broken_feeds_raise(self):
        from app.services.market import MarketDataError, parse_rss_news
        bomb = (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaaaa">'
                b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
                b'<rss><channel><item><title>&b;</title></item></channel></rss>')
        external = (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM '
                    b'"file:///etc/passwd">]><rss><channel><item><title>&x;'
                    b'</title></item></channel></rss>')
        for body in (bomb, external, b"<rss><channel>", b"not xml"):
            with self.assertRaises(MarketDataError):
                parse_rss_news(body, "X")

    def test_fetch_news_prefers_rss_and_falls_back_to_yfinance(self):
        import app.services.market as market
        saved = (market.fetch_news_rss, market._fetch_news_yfinance)
        try:
            market.fetch_news_rss = lambda s, limit=10: [{"title": "rss"}]
            market._fetch_news_yfinance = lambda s, limit=10: [{"title": "yf"}]
            self.assertEqual(market.fetch_news("ARCC")[0]["title"], "rss")

            def boom(s, limit=10):
                raise market.MarketDataError("down")
            market.fetch_news_rss = boom
            self.assertEqual(market.fetch_news("ARCC")[0]["title"], "yf")
        finally:
            market.fetch_news_rss, market._fetch_news_yfinance = saved


class PenceDividendRateTests(unittest.TestCase):
    """Yahoo gives a UK share's yearly rate in pounds and its payments in pence."""

    def meta(self, info, payments):
        from datetime import datetime, timedelta, timezone
        from unittest import mock

        from app.services import market
        today = datetime.now(timezone.utc).date()
        history = [{"ex_date": (today - timedelta(days=ago)).isoformat(),
                    "amount_per_share": amount} for ago, amount in payments]
        ticker = mock.Mock(info=info)
        with mock.patch.object(market, "make_ticker", return_value=ticker), \
                mock.patch.object(market, "fetch_dividend_history",
                                  return_value=sorted(history, key=lambda r: r["ex_date"])):
            return market.fetch_dividend_meta("X")["annual_dividend_usd"]

    QUARTERLY = [(300, 2.59), (210, 2.67), (120, 2.67), (30, 2.67)]

    def test_rate_in_pounds_becomes_pence(self):
        rate = self.meta({"currency": "GBp", "dividendRate": 0.11}, self.QUARTERLY)
        self.assertAlmostEqual(rate, 11.0)
        rate = self.meta({"currency": "GBp", "trailingAnnualDividendRate": 0.106},
                         self.QUARTERLY)
        self.assertAlmostEqual(rate, 10.6)

    def test_rate_already_in_pence_is_kept(self):
        rate = self.meta({"currency": "GBp", "dividendRate": 10.7}, self.QUARTERLY)
        self.assertAlmostEqual(rate, 10.7)

    def test_without_recent_payments_the_rate_is_in_pounds(self):
        for payments in ([], [(800, 5.0)]):
            rate = self.meta({"currency": "GBp", "dividendRate": 1.67}, payments)
            self.assertAlmostEqual(rate, 167.0)

    def test_payments_alone_are_already_in_pence(self):
        self.assertAlmostEqual(self.meta({"currency": "GBp"}, self.QUARTERLY), 10.6)

    def test_other_currencies_are_untouched(self):
        for currency, payments in (("USD", [(30, 0.48)]), ("GBP", [(30, 0.02)])):
            rate = self.meta({"currency": currency, "dividendRate": 1.92}, payments)
            self.assertAlmostEqual(rate, 1.92)

    def test_yearly_income_in_pounds(self):
        from app.core.portfolio import gbp_conversion_factor
        rate = self.meta({"currency": "GBp", "dividendRate": 0.11}, self.QUARTERLY)
        self.assertAlmostEqual(1000 * rate * gbp_conversion_factor("GBp", 0.75), 110.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
