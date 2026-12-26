"""Synthetic trades, three market sessions and no broker files."""

import asyncio
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import holdings
import performance

INDEX = "000300.XSHG"
STOCK = "600000.XSHG"
FUND = "510300.XSHG"
DAYS = ["2025-02-19", "2025-02-20", "2025-02-21"]
WEEKEND = "2025-02-23"


def bars(values):
    return [{"time": datetime.fromisoformat(day).replace(hour=15, tzinfo=performance.cn_quotes.ZONE).timestamp(),
             "close": value} for day, value in zip(DAYS, values) if value is not None]


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(holdings.SCHEMA)
        self.data = {INDEX: [100, 105, 99], STOCK: [10, 11, 12], FUND: [5, 5, 5]}
        performance._cache.clear()
        self.addCleanup(performance._cache.clear)
        def daily(symbol):
            return "测试行情", bars(self.data[symbol])
        mock = patch.object(performance, "_daily", side_effect=daily)
        self.daily = mock.start()
        self.addCleanup(mock.stop)

    def statement(self, start, end, positions):
        self.db.execute("INSERT INTO statements VALUES('demo',?,?)", (start, end))
        self.db.executemany(
            "INSERT INTO holdings VALUES('demo',?,?,'示例','CNY',?,'1','1','1','0')",
            [(end, symbol, qty) for symbol, qty in positions.items()])

    def trade(self, day, symbol, side, qty, net):
        self.db.execute(
            "INSERT INTO trades VALUES('demo',?,?,?,?,'1','0','0','0',?,'CNY',1)", (day, symbol, side, qty, net))

    def analyze(self, **kwargs):
        return asyncio.run(performance.analyze(self.db, "demo", **kwargs))

    def test_buys_and_sales_are_flows_not_returns_and_fees_are_included(self):
        self.statement(DAYS[1], WEEKEND, {STOCK: 100, FUND: 150})
        self.trade(DAYS[1], FUND, "buy", 200, -1001)
        self.trade(DAYS[2], FUND, "sell", 50, 249)
        data = self.analyze()
        self.assertEqual(data["mode"], "estimated")
        self.assertEqual(data["as_of"], WEEKEND)
        self.assertEqual([p["date"] for p in data["points"]], DAYS)
        self.assertEqual([p["benchmark"] for p in data["points"]], [0, 5, -1])
        actual = [p["portfolio"] for p in data["points"]]
        self.assertEqual(actual[0], 0)
        self.assertAlmostEqual(actual[1], (2100 / 2001 - 1) * 100, 5)
        self.assertAlmostEqual(actual[2], (2199 / 2001 - 1) * 100, 5)

    def test_sold_security_remains_in_history_and_new_money_is_neutral(self):
        self.statement(DAYS[1], DAYS[2], {FUND: 50})
        self.trade(DAYS[1], STOCK, "sell", 100, 1100)
        self.trade(DAYS[2], FUND, "buy", 50, -250)
        self.assertEqual([p["portfolio"] for p in self.analyze()["points"]], [0, 10, 10])

    def test_mismatched_prior_statement_or_negative_opening_quantity_never_claim_return(self):
        self.statement(DAYS[0], DAYS[1], {STOCK: 30})
        self.statement(DAYS[2], DAYS[2], {STOCK: 100})
        simulated = self.analyze()
        self.assertEqual(simulated["mode"], "simulated")
        self.assertIn("不一致", simulated["reason"])
        self.assertEqual(simulated["points"][-1]["portfolio"], 20)
        self.trade(DAYS[2], STOCK, "buy", 200, -2400)
        self.assertIn("期初", self.analyze()["reason"])

    def test_missing_price_never_drops_a_position_from_a_total(self):
        self.statement(DAYS[0], DAYS[2], {STOCK: 100, FUND: 200})
        self.data[FUND] = [5, None, 5]
        result = self.analyze()
        self.assertEqual(result["mode"], "simulated")
        self.assertEqual([p["date"] for p in result["points"]], DAYS[::2])
        self.assertEqual(result["points"][-1]["portfolio"], 10)
        self.data[FUND] = []
        self.assertEqual(self.analyze(refresh=True)["mode"], "unavailable")

    def test_gap_in_statements_is_not_assumed_to_be_trade_free(self):
        self.statement(DAYS[0], DAYS[0], {STOCK: 1})
        self.statement(DAYS[2], DAYS[2], {STOCK: 10})
        result = self.analyze()
        self.assertEqual([p["date"] for p in result["points"]], DAYS[1:])
        self.assertEqual(result["mode"], "estimated")

    def test_network_failures_and_missing_accounts_leave_empty_series(self):
        self.assertFalse(self.analyze()["ok"])
        self.daily.assert_not_called()
        self.statement(DAYS[0], DAYS[2], {STOCK: 100})
        self.daily.side_effect = TimeoutError
        self.assertEqual(self.analyze()["points"], [])

    def test_refresh_invalidates_cached_prices_and_excludes_incomplete_current_day(self):
        self.statement(DAYS[0], DAYS[2], {FUND: 100})
        self.analyze()
        self.assertEqual(self.daily.call_count, 2)
        self.analyze()
        self.assertEqual(self.daily.call_count, 2)
        self.analyze(refresh=True)
        self.assertEqual(self.daily.call_count, 4)
        today = datetime.fromisoformat(DAYS[-1]).replace(hour=14, tzinfo=performance.cn_quotes.ZONE)
        prices, _ = asyncio.run(performance._prices([FUND], True, today))
        self.assertNotIn(DAYS[-1], prices[FUND])
