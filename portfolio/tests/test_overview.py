"""Local valuation and attribution contracts with synthetic balances."""
import asyncio
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import holdings
import overview


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(holdings.SCHEMA)
        self.db.executescript("""
            INSERT INTO statements VALUES('demo','2025-03-03','2025-03-05');
            INSERT INTO statements VALUES('demo','2025-03-06','2025-03-07');
            INSERT INTO statements VALUES('other','2025-03-06','2025-03-10');
            INSERT INTO holdings VALUES('demo','2025-03-05','000001.XSHE','旧','CNY',90,'8','10','900','180');
            INSERT INTO holdings VALUES('other','2025-03-10','000001.XSHE','其他','CNY',90,'8','10','900','180');
            INSERT INTO holdings VALUES('demo','2025-03-07','600000.XSHG','甲','CNY',100,'8','10','1000','199.65');
            INSERT INTO holdings VALUES('demo','2025-03-07','510300.XSHG','乙','CNY',200,'3','2.50','500','-100');
        """)
        self.day, self.rows = overview.positions(self.db, "demo")
        self.ticks = {
            "600000.XSHG": dict(last=11, previous=10, as_of="2025-03-10 14:59:59"),
            "510300.XSHG": dict(last=2.25, previous=2.50, as_of="2025-03-10 09:40:00", status="报价延迟"),
        }

    def test_single_snapshot_change_and_cost_basis(self):
        self.assertEqual(self.day, "2025-03-07")
        result = overview.summarize(self.day, self.rows, self.ticks)
        self.assertTrue(result["delayed"])
        self.assertEqual(result["quoteFrom"], "2025-03-10 09:40:00")
        self.assertEqual(result["quoteTime"], "2025-03-10 14:59:59")
        self.assertEqual(result["total"], 1550)
        self.assertEqual(result["pnl"], 149.65)
        self.assertEqual(result["dayPnl"], 50)
        self.assertAlmostEqual(result["change"], 50 / 1500 * 100)
        self.assertEqual([r["dayPnl"] for r in result["items"]], [100, -50])
        self.assertAlmostEqual(sum(r["weight"] for r in result["items"]), 100)
        prices = {r["symbol"]: r["price"] for r in result["items"]}
        self.assertEqual(sum(r["value"] for r in overview.exposure_items(self.rows, prices)), 1550)

    def test_mixed_dates_missing_or_old_quotes_use_whole_statement(self):
        for day in ("2025-03-11", "2025-03-06"):
            self.ticks["510300.XSHG"]["as_of"] = day + " 11:00:00"
            if day < self.day:
                self.ticks["600000.XSHG"]["as_of"] = day + " 11:00:00"
            result = overview.summarize(self.day, self.rows, self.ticks)
            self.assertEqual(result["total"], 1500)
            self.assertEqual(result["pnl"], 99.65)
            self.assertIsNone(result["dayPnl"])
            self.assertIsNone(result["quoteTime"])
        self.assertEqual(sum(r["value"] for r in overview.exposure_items(self.rows, None)), 1500)
        self.assertEqual(overview.positions(self.db, "absent"), (None, []))

    def test_missing_previous_never_invents_zero_or_incomplete_total(self):
        self.ticks["510300.XSHG"]["previous"] = None
        result = overview.summarize(self.day, self.rows, self.ticks)
        self.assertEqual(result["total"], 1550)
        self.assertIsNone(result["dayPnl"])
        self.assertIsNone(result["change"])
        self.assertEqual(result["items"][0]["dayPnl"], 100)

    def test_local_prices_must_match_exact_account_set(self):
        for price in (0, -1, True, "1", float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                overview.exposure_items(self.rows, dict.fromkeys(self.ticks, price))
        with self.assertRaises(ValueError):
            overview.exposure_items(self.rows, {"600000.XSHG": 10})
        self.assertEqual(self.rows[0]["value"], Decimal(500))

    def test_quote_requests_contain_no_account_information(self):
        def fetch(symbol):
            if symbol == "600000.XSHG":
                raise TimeoutError
            return dict(symbol=symbol, **self.ticks[symbol])
        with patch.object(overview.cn_quotes, "fetch_book", side_effect=fetch) as call:
            data = asyncio.run(overview.quotes(self.rows))
            self.assertEqual(call.call_count, 2)
            self.assertEqual(list(data), ["510300.XSHG"])
            self.assertEqual(overview.summarize(self.day, self.rows, data)["total"], 1500)
