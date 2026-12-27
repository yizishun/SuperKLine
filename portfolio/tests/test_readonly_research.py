"""Synthetic read-only research checks; no credentials, portfolio or live requests."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import readonly_research as research

A = "600000.XSHG"
CN = "510300.XSHG"
SZ = "159919.XSHE"
HK = "09888.HK"
US = "BRK.B.US"
DAY = "2024-02-29"


def holding(symbol, value):
    return dict(symbol=symbol, name="测试成分", weight=value)


def basket(*holdings, day=DAY, daily=True):
    return dict(name="测试 ETF", source="申购赎回清单", daily=daily, date=day, rows=list(holdings))


class ReadOnlyResearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_unsupported_routes_before_fetch(self):
        cases = [
            ("news", "analyze", A), ("company", "import", A), ("company", "fund", A),
            ("company", "overview", CN), ("company", "overview", "600000.XSHE"),
            ("company", "ownership", "https://example.invalid"),
            ("sector", "tags", HK), ("sector", "chain", US), ("sector", "overview", "LIST100.US"),
            ("market", "map", A), ("market", "breadth", None, None, "5d"),
            ("market", "map", None, None, "2d"), ("market", "map", None, "unexpected"),
            ("etf", "components", A), ("etf", "components", "159919.XSHG"),
            ("etf", "overlap", SZ, SZ), ("etf", "overlap", SZ, HK),
            ("etf", "overlap", SZ), ("etf", "overlap", SZ, "not-a-code"),
        ]
        with patch.object(research.company, "fetch") as company, patch.object(research.etf, "fetch") as etf, \
             patch.object(research.foreign_sector, "fetch") as foreign, patch.object(research.market, "snapshot") as map_:
            for args in cases:
                with self.subTest(args=args):
                    response = await research.query(*args)
                    self.assertFalse(response["ok"])
                    self.assertTrue(response["error"] and response["message"])
            for loader in (company, etf, foreign, map_):
                loader.assert_not_called()

    async def test_company_sections_are_explicit_and_keep_staleness(self):
        for sym, provider in ((A, research.company), (HK, research.foreign_company), (US, research.foreign_company)):
            for section in ("overview", "financials", "ownership", "related"):
                with patch.object(provider, "fetch", return_value=dict(ok=True, symbol=sym, stale=[section])) as load:
                    data = await research.query("company", section, sym)
                    load.assert_awaited_once_with(sym, page=section)
                    self.assertEqual((data["symbol"], data["stale"]), (sym, [section]))
                    self.assertTrue(data["source"])

    async def test_valuation_positive_sample_leap_year_cutoff_and_missing_series(self):
        data = dict(ok=True, history=dict(date=DAY, failed=["ps"], points=[
            dict(date="2023-02-28", pe=10), dict(date="2023-03-01", pe=-4, pb=1),
            dict(date="2024-02-01", pe=20, pb=3), dict(date=DAY, pe=15, pb=-1),
        ]))
        with patch.object(research.foreign_company, "fetch", return_value=data):
            result = await research.query("company", "valuation", US)
        metrics = result["valuationStats"]["1y"]["metrics"]
        self.assertEqual(metrics["pe"], dict(latest=15, percentile=50, median=17.5, count=2))
        self.assertIsNone(metrics["pb"]["percentile"])
        self.assertNotIn("ps", metrics)
        self.assertEqual(result["valuationStats"]["3y"]["metrics"]["pe"]["count"], 3)
        self.assertNotIn("valuationStats", data)

    async def test_foreign_fund_does_not_return_company_metrics(self):
        with patch.object(research.foreign_company, "fetch", return_value=dict(ok=True, nonEquity=True)):
            self.assertEqual((await research.query("company", "financials", US))["error"], "not_equity")
        with patch.object(research.foreign_company, "fetch", return_value=dict(ok=False, needsLogin=True)):
            self.assertEqual((await research.query("etf", "components", HK))["error"], "login")

    async def test_sector_trend_uses_issuer_board_and_stale_flag(self):
        with patch.object(research.sector, "fetch", return_value=dict(ok=True, board="016006", stale=True)), \
             patch.object(research.sector_trend, "snapshot", return_value=dict(ok=True, stale=False)) as trend:
            result = await research.query("sector", "trend", A)
            trend.assert_awaited_once_with(A, "016006")
            self.assertTrue(result["stale"])
        with patch.object(research.foreign_sector, "fetch", return_value=dict(ok=False, error="denied")) as load:
            self.assertEqual((await research.query("sector", "peers", HK))["error"], "denied")
            load.assert_awaited_once_with(HK, page="peers")

    async def test_anonymous_counterparty_preserved(self):
        details = dict(ok=True, parties=dict(suppliers=dict(rows=[dict(name="供应商甲", anonymous=True)])))
        with patch.object(research.industry_chain, "fetch", return_value=details):
            result = await research.query("sector", "chain", A)
            self.assertEqual(result["parties"], details["parties"])
            self.assertIn("匿名", result["note"])

    async def test_overlap_cannot_impute_missing_or_incomplete_holdings(self):
        funds = {CN: basket(holding(A, 15), holding("000001.XSHE", None)),
                 SZ: basket(holding(A, 7), holding("000001.XSHE", 20), day="2024-02-28")}
        with patch.object(research.etf, "fetch", side_effect=funds.get):
            result = await research.query("etf", "overlap", CN, SZ)
            self.assertEqual(result["score"], 7)
            self.assertTrue(result["partial"])
            self.assertIsNone(result["common"][1]["shared"])
            self.assertEqual(result["left"]["date"], DAY)
            funds[CN] = basket(holding("600001.XSHG", 3))
            self.assertIsNone((await research.query("etf", "overlap", CN, SZ))["score"])
            funds[SZ] = basket(holding(A, 7))
            self.assertEqual((await research.query("etf", "overlap", CN, SZ))["score"], 0)
            funds[SZ] = basket(holding(A, 7), daily=False)
            self.assertIsNone((await research.query("etf", "overlap", CN, SZ))["score"])
            funds[SZ] = basket()
            self.assertEqual((await research.query("etf", "overlap", CN, SZ))["error"], "no_holdings")

    async def test_foreign_overlap_only_matching_listings_and_positive_weights(self):
        async def disclosure(symbol, page):
            self.assertEqual(page, "fund")
            rows = ([holding(US, 7), holding(HK, -1), holding("", 8)] if symbol == "E.US"
                    else [holding(US, 3), holding(HK, 4), holding("", 5)])
            return dict(ok=True, fund=dict(symbol=symbol, source="富途", date=DAY, rows=rows))

        with patch.object(research.foreign_company, "fetch", side_effect=disclosure), \
             patch.object(research.foreign_fund_quotes, "enrich") as quote:
            data = await research.query("etf", "overlap", "E.US", "03067.HK")
            quote.assert_not_called()
            self.assertTrue(data["partial"])
            self.assertEqual(data["score"], 3)
            self.assertEqual([r["symbol"] for r in data["common"]], [US, HK])
            self.assertIsNone(data["common"][1]["shared"])

    async def test_breadth_fallback_never_crosses_market_dates(self):
        live = dict(ok=True, date=DAY, amount=20, up=None)
        snapshot = dict(date=DAY, breadth=dict(up=8, down=3, flat=1, amount=40))
        with patch.object(research.market_breadth, "snapshot", return_value=live), \
             patch.object(research.market, "snapshot", return_value=snapshot):
            data = await research.query("market", "breadth")
            self.assertEqual((data["up"], data["amount"]), (8, 20))
            snapshot["date"] = "2024-02-28"
            self.assertIsNone((await research.query("market", "breadth"))["up"])
            live["date"] = "2024-02-27"
            data = await research.query("market", "breadth")
            self.assertEqual((data["date"], data["amount"]), ("2024-02-28", 40))

    async def test_map_period_and_opaque_provider_failure(self):
        with patch.object(research.market, "snapshot", return_value=dict(industries=[], stocks=[])) as load:
            self.assertTrue((await research.query("market", "map", period="3m"))["ok"])
            load.assert_called_once_with("3m")
        with patch.object(research.market_indices, "snapshot", side_effect=OSError("private error detail")):
            data = await research.query("market", "indices")
            self.assertEqual(data["error"], "unavailable")
            self.assertNotIn("private", str(data))


if __name__ == "__main__":
    unittest.main()
