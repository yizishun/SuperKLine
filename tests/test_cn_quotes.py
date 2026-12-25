"""Offline checks for the portfolio price feed. No credentials or real accounts."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from tools import cn_quotes as quotes
from tools.fetch import fetch_candles


def minute_bars(day, step):
    bars = []
    for start in (570, 780):
        for offset in range(step, 121, step):
            hour, minute = divmod(start + offset, 60)
            bars.append([f"{day}{hour:02}{minute:02}", "2", "2", "2.01", "1.99", "4"])
    return bars


def query(**kwargs):
    options = dict(
        symbol="510300.XSHG",
        interval="day",
        interval_value=1,
        session_count=None,
        limit=60,
        adjust="none",
        mode="auto",
    )
    return quotes.fetch(**{**options, **kwargs})


class PublicCandles(unittest.TestCase):
    now = datetime(2025, 1, 10, 16, tzinfo=quotes.ZONE)

    def test_auction_and_lunch_break(self):
        auction = ["202501100930", "1.98", "2", "2.02", "1.98", "5"]
        rows = quotes._rows([auction, *minute_bars("20250110", 1)], 1, 1, 250, now=self.now)
        self.assertEqual(len(rows), 240)
        self.assertEqual([rows[0][k] for k in ("open", "high", "low", "volume")], [1.98, 2.02, 1.98, 900])
        self.assertEqual(rows[120]["open_time"] - rows[119]["time"], 90 * 60)
        self.assertEqual(rows[-1]["time"], int(self.now.replace(hour=15).timestamp()))

    def test_select_five_complete_sessions(self):
        days = ["20250103", "20250106", "20250107", "20250108", "20250109", "20250110"]
        bars = [bar for day in days for bar in minute_bars(day, 5)]
        self.assertEqual(len(quotes._rows(bars[-260:], 5, 5, 260, now=self.now)), 240)
        for missing in (bars[:-1], bars[49:], bars[:90] + bars[91:]):
            with self.assertRaises(ValueError):
                quotes._rows(missing, 5, 5, 260, now=self.now)

    def test_partial_session_must_be_contiguous(self):
        bars = minute_bars("20250110", 1)[:24]
        now = self.now.replace(hour=10)
        self.assertEqual(len(quotes._rows(bars, 1, 1, 250, now=now)), 24)
        for bad in (
            bars[1:],
            bars[:2] + bars[3:],
            bars + bars[-1:],
            bars + [["202501101200", 2, 2, 2, 2, 2]],
        ):
            with self.assertRaises(ValueError):
                quotes._rows(bad, 1, 1, 250, now=now)

    def test_malformed_daily_candles(self):
        daily = ["2025-01-09", 2, 2, 2, 2, 4]
        for bad in (
            daily,
            ["2025-01-10", 2, 2, 1, 2, 4],
            ["2025-01-10", 2, 2, 2, 2, "nan"],
            ["2025-01-11", 2, 2, 2, 2, 1],
        ):
            with self.assertRaises(ValueError):
                quotes._rows([daily, bad], 0, 1, 60, now=self.now)

    def test_native_and_adjustment_boundary(self):
        self.assertEqual(quotes.policy.get(), "native")
        with patch.object(quotes, "_get", side_effect=AssertionError("unexpected network")):
            self.assertIsNone(query(mode="native"))
            for change in (
                dict(adjust="qfq"),
                dict(symbol="AAPL.US"),
                dict(symbol="000001.XSHG"),
                dict(interval="minute", interval_value=15),
            ):
                self.assertIsNone(query(**change))
                self.assertEqual(query(mode="tencent", **change)["error"], "unsupported_source_request")

    def test_timeout_and_strict_selection(self):
        with patch.object(quotes, "_get", side_effect=TimeoutError) as http:
            self.assertIsNone(query())
            self.assertEqual(http.call_count, 2)
            self.assertEqual(query(mode="tencent")["error"], "public_source_unavailable")
            self.assertEqual(http.call_count, 3)

    def test_stock_fallback_and_wrong_market(self):
        data = dict(
            code="000001", market=0, name="ABC", klines=["2025-01-09,2,2,2,2,4", "2025-01-10,2,2,2,2,3"]
        )
        with patch.object(quotes, "_get", side_effect=[TimeoutError(), dict(rc=0, data=data)]) as http:
            result = query(symbol="000001.XSHE")
            self.assertEqual(result["source"], "eastmoney_free")
            self.assertEqual(result["fallback_from"], "tencent_free")
            self.assertIn("secid=0.000001", http.call_args.args[0])
            self.assertEqual(result["rows"][-1]["volume"], 300)
        with patch.object(quotes, "_get", return_value=dict(rc=0, data=data)):
            self.assertFalse(query(mode="eastmoney")["ok"])

    def test_daily_pagination_and_main_fetch_entry(self):
        start = datetime(2021, 1, 1)
        rows = [[(start + timedelta(days=n)).date().isoformat(), 2, 2, 2, 2, 1] for n in range(642)]

        def page(bars):
            return dict(code=0, data={"sh510300": dict(qt={"sh510300": [0, "ETF"]}, day=bars)})

        token = quotes.policy.set("tencent")
        try:
            with patch.object(quotes, "_get", side_effect=[page(rows[2:]), page(rows[:2])]) as http:
                result = fetch_candles("510300.XSHG", limit=641)
            self.assertIn("2021-01-02", http.call_args.args[0])
            self.assertEqual(result["count"], 641)
            self.assertEqual(result["source"], "tencent_free")
            self.assertEqual(result["trading_date"], rows[-1][0])
        finally:
            quotes.policy.reset(token)
