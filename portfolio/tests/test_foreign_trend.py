"""Offline tests for exchange-local industry comparisons and missing feeds."""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import foreign_trend as trend


def feed(code, pairs):
    return dict(kline_list=[dict(code=code, date=day, close_price=value) for day, value in pairs])


class ForeignTrendTests(unittest.TestCase):
    def setUp(self):
        self.data = {}

        def fetch(kind, code, **options):
            response = self.data[code]
            if isinstance(response, Exception):
                raise response
            return response

        self.read = self.enterContext(patch.object(trend, "request", side_effect=fetch))
        days = [20240228, 20240229, 20240828, 20241127, 20250128, 20250228]
        for code in ("US.TEST", "US.LIST2004", "US..SPX"):
            self.data[code] = feed(code, zip(days, [5, 10, 15, 40, 20, 30]))

    def test_us_adjusts_only_equity_and_rebases_each_calendar_window(self):
        self.data["US.LIST2004"]["kline_list"][-1]["close_price"] = 18
        self.data["US..SPX"]["kline_list"][-1]["close_price"] = 21
        result = trend.fetch("TEST.US", "US.LIST2004")
        self.assertCountEqual(self.read.call_args_list, [
            call("kline", code, ktype=2, num=280, autype=3 if code == "US.TEST" else 0)
            for code in self.data
        ])
        self.assertEqual(result["benchmark"], "标普500指数")
        expected = {"1m": ("2025-01-28", 50), "3m": ("2024-11-27", -25),
                    "6m": ("2024-08-28", 100), "1y": ("2024-02-28", 500)}
        for period, (day, change) in expected.items():
            item = result["ranges"][period]
            self.assertFalse(item["partial"])
            self.assertEqual(item["points"][0], dict(date=day, stock=0, industry=0, benchmark=0))
            self.assertEqual(item["points"][-1]["stock"], change)
        self.assertEqual(result["ranges"]["1m"]["points"][-1],
                         dict(date="2025-02-28", stock=50, industry=-10, benchmark=5))

    def test_hk_new_listing_uses_actual_common_days_and_latest_intraday_bar(self):
        self.data["HK.09888"] = feed("HK.09888", [(20250109, 20), (20250110, 1), (20250113, 21)])
        self.data["HK.LIST23360"] = feed("HK.LIST23360", [(20250108, 100), (20250109, 40), (20250113, 42)])
        self.data["HK.800000"] = feed("HK.800000", [("20250109", 50), ("20250113", 49)])
        with patch.object(trend, "datetime", wraps=datetime) as clock:
            zone = ZoneInfo("Asia/Hong_Kong")
            clock.now.return_value = datetime(2025, 1, 13, 10, tzinfo=zone)
            result = trend.fetch("09888.HK", "HK.LIST23360")
            clock.now.assert_called_once_with(zone)
        self.assertEqual(result["benchmark"], "恒生指数")
        short = result["ranges"]["1m"]
        self.assertTrue(short["partial"])
        self.assertEqual(short["points"], [
            dict(date="2025-01-09", stock=0, industry=0, benchmark=0),
            dict(date="2025-01-13", stock=5, industry=5, benchmark=-2),
        ])
        for key in ("3m", "6m", "1y"):
            self.assertEqual(result["ranges"][key]["points"], [])

    def test_missing_or_incomplete_benchmark_does_not_shorten_or_fill_history(self):
        for absent in (TimeoutError(), ValueError(), {}, feed("US.WRONG", [(20250128, 5), (20250228, 6)]),
                       feed("US..SPX", [(20240228, 1), (20250228, 2)])):
            self.data["US..SPX"] = absent
            result = trend.fetch("TEST.US", "US.LIST2004")
            self.assertEqual(result["benchmark"], "")
            points = result["ranges"]["1y"]["points"]
            self.assertEqual(len(points), 6)
            self.assertTrue(all("benchmark" not in p for p in points))

    def test_rejects_wrong_markets_and_untrusted_board_codes_before_requests(self):
        for symbol, board in (("600000.XSHG", "HK.LIST123"), ("100.HSI", "HK.LIST123"),
                              ("09888.HK", "US.LIST2004"), ("TEST.US", "US.AAPL"),
                              ("TEST.US", "US.LIST123/xyz"), ("TEST.US", "US.LIST"), ("TEST.US", None)):
            with self.assertRaises(ValueError):
                trend.fetch(symbol, board)
        self.read.assert_not_called()

    def test_rejects_malformed_or_disjoint_required_series(self):
        a, b = 20250128, 20250228
        bad = [[(a, 10), (b, v)] for v in (0, -1, float("inf"), float("nan"), True, "1")]
        bad += [[(a, 1), (a, 1)], [(b, 1), (a, 1)], [(a, 1), (20250229, 2)],
                [(a, 1), (20990101, 2)], [(20250127, 2), (a, 1)]]
        for doc in [feed("US.TEST", items) for items in bad] + [feed("US.OTHER", [(a, 1), (b, 2)])]:
            self.data["US.TEST"] = doc
            with self.assertRaises(ValueError):
                trend.fetch("TEST.US", "US.LIST2004")


if __name__ == "__main__":
    unittest.main()
