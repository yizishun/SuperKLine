"""Public symbols, synthetic quantities and quotes only."""

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import etf


class EtfTest(unittest.TestCase):
    now = datetime(2025, 1, 10, 10, 30, tzinfo=etf.cn_quotes.ZONE)
    day = "2025-01-10"

    def test_identity_excludes_stocks_and_feeders(self):
        with patch.object(etf, "_read", side_effect=AssertionError):
            for symbol in ["600000.XSHG", "000001.XSHE", "159919.XSHG", "160001.XSHE", None]:
                self.assertFalse(etf.fetch(symbol)["etf"])
        text = 'var fS_name = "沪深300ETF嘉实";var fS_code = "159919";'
        self.assertTrue(etf._identity(text, "159919"))
        self.assertFalse(etf._identity(text.replace("嘉实", "联接"), "159919"))
        with self.assertRaises(ValueError):
            etf._identity(text, "159918")

    def test_profile_recovers_with_verified_quote_name(self):
        with patch.object(etf, "_read", side_effect=TimeoutError), \
             patch.object(etf.cn_quotes, "fetch_book", return_value={"name": "沪深300ETF嘉实"}) as quote:
            self.assertEqual(etf._profile("159919", self.now.date()), "沪深300ETF嘉实")
            quote.assert_called_once_with("159919.XSHE")

    def test_report_uses_disclosed_weights_and_excludes_foreign_venues(self):
        doc = {"Success": True, "Expansion": "2024-12-31", "Datas": {"fundStocks": [
            dict(GPDM="600000", GPJC="浦发银行", JZBL="3.56", NEWTEXCH="1"),
            dict(GPDM="00700", GPJC="腾讯控股", JZBL="5.00", NEWTEXCH="116")
        ]}}
        with patch.object(etf, "_read", return_value=json.dumps(doc).encode()):
            result = etf._report("510300", self.now.date())
        self.assertEqual(result["date"], "2024-12-31")
        self.assertEqual(result["rows"], [dict(symbol="600000.XSHG", name="浦发银行", weight=3.56)])

    def test_daily_basket_matches_quotes_by_code_and_day(self):
        doc = {"data": {
            "secondDate": self.day, "baseInfoContent": [{"label": "基金代码", "value": "510330"}],
            "firstContent": [{"label": "最小申购、赎回单位资产净值(单位:元)", "value": "10,000"}],
            "stockResponseList": [
                dict(stockCode="159900", stockName="申赎现金", shareNumber=None, listingMarket="深圳市场"),
                dict(stockCode="600000", stockName="浦发银行", shareNumber="100", listingMarket="上海市场"),
                dict(stockCode="000001", stockName="平安银行", shareNumber="200", listingMarket="深圳市场"),
                dict(stockCode="000002", stockName="万科A", shareNumber="0", listingMarket="深圳市场"),
            ],
        }}
        basket = etf._basket("510330", "华夏", self.day, doc)
        self.assertEqual(len(basket["rows"]), 3)
        with self.assertRaises(ValueError):
            etf._basket("510300", "华夏", self.day, doc)

        def line(ticker, stamp, code=None):
            fields = ["1", "test", code or ticker[2:], "10.50", "10"] + [""] * 25 + [stamp]
            return 'v_' + ticker + '="' + "~".join(fields) + '";'

        raw = "\n".join([line("sz000001", "20250109150000"), line("sz000002", "20250110103000"),
                         line("sh600000", "20250110103000"), line("sz000001", "20250110103000", "600000")])
        with patch.object(etf.cn_quotes.free_sources, "_http_get_text", return_value=raw):
            result = etf._snapshot(basket, self.now)
        bank, stale, zero = result["rows"]
        self.assertEqual(bank["weight"], 10)
        self.assertAlmostEqual(bank["change"], 5)
        self.assertAlmostEqual(bank["contribution"], 0.5)
        self.assertIsNone(stale["change"])
        self.assertIsNone(stale["weight"])
        self.assertIsNone(zero["contribution"])
        self.assertEqual(result["refresh_after"], 10)

    def test_harvest_and_duplicate_validation(self):
        row = dict(secucode="000001", secuname="平安银行", secuno="100.00", exchangeCode="102")
        doc = dict(pcf_info=[dict(FundID="159919", TradingDay="20250110", NAVperCU="10000")],
                   stock_info=[row])
        self.assertEqual(etf._basket("159919", "嘉实", self.day, doc)["rows"][0]["symbol"], "000001.XSHE")
        with self.assertRaises(ValueError):
            etf._basket("159919", "嘉实", "2025-01-09", doc)
        doc["stock_info"].append(row)
        with self.assertRaises(ValueError):
            etf._basket("159919", "嘉实", self.day, doc)

    def test_failed_daily_source_uses_labelled_report_and_missing_quotes_stay_blank(self):
        report = dict(date="2024-12-31", source="天天基金",
                      rows=[dict(symbol="600000.XSHG", name="浦发银行", weight=3.5)])
        with patch.object(etf, "_profile", return_value="沪深300ETF嘉实"), \
             patch.object(etf, "_daily", side_effect=TimeoutError), \
             patch.object(etf, "_report", return_value=report), \
             patch.object(etf.cn_quotes.free_sources, "_http_get_text", return_value=None):
            result = etf.fetch("159919.XSHE")
        self.assertFalse(result["daily"])
        self.assertEqual(result["date"], report["date"])
        self.assertIsNone(result["as_of"])
        self.assertEqual(result["rows"][0]["weight"], 3.5)
        self.assertIsNone(result["rows"][0]["contribution"])

    def test_directory_is_daily_and_excludes_feeders_and_unlisted_funds(self):
        rows = [["510330", "", "沪深300ETF华夏"], ["159919", "", "沪深300ETF嘉实"],
                ["510330", "", "沪深300ETF华夏"], ["159111", "", "某ETF联接"],
                ["000001", "", "场外ETF"], ["159222", "", "模拟基金"]]
        raw = ("\ufeffvar r = " + json.dumps(rows) + ";").encode()
        with patch.object(etf, "_read", return_value=raw) as read:
            with self.assertRaises(ValueError):
                read.return_value = raw + b"alert(1)"
                etf._directory(self.now.date())
            read.return_value = raw
            funds = etf._directory(self.now.date())
            self.assertEqual([r["symbol"] for r in funds], ["510330.XSHG", "159919.XSHE"])
            self.assertEqual(etf._directory(self.now.date()), funds)
            self.assertEqual(read.call_count, 2)

    def test_alternate_basket_venue_names(self):
        hx = {"data": {
            "secondDate": self.day, "baseInfoContent": [{"label": "基金代码", "value": "510330"}],
            "firstContent": [{"label": "最小申购、赎回单位资产净值", "value": "10000"}],
            "stockResponseList": [
                dict(stockCode="600000", stockName="浦发银行", shareNumber="100", listingMarket="上海证券交易所"),
                dict(stockCode="000001", stockName="平安银行", shareNumber="100", listingMarket="深圳证券交易所"),
            ],
        }}
        js = dict(pcf_info=[dict(FundID="159919", TradingDay="20250110", NAVperCU="10000")],
                  stock_info=[dict(secucode="600000", secuname="浦发银行", secuno="100", exchangeCode="XSHG"),
                              dict(secucode="000001", secuname="平安银行", secuno="100", exchangeCode="XSHE")])
        self.assertEqual(etf._basket("510330", "华夏", self.day, hx)["rows"],
                         etf._basket("159919", "嘉实", self.day, js)["rows"])

    def test_shanghai_53_funds_work_through_import_quotes_and_fund_profile(self):
        import huatai
        symbol = huatai.symbol("530000")
        self.assertEqual(symbol, "530000.XSHG")
        self.assertTrue(etf.cn_quotes.supports_symbol(symbol))
        with patch.object(etf, "_profile", return_value="示例ETF"):
            self.assertTrue(etf.fetch(symbol, profile=True)["etf"])
