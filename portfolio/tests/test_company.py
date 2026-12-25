"""Deterministic issuer, revenue period, and partial-failure tests."""
import asyncio
import gzip
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import company


def segment(name, ratio, kind="2", date="2025-06-30"):
    return dict(SECUCODE="600000.SH", MAINOP_TYPE=kind, ITEM_NAME=name, REPORT_DATE=date,
                MBI_RATIO=ratio, MAIN_BUSINESS_INCOME=100, GROSS_RPOFIT_RATIO=None)


class CompanyTests(unittest.TestCase):
    def setUp(self):
        company._cache.clear()
        self.addCleanup(company._cache.clear)

    def test_each_breakdown_uses_its_own_latest_date_and_excludes_subtotals(self):
        doc = {"zygcfx": [
            segment("旧产品", 1, date="2024-12-31"), segment("其他", .2),
            segment("其中:其他", .2), segment("国内", 1, "3", "2024-12-31"),
            segment("主营", .79), segment("之前", 1, date="2024-06-30"),
        ]}
        groups = company._business(doc, "600000.SH")["groups"]
        self.assertEqual(list(groups), ["product", "region"])
        self.assertEqual(groups["region"]["date"], "2024-12-31")
        self.assertEqual(groups["product"]["date"], "2025-06-30")
        self.assertEqual([r["name"] for r in groups["product"]["rows"]], ["主营", "其他"])
        self.assertEqual(groups["product"]["rows"][0]["share"], .79)
        self.assertIsNone(groups["product"]["rows"][0]["margin"])

    def test_mismatched_and_invalid_responses(self):
        with self.assertRaises(ValueError):
            company._business([], "600000.SH")
        with self.assertRaises(ValueError):
            company._business({"zygcfx": [segment("错股", 1)]}, "600001.SH")
        for v in ("NaN", "Infinity"):
            with self.assertRaises(ValueError):
                company._business({"zygcfx": [segment("产品", v)]}, "600000.SH")
        with self.assertRaises(ValueError):
            company._caps({"result": {"data": [{"SECUCODE": "600000.SH"}]}}, "600000.SH")

    def test_gzip_and_profile(self):
        raw = json.dumps({"result": {"data": [dict(SECUCODE="600000.SH", ORG_NAME="示例公司",
            MAIN_BUSINESS="主营业务", PRODUCT_NAME="产品A、产品A、产品B", LISTING_DATE="2020-05-01 00:00:00")]}})
        with patch.object(company, "urlopen", return_value=io.BytesIO(gzip.compress(raw.encode()))) as url:
            profile = company._request("profile", "600000.SH")
            self.assertEqual(profile["business"], "主营业务")
            self.assertEqual(profile["products"], "产品A、产品B")
            self.assertEqual(profile["listed"], "2020-05-01")
            self.assertIn("600000.SH", url.call_args.args[0].full_url)

    def test_cache_and_refresh_preserve_only_same_symbol_data(self):
        def provider(section, code):
            if section == "caps":
                raise TimeoutError
            return {"code": code}

        with patch.object(company, "_request", side_effect=provider) as read:
            for symbol in ("510300.XSHG", "159919.XSHE", "000001.XSHG", "600000.XSHE", None):
                self.assertFalse(asyncio.run(company.fetch(symbol))["ok"])
            read.assert_not_called()
            first = asyncio.run(company.fetch("600000.XSHG"))
            self.assertEqual(first["failed"], ["caps"])
            self.assertTrue(first["ok"])
            self.assertEqual(read.call_count, 3)
            asyncio.run(company.fetch("600000.XSHG"))
            self.assertEqual(read.call_count, 4)
            read.side_effect = TimeoutError
            second = asyncio.run(company.fetch("600000.XSHG", refresh=True))
            self.assertEqual(second["profile"], first["profile"])
            self.assertCountEqual(second["stale"], ["profile", "business"])
            self.assertFalse(asyncio.run(company.fetch("000001.XSHE"))["ok"])

    def test_single_quarters_require_adjacent_reports_and_preserve_losses_and_zero(self):
        def report(day, amount):
            return dict(SECUCODE="600000.SH", REPORT_DATE=day, CURRENCY="CNY", PARENTNETPROFIT=amount,
                        NETCASH_OPERATE_PK=amount, ZCFZL=50, ROEJQ=9)
        rows = [report("2025-03-31", 4), report("2024-12-31", 6), report("2024-09-30", 8),
                report("2024-03-31", 0)]
        periods = company._reports({"result": {"data": rows}}, "600000.SH")
        self.assertEqual([r["cash"] for r in periods["quarterly"]], [0, None, -2, 4])
        self.assertEqual([r["profit"] for r in periods["cumulative"]], [0, 8, 6, 4])
        self.assertEqual(periods["annual"][0]["profit"], 6)
        self.assertEqual(periods["quarterly"][2]["debt"], 50)
        self.assertNotIn("roe", periods["quarterly"][0])
        self.assertEqual(periods["annual"][0]["roe"], 9)
        with self.assertRaises(ValueError):
            company._reports({"result": {"data": rows * 2}}, "600000.SH")

    def test_dividend_uses_ex_dates_per_ten_shares_and_accounts_for_bonus_shares(self):
        def dist(day, amount, shares=0):
            return dict(SECUCODE="600000.SH", EX_DIVIDEND_DATE=day, PRETAX_BONUS_RMB=amount, BONUS_IT_RATIO=shares)
        doc = {"result": {"data": [dist(None, 100), dist("2024-02-01", 10), dist("2024-01-01", 20),
                                   dist("2025-01-01", 5, 5), dist("2025-01-02", 70)]}}
        events = company._dividends(doc, "600000.SH")
        history = dict(date="2025-01-01", close=20)
        result = company._dividend_yield(history, events)
        self.assertEqual(result, dict(perShare=1, percent=5))
        self.assertIsNone(company._dividend_yield(history, []))
        self.assertIsNone(company._dividend_yield(dict(history, close=None), events))

    def test_peers_exclude_self_and_nonpositive_multiples_and_reject_partial_samples(self):
        def stock(code, pe, pb):
            return dict(SECUCODE=code, BOARD_CODE="012", TRADE_DATE="2024-12-31", PE_TTM=pe, PB_MRQ=pb)
        rows = [stock("600000.SH", 80, 4), stock("600001.SH", -5, 3), stock("600002.SH", 8, 1),
                stock("600003.SH", 10, None)]
        result = dict(data=rows, count=4)
        with patch.object(company, "_query", return_value={"result": result}):
            stats = company._peers("600000.SH", "012", "2024-12-31")
            self.assertEqual(stats["pe"], dict(count=2, median=9))
            self.assertEqual(stats["pb"], dict(count=2, median=2))
            self.assertIsNone(stats["ps"]["median"])
            result["count"] = 5
            with self.assertRaises(ValueError):
                company._peers("600000.SH", "012", "2024-12-31")
            result["count"] = 4
            with self.assertRaises(ValueError):
                company._peers("600000.SH", "012", "2024-12-30")

    def test_valuation_failure_and_cache_are_scoped_by_board_and_date(self):
        latest = dict(SECUCODE="600000.SH", TRADE_DATE="2024-12-30", BOARD_CODE="012", PE_TTM=12)
        def query(report, condition, *_):
            if report == "RPT_SHAREBONUS_DET":
                raise TimeoutError
            if "BOARD_CODE" in condition:
                if latest["TRADE_DATE"] == "2024-12-31":
                    raise TimeoutError
                return {"result": dict(count=1, data=[dict(latest, SECUCODE="600001.SH")])}
            return {"result": {"data": [latest, dict(latest, TRADE_DATE="2024-12-27")]}}
        with patch.object(company, "_query", side_effect=query):
            first = asyncio.run(company.fetch("600000.XSHG", page="valuation"))
            self.assertEqual(first["failed"], ["dividends"])
            self.assertEqual(first["peers"]["pe"]["median"], 12)
            self.assertEqual(first["history"]["points"][0]["date"], "2024-12-27")
            latest["TRADE_DATE"] = "2024-12-31"
            second = asyncio.run(company.fetch("600000.XSHG", page="valuation", refresh=True))
            self.assertTrue(second["ok"])
            self.assertNotIn("peers", second)
            self.assertCountEqual(second["failed"], ["dividends", "peers"])

    def test_interim_holder_updates_do_not_replace_regular_report_or_float(self):
        code, day = "600000.SH", "2024-09-30"
        top = dict(SECUCODE=code, END_DATE=day, HOLDER_RANK=1, HOLDER_NAME="示例", HOLD_NUM=200,
                   HOLD_NUM_RATIO=20, FREE_HOLDNUM_RATIO=30, HOLD_NUM_CHANGE="-12")
        snapshot = dict(sdgd_date=[dict(SECUCODE=code, END_DATE=day, IS_REPORTDATE="1")],
                        sdgd=[dict(top, END_DATE="2024-10-20", HOLDER_NAME="临时")], sdltgd=[top],
                        gdrs=[dict(SECUCODE=code, END_DATE="2024-10-20", HOLDER_TOTAL_NUM=300, TOTAL_NUM_RATIO=0)])
        with patch.object(company, "_read", side_effect=[snapshot, {"sdgd": [top]}]) as read:
            owners = asyncio.run(company.fetch("600000.XSHG", page="ownership"))["ownership"]
            self.assertIn("PageSDGD?code=SH600000&date=2024-09-30", read.call_args.args[0])
            self.assertEqual(owners["date"], day)
            self.assertEqual(owners["top"][0]["ratio"], 20)
            self.assertEqual(owners["free"][0]["ratio"], 30)
            self.assertEqual(owners["top"][0]["change"], -12)
            self.assertEqual(owners["counts"][0]["change"], 0)
        with patch.object(company, "_read", side_effect=[snapshot, TimeoutError]):
            refreshed = asyncio.run(company.fetch("600000.XSHG", page="ownership", refresh=True))
            self.assertEqual(refreshed["stale"], ["top"])
            self.assertEqual(refreshed["ownership"]["top"][0]["name"], "示例")
        with self.assertRaises(ValueError):
            company._leaders(snapshot, code, "sdgd", day)

    def test_reverse_lookup_keeps_only_listed_etfs_and_checks_period_and_coverage(self):
        first = dict(SECUCODE="600000.SH", REPORT_DATE="2024-09-30")
        def fund(code, name, venue):
            return dict(first, HOLDER_CODE=code, HOLDER_NAME=name, FUND_DERIVECODE=code+"."+venue,
                        NETVALUE_RATIO=2.7, TOTAL_SHARES=400, HOLD_VALUE=3900)
        rows = [fund("530000", "示例ETF", "SH"), fund("159999", "示例ETF", "SZ"),
                fund("510000", "示例ETF联接", "SH"), fund("159000", "示例ETF", "OF"),
                fund("510001", "普通基金", "SH"), fund("510002", "示例ETF", "SZ")]
        rows[1]["NETVALUE_RATIO"] = None
        def query(*args, **kwargs):
            if args[2] == "REPORT_DATE":
                return {"result": dict(data=[first])}
            self.assertIn("2024-09-30", args[1])
            return {"result": dict(data=rows, count=6)}
        with patch.object(company, "_query", side_effect=query):
            funds = company._related("600000.SH")["rows"]
            self.assertEqual([v["symbol"] for v in funds], ["530000.XSHG", "159999.XSHE"])
            self.assertEqual(funds[0]["weight"], 2.7)
            self.assertIsNone(funds[1]["weight"])
            rows[0]["REPORT_DATE"] = "2024-06-30"
            with self.assertRaises(ValueError):
                company._related("600000.SH")
            rows.pop(0)
            with self.assertRaises(ValueError):
                company._related("600000.SH")
        with patch.object(company, "_query", return_value={"code": 9201, "result": None}):
            self.assertEqual(company._related("600000.SH")["rows"], [])
