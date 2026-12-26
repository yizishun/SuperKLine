"""Synthetic public quote contracts for the Shanghai/Shenzhen market tab."""

import asyncio
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import market_breadth as market


def document(url, _referer):
    if "eastmoney" in url:
        stamp = datetime(2025, 1, 6, 10, 1, tzinfo=market.ZONE).timestamp()
        return dict(rc=0, data=dict(diff=[
            dict(f12="399107", f13=0, f124=stamp, f104=10, f105=2, f106=4, f6=900),
            dict(f12="000002", f13=1, f124=stamp, f104=6, f105=8, f106=3, f6=600)]))
    if "10jqka" in url:
        return dict(status_code=0, data=dict(date="20250106",
                    limit_up_count=dict(today=dict(num=2, history_num=8)), limit_down_count=dict(today=dict(num=0))))
    code = url.split("=")[-1]
    current = ["0959 10 20 150", "1000 10 30 300"]
    if code.startswith("sh"):
        current.append("1001 10 50 600")
    return dict(code=0, data={code: dict(qt={code: ["", "", code[2:]]}, data=[
        dict(date="20250106", data=current),
        dict(date="20250103", data=["1000 10 15 160", "1500 10 50 700"])])})


class MarketBreadthTests(unittest.TestCase):
    def setUp(self):
        self.cache = patch.object(market, "_cache", None)
        self.cache.start()
        self.addCleanup(self.cache.stop)

    def test_same_minute_and_trading_day_across_weekend_and_concurrent_refresh(self):
        async def load():
            return await asyncio.gather(*(market.snapshot(refresh=True) for _ in range(5)))

        with patch.object(market, "_read", side_effect=document) as read:
            items = asyncio.run(load())
            self.assertEqual(items[0], dict(ok=True, date="2025-01-06", time="10:01", up=16, down=10, flat=7,
                                             limitUp=2, limitDown=0, amount=600, amountTime="10:00",
                                             previousDate="2025-01-03", previousAmount=320))
            self.assertEqual(read.call_count, 4)
            items[0]["amount"] = 0
            self.assertEqual(asyncio.run(market.snapshot(refresh=True))["amount"], 600)
            self.assertEqual(read.call_count, 4)
            market._cache = (market._cache[0] - 12, market._cache[1])
            asyncio.run(market.snapshot())
            self.assertEqual(read.call_count, 4)
            asyncio.run(market.snapshot(refresh=True))
            self.assertEqual(read.call_count, 8)

    def test_no_comparison_with_mismatched_sessions_or_minutes(self):
        today = {"2025-01-06": {"0959": 55}}
        sh = dict(today, **{"2025-01-03": {"0959": 43}})
        for other in [today, dict(today, **{"2025-01-03": {"1500": 83}}),
                      dict(today, **{"2025-01-02": {"0959": 88}})]:
            result = market._turnover(sh, other)
            self.assertEqual(result["amount"], 110)
            self.assertNotIn("previousAmount", result)
        self.assertIsNone(market._turnover(sh, {"2025-01-03": {"0959": 40}}))

    def test_partial_failure_does_not_mix_dates_or_estimate_limit_counts(self):
        def partial(url, ref):
            if "gtimg" in url:
                raise TimeoutError
            doc = document(url, ref)
            if "10jqka" in url:
                doc["data"]["date"] = "20250103"
            return doc

        with patch.object(market, "_read", side_effect=partial):
            result = asyncio.run(market.snapshot())
            self.assertTrue(result["ok"])
            self.assertEqual(result["amount"], 1500)
            self.assertIsNone(result["previousAmount"])
            self.assertIsNone(result["limitUp"])
            self.assertIsNone(result["limitDown"])

    def test_wrong_indices_and_invalid_numbers_are_not_merged(self):
        def invalid(url, ref):
            doc = document(url, ref)
            if "eastmoney" in url:
                doc["data"]["diff"][0]["f12"] = "399001"
            if "gtimg" in url:
                next(iter(doc["data"].values()))["data"][0]["data"][0] = "0959 10 20 NaN"
            return doc

        with patch.object(market, "_read", side_effect=invalid):
            result = asyncio.run(market.snapshot())
            self.assertTrue(result["ok"])
            self.assertEqual(result["limitUp"], 2)
            self.assertIsNone(result["up"])
            self.assertIsNone(result["amount"])

    def test_all_sources_offline_is_failure_not_zero_counts(self):
        with patch.object(market, "_read", side_effect=TimeoutError) as read:
            for _ in range(2):
                result = asyncio.run(market.snapshot())
                self.assertFalse(result["ok"])
                self.assertIsNone(result["up"])
                self.assertIsNone(result["amount"])
            self.assertEqual(read.call_count, 4)
