"""Synthetic, offline sector data. No account or brokerage inputs."""

import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import sector


DAY, PREV = "2024-04-08", "2024-04-03"
BASE, Q1, FY = "2023-04-07", "2024-03-31", "2023-12-31"
A, B = "600000.XSHG", "000001.XSHE"


def document(*rows):
    return dict(result=dict(count=len(rows), data=list(rows)))


def snapshot(live=False):
    def stock(code, industry, change, cap):
        return dict(symbol=code, name="示例", close=12, cap=cap, change=change,
                    dayChange=change, amount=200 if change is not None else None, industry=industry)
    stocks = [stock(A, "甲", 3, 200), stock(B, "甲", -1, 100), stock("600002.XSHG", "乙", 2, 400),
              stock("600003.XSHG", "丙", 1, 500), stock("600004.XSHG", "丁", None, 300),
              stock("600005.XSHG", "未分类", 4, 250)]
    industries = []
    for industry in ("甲", "乙", "丙", "丁", "未分类"):
        group = [r for r in stocks if r["industry"] == industry]
        industries.append(dict(name=industry, cap=sum(r["cap"] for r in group),
                               **sector.market._summary(group, "change")))
    return dict(stocks=stocks, industries=industries, date=DAY, baseDate=PREV,
                time="10:00" if live else "", live=live, source="样本", stale=False)


def valuations(day):
    def row(code, pe, pb):
        return dict(SECUCODE=code, TRADE_DATE=day, BOARD_NAME="甲", BOARD_CODE="016000",
                    PE_TTM=pe, PB_MRQ=pb)
    return document(row("600000.SH", -10, .5), row("000001.SZ", 22, 1.5))


def statement(code, period, growth):
    return dict(SECUCODE=code, REPORT_DATE=period, NOTICE_DATE=DAY, CURRENCY="CNY",
                TOTALOPERATEREVETZ=growth, PARENTNETPROFITTZ=-2, ROEJQ=0, XSMLL=None)


def query(report, condition, sort, size, *, columns):
    if report == sector.market._REPORT:
        return valuations(PREV if PREV in condition else DAY)
    if report == "RPT_F10_FINANCE_MAINFINADATA":
        if Q1 in condition:
            return document(statement("600000.SH", Q1, 50))
        if FY in condition:
            return document(statement("600000.SH", FY, 3), statement("000001.SZ", FY, 4))
    raise AssertionError("Unexpected feed")


class SectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sector._cache.clear()
        self.addCleanup(sector._cache.clear)
        self.snapshot = snapshot()
        self.market = patch.object(sector.market, "snapshot", return_value=self.snapshot).start()
        self.query = patch.object(sector.company, "_query", side_effect=query).start()
        self.annual = patch.object(sector.sector_trend, "annual").start()
        self.annual.return_value = dict(ok=True, date=DAY, baseDate=BASE, stale=False, changes={A: -5.123456})
        self.addCleanup(patch.stopall)

    async def test_invalid_and_unclassified_securities_never_query_peer_data(self):
        for symbol in ("510300.XSHG", "600000.XSHE", None):
            self.assertFalse((await sector.fetch(symbol))["ok"])
        self.assertFalse((await sector.fetch(A, page="unknown"))["ok"])
        self.market.assert_not_called()
        for symbol in ("600005.XSHG", "600001.XSHG"):
            self.assertFalse((await sector.fetch(symbol))["ok"])
        self.market.side_effect = TimeoutError
        self.assertFalse((await sector.fetch(A))["ok"])
        self.query.assert_not_called()

    async def test_overview_reuses_day_snapshot_and_last_published_multiples(self):
        self.market.return_value = snapshot(live=True)
        result = await sector.fetch(A)
        self.assertTrue(result["ok"])
        self.assertEqual((result["date"], result["valuationDate"], result["time"]), (DAY, PREV, "10:00"))
        self.assertEqual((result["industry"], result["board"]), ("甲", "016000"))
        summary = result["summary"]
        self.assertEqual((summary["rank"], summary["rankCount"], summary["change"]), (2, 3, 1))
        self.assertEqual((summary["cap"], summary["up"], summary["down"], summary["amount"]), (300, 1, 1, 400))
        self.assertEqual((summary["pe"], summary["peCount"], summary["pb"], summary["pbCount"]), (22, 1, 1, 2))
        self.assertEqual([r["symbol"] for r in result["rows"]], [A, B])
        self.assertEqual(result["rows"][0]["pe"], -10)
        self.assertNotIn("roe", result["rows"][0])
        self.assertNotIn("pe", self.market.return_value["stocks"][0])
        self.assertNotIn("rank", self.market.return_value["industries"][0])
        self.assertIn(PREV, self.query.call_args.args[1])
        self.query.assert_called_once()
        self.annual.assert_not_awaited()

    async def test_common_financial_period_and_same_returns_as_chart(self):
        result = await sector.fetch(A, page="peers")
        self.assertEqual(result["failed"], [])
        self.assertEqual((result["reportDate"], result["reportCount"], result["yearBaseDate"]), (FY, 2, BASE))
        first, second = result["rows"]
        self.assertEqual((first["revenueYoY"], first["profitYoY"], first["margin"], first["roe"]), (3, -2, None, 0))
        self.assertEqual(result["yearDate"], DAY)
        self.assertEqual(first["yearChange"], -5.123456)
        self.assertIsNone(second["yearChange"])
        self.assertEqual(second["revenueYoY"], 4)
        self.assertEqual(self.query.call_count, 3)
        self.annual.assert_awaited_once_with("016000", refresh=False)
        json.dumps(result, allow_nan=False)

    async def test_annual_uses_completed_session_even_if_quote_is_missing(self):
        self.snapshot.update(live=True, time="11:00")
        self.snapshot["stocks"][0].update(close=None, change=None)
        self.annual.return_value.update(date=PREV, baseDate="2023-04-03", stale=True, changes={A: 0, B: None})
        result = await sector.fetch(A, page="peers", refresh=True)
        self.annual.assert_awaited_once_with("016000", refresh=True)
        self.assertEqual((result["date"], result["yearDate"], result["yearBaseDate"]), (DAY, PREV, "2023-04-03"))
        self.assertTrue(result["stale"])
        self.assertEqual([r["yearChange"] for r in result["rows"]], [0, None])

    async def test_concurrent_peers_share_public_batches(self):
        one, two = await asyncio.gather(sector.fetch(A, page="peers"), sector.fetch(B, page="peers"))
        self.assertEqual(one["rows"], two["rows"])
        self.assertEqual(self.query.call_count, 3)
        await sector.fetch(A, page="peers")
        self.assertEqual(self.query.call_count, 3)

    async def test_reporting_season_leaves_non_reporters_blank(self):
        members = {A, B, "600002.XSHG", "600003.XSHG", "600004.XSHG"}
        self.query.side_effect = None
        self.query.return_value = document(*(statement(f"60000{i}.SH", Q1, 0) for i in (0, 2, 3, 4)))
        period, values, stale = await sector._financials(DAY, members, False)
        self.assertEqual((period, len(values), stale), (Q1, 4, False))
        self.assertNotIn(B, values)
        self.query.assert_called_once()

    async def test_stale_fallback_never_crosses_dates(self):
        await sector.fetch(A, page="peers")
        self.query.side_effect = TimeoutError
        cached = await sector.fetch(B, page="peers", refresh=True)
        self.assertTrue(cached["stale"])
        self.assertEqual((cached["failed"], cached["valuationDate"], cached["reportDate"]), ([], DAY, FY))
        self.annual.reset_mock()
        self.snapshot.update(date="2024-04-09", baseDate=DAY)
        degraded = await sector.fetch(A, page="peers")
        self.assertTrue(degraded["ok"])
        self.assertCountEqual(degraded["failed"], ["year", "valuation", "financials"])
        self.assertEqual((degraded["reportDate"], degraded["valuationDate"], degraded["yearBaseDate"]), ("", "", ""))
        row = degraded["rows"][0]
        self.assertEqual((row["close"], row["pe"], row["roe"], row["yearChange"]), (12, None, None, None))
        self.annual.assert_not_awaited()

    async def test_annual_failures_leave_quote_and_financials_intact(self):
        self.annual.side_effect = [dict(ok=False), TimeoutError, dict(ok=True, baseDate=DAY, date=BASE, changes={})]
        for _ in range(3):
            result = await sector.fetch(B, page="peers")
            self.assertEqual(result["failed"], ["year"])
            self.assertEqual((result["reportDate"], result["yearBaseDate"], result["yearDate"]), (FY, "", ""))
            self.assertEqual(result["rows"][0]["close"], 12)
            self.assertIsNone(result["rows"][0]["yearChange"])

    async def test_board_missing_skips_annual(self):
        doc = valuations(DAY)
        for row in doc["result"]["data"]:
            row["BOARD_CODE"] = None
        self.query.side_effect = lambda *a, **kw: doc if a[0] == sector.market._REPORT else query(*a, **kw)
        result = await sector.fetch(B, page="peers")
        self.assertEqual(result["failed"], ["year"])
        self.assertEqual(result["valuationDate"], DAY)
        self.annual.assert_not_awaited()

    def test_validate_dates_and_complete_pages(self):
        self.query.side_effect = None
        self.query.return_value = valuations(PREV)
        with self.assertRaises(ValueError):
            sector._valuations(DAY)
        self.query.return_value = valuations(DAY)
        self.query.return_value["result"]["count"] += 1
        with self.assertRaises(ValueError):
            sector._valuations(DAY)
        report = statement("600000.SH", FY, 2)
        for bad in [dict(report, CURRENCY="USD"), dict(report, NOTICE_DATE="2024-04-09"),
                    dict(report, REPORT_DATE=Q1)]:
            self.query.return_value = document(bad)
            with self.assertRaises(ValueError):
                sector._reports(FY, DAY)
