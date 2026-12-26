"""Local HK/US page routing, field units and independent cache fallback."""

import asyncio
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_company as pages


def snapshot(code, **fields):
    zone = ZoneInfo("America/New_York" if code.startswith("US.") else "Asia/Hong_Kong")
    row = dict(code=code, equity_valid=True, data_date="2025-06-24", sc_name="示例",
               update_time=int(datetime(2025, 6, 24, 13, tzinfo=zone).timestamp() * 1000),
               total_market_val=4000, circular_market_val=2000, dividend_ttm=1.5, dividend_ratio_ttm=2.5)
    return {"snapshot_list": [{**row, **fields}]}


class CompanyPageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pages._CACHE.clear()
        self.addCleanup(pages._CACHE.clear)
        self.data = self.enterContext(patch.object(pages, "request"))
        self.data.return_value = snapshot("US.TEST")
        self.profile = self.enterContext(patch.object(pages.foreign_profile, "fetch",
                                                     return_value={"profile": {"name": "示例"}}))
        self.reports = self.enterContext(patch.object(pages.foreign_financials, "fetch",
                                                     return_value={"currency": "CNY", "reports": {}}))
        self.history = self.enterContext(patch.object(pages.foreign_valuation, "fetch",
                                                     return_value={"failed": ["ps"], "points": []}))

    async def test_rejects_other_markets_and_non_company_pages(self):
        for symbol, page in (("600000.XSHG", "overview"), ("000001.XSHE", "financials"),
                             ("../BAD.US", "valuation"), ("100.HSI", "overview"),
                             (None, "overview"), ("TEST.US", "unknown")):
            self.assertFalse((await pages.fetch(symbol, page=page))["ok"])
        self.data.assert_not_called()
        self.profile.assert_not_called()
        self.reports.assert_not_called()
        self.history.assert_not_called()

    async def test_fund_manager_is_not_the_fund(self):
        self.data.return_value = snapshot("HK.03067", equity_valid=False)
        for page in ("overview", "financials", "valuation", "ownership", "related"):
            result = await pages.fetch("03067.HK", page=page)
            self.assertTrue(result["nonEquity"])
        self.profile.assert_not_called()
        self.reports.assert_not_called()
        self.history.assert_not_called()

    async def test_stock_ownership_related_and_fund_routes_are_separate(self):
        with patch.object(pages.foreign_ownership, "fetch", return_value={"top": [{"name": "Example"}]}) as own, \
             patch.object(pages.foreign_related, "fetch", return_value={"rows": []}) as related:
            self.assertFalse((await pages.fetch("TEST.US", page="classify"))["isFund"])
            self.assertTrue((await pages.fetch("TEST.US", page="fund"))["notFund"])
            own.assert_not_called()
            related.assert_not_called()
            r = await pages.fetch("TEST.US", page="ownership")
            self.assertEqual(r["ownership"]["top"][0]["name"], "Example")
            related.assert_not_called()
            self.assertEqual((await pages.fetch("TEST.US", page="related"))["related"]["rows"], [])
            own.assert_called_once_with("TEST.US")
            related.assert_called_once_with("TEST.US")
            related.side_effect = pages.FutuError("limit", 429)
            r = await pages.fetch("OTHER.US", page="related")
            self.assertEqual(r["quoteError"], "rate")
            self.assertFalse(r["ok"])
            self.data.side_effect = pages.FutuError("login", 401)
            r = await pages.fetch("OTHER.US", page="ownership")
            self.assertTrue(r["ok"])
            self.assertFalse(r.get("needsLogin"))

    async def test_fund_classification_is_light_and_comparisons_skip_extra_quotes(self):
        self.data.return_value = snapshot("HK.03067", equity_valid=False, trust_valid=True)
        with patch.object(pages.foreign_funds, "fetch", return_value={"rows": []}) as read, \
             patch.object(pages.foreign_fund_quotes, "enrich", side_effect=lambda f: f) as quotes:
            s = "03067.HK"
            self.assertTrue((await pages.fetch(s, page="classify"))["isFund"])
            read.assert_not_called()
            self.assertTrue((await pages.fetch(s, page="fund"))["isFund"])
            quotes.assert_not_called()
            result = await pages.fetch(s, page="overview")
            self.assertTrue(result["nonEquity"])
            self.assertEqual(result["fund"]["quoteDate"], "2025-06-24")
            quotes.assert_called_once()
            read.assert_called_once_with(s)
            self.profile.assert_not_called()
            read.side_effect = ValueError()
            restored = await pages.fetch(s, page="overview", refresh=True)
            self.assertIn("fund", restored["stale"])

    async def test_laziness_currency_units_and_isolation(self):
        results = await asyncio.gather(*(pages.fetch("TEST.US", page="overview") for _ in range(4)))
        self.data.assert_called_once_with("snapshot", "US.TEST")
        self.profile.assert_called_once_with("TEST.US")
        self.history.assert_not_called()
        self.reports.assert_not_called()
        self.assertEqual(results[0]["caps"]["currency"], "USD")
        self.assertEqual(results[0]["caps"]["total"], 4000)
        report = await pages.fetch("TEST.US", page="financials")
        self.assertEqual(report["currency"], "CNY")
        self.assertNotIn("caps", report)
        val = await pages.fetch("TEST.US", page="valuation")
        self.assertEqual(val["caps"]["yieldPct"], 2.5)
        self.assertEqual(val["failed"], ["ps"])
        self.data.return_value = snapshot("HK.09888", dividend_ttm=0)
        other = await pages.fetch("09888.HK", page="overview")
        self.assertEqual(other["caps"]["currency"], "HKD")
        self.assertIsNone(other["caps"]["dividend"])
        self.assertEqual(self.profile.call_count, 2)

    async def test_stale_values_survive_a_refresh_error_only_for_same_symbol(self):
        await pages.fetch("TEST.US", page="overview")
        self.profile.side_effect = OSError()
        previous = await pages.fetch("TEST.US", page="overview", refresh=True)
        self.assertTrue(previous["ok"])
        self.assertEqual(previous["stale"], ["profile"])
        self.assertEqual(previous["profile"]["name"], "示例")
        other = await pages.fetch("OTHER.US", page="overview")
        self.assertFalse(other["ok"])
        self.assertNotIn("profile", other)
        self.assertNotIn("caps", other)

    async def test_public_sections_survive_disconnected_market_data(self):
        self.data.side_effect = pages.FutuError("test", 401)
        profile = await pages.fetch("TEST.US", page="overview")
        self.assertTrue(profile["ok"] and profile["needsLogin"])
        self.assertEqual(profile["failed"], ["caps"])
        report = await pages.fetch("TEST.US", page="financials")
        self.assertTrue(report["ok"])
        self.assertFalse(report["failed"])
        self.assertNotIn("needsLogin", report)
        self.history.side_effect = pages.FutuError("test", 401)
        val = await pages.fetch("TEST.US", page="valuation")
        self.assertFalse(val["ok"])
        self.assertTrue(val["needsLogin"])

    async def test_invalid_snapshot_does_not_hide_public_profile(self):
        for row in (snapshot("US.OTHER"), snapshot("US.TEST", data_date="2025-06-23"),
                    snapshot("US.TEST", total_market_val=-10), snapshot("US.TEST", dividend_ttm=float("nan"))):
            self.data.return_value = row
            result = await pages.fetch("TEST.US", page="overview", refresh=True)
            self.assertTrue(result["ok"])
            self.assertEqual(result["failed"], ["caps"])
            self.assertNotIn("caps", result)


if __name__ == "__main__":
    unittest.main()
