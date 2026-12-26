"""Synthetic holdings only. Validate disclosure boundaries, attribution and degradation."""

import asyncio
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import exposure


STOCK = "600000.XSHG"
OTHER = "000001.XSHE"
FUND = "510300.XSHG"
SECOND = "159919.XSHE"
DAY = "2025-06-30"


def position(symbol, value):
    return dict(symbol=symbol, name="示例" + symbol[:6], value=value)


def basket(*parts):
    return dict(source="测试", date=DAY, rows=[
        dict(symbol=symbol, name="示例股票", weight=weight) for symbol, weight in parts])


class ExposureTests(unittest.TestCase):
    def setUp(self):
        for cache in (exposure._cache.clear, exposure.etf._profile.cache_clear, exposure.etf._report.cache_clear):
            cache()
            self.addCleanup(cache)

    def test_direct_and_multiple_funds_share_one_equity_without_double_counting(self):
        items = [position(FUND, 40000), position(SECOND, 30000), position(STOCK, 10000), position("160001.XSHE", 20000)]
        data = {FUND: basket((STOCK, 15), (OTHER, 5)), SECOND: basket((STOCK, 3), (OTHER, None)),
                None: (DAY, {STOCK: "行业甲"})}
        result = exposure._aggregate(items, data)
        self.assertEqual(result["total"], 100000)
        self.assertEqual(result["direct"], 10000)
        self.assertEqual(result["indirect"], 8900)
        self.assertEqual(result["uncovered"], 81100)
        self.assertEqual(result["coverage"], 18.9)
        self.assertEqual([row["symbol"] for row in result["stocks"]], [STOCK, OTHER])
        first = result["stocks"][0]
        self.assertEqual(first["weight"], 16.9)
        self.assertEqual(first["name"], items[2]["name"])
        self.assertEqual(first["value"], 16900)
        self.assertEqual([s["value"] for s in first["sources"]], [6000, 900])
        self.assertEqual(result["industries"], [dict(name="行业甲", weight=16.9, value=16900)])
        self.assertEqual(result["industryCoverage"], 16.9)
        self.assertEqual(result["funds"][-1]["status"], "unsupported")
        self.assertEqual(result["funds"][0]["coverage"], 20)
        self.assertEqual(result["funds"][1]["uncovered"], 29100)

    def test_cash_substitution_overages_are_capped_only_downwards(self):
        items = [position(FUND, 10000)]
        result = exposure._aggregate(items, {FUND: basket((STOCK, 50.2), (OTHER, 50.2))})
        self.assertEqual(result["coverage"], 100)
        self.assertEqual(result["uncovered"], 0)
        self.assertEqual(result["funds"][0]["rawCoverage"], 100.4)
        self.assertAlmostEqual(result["stocks"][0]["value"], 5000)
        self.assertAlmostEqual(result["stocks"][0]["sources"][0]["weight"], 50)
        for malformed in (basket((STOCK, 101.5)), basket((STOCK, 1), (STOCK, 5)),
                          basket((STOCK, -1)), basket((OTHER, float("nan"))), basket((FUND, 10))):
            result = exposure._aggregate(items, {FUND: malformed})
            self.assertEqual(result["funds"][0]["status"], "unavailable")
            self.assertEqual(result["uncovered"], 10000)
            self.assertEqual(result["stocks"], [])

    def test_public_report_and_market_directory_match_locally_and_cache_only_public_data(self):
        def feed(url):
            self.assertNotIn("示例", url)
            self.assertNotIn("600000", url)
            if "pingzhongdata" in url:
                return 'var fS_name="测试ETF";var fS_code="510300";'.encode()
            return json.dumps(dict(Success=True, Expansion=DAY,
                                   Datas=dict(fundStocks=[dict(GPDM="600000", NEWTEXCH="1", GPJC="测试", JZBL=14.5)]))).encode()

        def industry(url, referer):
            query = parse_qs(urlparse(url).query)
            self.assertNotIn("600000", url)
            self.assertNotIn("510300", url)
            if query["columns"] == ["TRADE_DATE"]:
                return {"result": {"data": [{"TRADE_DATE": DAY}]}}
            return {"result": dict(count=1, data=[dict(SECUCODE="600000.SH", TRADE_DATE=DAY, BOARD_NAME="银行")])}

        with patch.object(exposure.etf, "_read", side_effect=feed) as funds, \
             patch.object(exposure.company, "_read", side_effect=industry) as directory, \
             patch.object(exposure.etf, "_quotes", side_effect=AssertionError):
            first = asyncio.run(exposure.analyze([position(FUND, 1000)]))
            second = asyncio.run(exposure.analyze([position(FUND, 5000)]))
            self.assertEqual(first["industryDate"], DAY)
            self.assertEqual(first["industries"][0]["name"], "银行")
            self.assertEqual(first["indirect"], 145)
            self.assertEqual(second["indirect"], 725)
            self.assertEqual(funds.call_count, 2)
            self.assertEqual(directory.call_count, 2)
            asyncio.run(exposure.analyze([position(FUND, 1000)], refresh=True))
            self.assertEqual(directory.call_count, 4)

    def test_unpriced_daily_basket_falls_back_whole_without_mixing_dates(self):
        now = exposure.datetime.now(exposure.cn_quotes.ZONE)
        raw = dict(date=now.date().isoformat(), source="嘉实基金", nav=500, rows=[
            dict(symbol=STOCK, name="样本", shares=100)])
        with patch.object(exposure.etf, "_profile", return_value="嘉实示例ETF"), \
             patch.object(exposure.etf, "_daily", return_value=raw), \
             patch.object(exposure.etf, "_quotes", return_value={}), \
             patch.object(exposure.etf, "_report", return_value=basket((OTHER, 3))):
            chosen = exposure._weights(SECOND, now)
            self.assertEqual(chosen["date"], DAY)
            self.assertEqual(chosen["rows"][0]["symbol"], OTHER)

    def test_slow_or_empty_fund_and_failed_industry_do_not_erase_direct_exposure(self):
        def slow(symbol, now):
            if symbol == FUND:
                time.sleep(.15)
            return basket()
        with patch.object(exposure, "_weights", side_effect=slow), \
             patch.object(exposure, "_industries", side_effect=TimeoutError), \
             patch.object(exposure, "_TIMEOUT", .06):
            items = [position(STOCK, 6000), position(FUND, 3000), position(SECOND, 1000)]
            result = asyncio.run(exposure.analyze(items))
            self.assertEqual(result["industryCoverage"], 0)
            self.assertEqual(result["coverage"], 60)
            self.assertEqual(result["uncovered"], 4000)
            self.assertEqual([f["status"] for f in result["funds"]], ["unavailable", "empty"])

    def test_invalid_or_empty_positions_never_call_feeds(self):
        with patch.object(exposure, "_public_data", side_effect=AssertionError):
            self.assertEqual(asyncio.run(exposure.analyze([]))["total"], 0)
            for items in ([position(STOCK, 10)] * 2, [position(FUND, -20)],
                          [position(STOCK, float("inf"))], [position("510300.XSHE", 10)]):
                with self.assertRaises(ValueError):
                    asyncio.run(exposure.analyze(items))
