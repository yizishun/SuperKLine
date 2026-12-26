"""Offline industry path checks using synthetic A shares and exchange dates."""

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import sector_trend as trend


BOARD = "016029"
A, B, C = "600000.XSHG", "000001.XSHE", "600001.XSHG"
END = date(2026, 3, 31)
DAYS = [date(2026, 2, 27), date(2026, 3, 2), END]
INDEX = dict(zip(DAYS, [1000, 1020, 1030]))
HISTORY = dict(zip(DAYS, [{A: 2, B: 3}, {A: 10, B: -10, C: 200}, {A: -10, B: 4, C: 3}]))


def raw(code, **values):
    row = dict(SECUCODE=code, TRADE_DATE=END.isoformat(), BOARD_NAME="示例行业",
               BOARD_CODE=BOARD, CHANGE_RATE=2)
    return {**row, **values}


class TrendTests(unittest.TestCase):
    def setUp(self):
        trend._cache.clear()
        self.addCleanup(trend._cache.clear)

    def test_daily_rebalancing_excludes_first_listing_day_and_uses_same_base(self):
        end, periods = trend._paths(A, HISTORY, INDEX)
        month = periods["1m"]
        self.assertEqual(end, END)
        self.assertFalse(month["partial"])
        self.assertEqual((month["minCount"], month["maxCount"], month["count"]), (2, 3, 3))
        self.assertEqual(month["points"], [
            dict(date="2026-02-27", stock=0, industry=0, benchmark=0),
            dict(date="2026-03-02", stock=10, industry=0, benchmark=2),
            dict(date="2026-03-31", stock=-1, industry=-1, benchmark=3)])
        self.assertTrue(all(not periods[p]["points"] for p in ("3m", "6m", "1y")))
        self.assertEqual(trend._target(date(2024, 2, 29), 12), date(2023, 2, 28))

    def test_new_listing_short_window_and_missing_session_are_not_full_months(self):
        _, spans = trend._paths(C, HISTORY, INDEX)
        self.assertTrue(spans["1m"]["partial"])
        self.assertEqual(spans["1m"]["points"][-1]["stock"], 3)
        # A missing index observation must not bridge two sessions while only
        # incorporating one session's stock return (and vice versa).
        for history, prices in [
            (HISTORY, {DAYS[0]: 1000, END: 1030}),
            ({DAYS[0]: HISTORY[DAYS[0]], END: HISTORY[END]}, INDEX),
        ]:
            self.assertFalse(trend._paths(A, history, prices)[1]["1m"]["points"])
        with self.assertRaises(ValueError):
            trend._paths("600009.XSHG", HISTORY, INDEX)

    def test_archive_rejects_wrong_industry_dates_duplicates_and_non_finite_rates(self):
        def universe(rows):
            return trend._universe(BOARD, DAYS[0], END, [(len(rows), 1, rows)])

        rows = [raw("600000.SH"), raw("920001.BJ"), raw("510300.SH"), raw("000001.SZ")]
        self.assertEqual(universe(rows), ("示例行业", {END: {A: 2, B: 2}}))
        for extra in (rows[0], raw("600001.SH", BOARD_CODE="012345"),
                      raw("600001.SH", TRADE_DATE="2026-04-01"), raw("600001.SH", CHANGE_RATE="nan")):
            with self.assertRaises(ValueError):
                universe([*rows, extra])
        with patch.object(trend.company, "_read", return_value={"result": dict(count=7, pages=1, data=rows)}):
            with self.assertRaises(ValueError):
                trend._page(BOARD, DAYS[0], END, 1)

    def test_only_finished_sessions_and_common_dates(self):
        now = datetime(2026, 3, 31, 11, tzinfo=trend.ZONE)
        yesterday = END - timedelta(days=1)
        with patch.object(trend.market_indices, "_history", return_value=([(yesterday, 100), (END, 101)], None)):
            self.assertEqual(trend._benchmark(now, yesterday), ("腾讯行情", {yesterday: 100}))
        end, _ = trend._paths(A, HISTORY, {**INDEX, END + timedelta(days=1): 1031})
        self.assertEqual(end, END)

    def test_earlier_outage_retains_recent_window(self):
        def response(board, start, end, page):
            if end < END:
                raise TimeoutError
            return 1, 1, [raw("600000.SH")]

        with patch.object(trend, "_page", side_effect=response):
            name, rows = asyncio.run(trend._archive(BOARD, None, END))
        self.assertEqual(name, "示例行业")
        self.assertEqual(rows, {END: {A: 2}})

    def test_cache_shared_across_peers_and_stale_refresh(self):
        async def run():
            return await asyncio.gather(trend.snapshot(A, BOARD), trend.snapshot(B, BOARD))

        async def fake(key, now, cutoff):
            return ("腾讯行情", INDEX) if key == "benchmark" else ("示例行业", HISTORY)

        with patch.object(trend, "_archive", side_effect=fake) as fetch:
            a, b = asyncio.run(run())
            self.assertEqual(fetch.call_count, 2)
            self.assertTrue(a["ok"] and b["ok"])
            self.assertNotEqual(a["ranges"]["1m"]["points"], b["ranges"]["1m"]["points"])
            self.assertEqual(asyncio.run(trend.snapshot(A, BOARD)), a)
            self.assertEqual(fetch.call_count, 2)
            fetch.side_effect = TimeoutError
            self.assertTrue(asyncio.run(trend.snapshot(A, BOARD, refresh=True))["stale"])
            trend._cache.clear()
            self.assertFalse(asyncio.run(trend.snapshot(A, BOARD))["ok"])

    def test_annual_reuses_chart_window_data_and_excludes_incomplete_peers(self):
        # March 30 was a Sunday in the preceding year.
        base = date(2025, 3, 28)
        end = date(2026, 3, 30)
        days = [base + timedelta(days=n) for n in range((end - base).days + 1)]
        prices = {d: 1000 for d in days if d.weekday() < 5}
        history = {d: {A: 0.15, B: -0.2, C: 1, "600003.XSHG": 1} for d in prices}
        del history[base][C]  # IPO after the base date
        history[days[31]]["600003.XSHG"] = None
        history[end][A] = -2

        async def fake(key, now, cutoff):
            return ("腾讯行情", prices) if key == "benchmark" else ("示例行业", history)

        async def fetch():
            return await asyncio.gather(trend.snapshot(A, BOARD), trend.annual(BOARD))

        with patch.object(trend, "_archive", side_effect=fake) as load:
            chart, annual = asyncio.run(fetch())
            points = chart["ranges"]["1y"]["points"]
            self.assertEqual(load.call_count, 2)
            self.assertEqual(annual["baseDate"], points[0]["date"])
            self.assertEqual(annual["baseDate"], base.isoformat())
            self.assertEqual(annual["date"], points[-1]["date"])
            self.assertEqual(set(annual["changes"]), {A, B})
            self.assertEqual(annual["changes"][A], points[-1]["stock"])
            self.assertEqual(annual["changes"][B], round(100 * (0.998 ** (len(prices) - 1) - 1), 6))
            load.side_effect = TimeoutError
            self.assertTrue(asyncio.run(trend.annual(BOARD, refresh=True))["stale"])

    def test_short_sector_archive_has_no_annual_comparison(self):
        with patch.object(trend, "_feeds", return_value=("行业", HISTORY, "来源", INDEX, False)):
            result = asyncio.run(trend.annual(BOARD))
            self.assertFalse(result["ok"])
            self.assertEqual(result["changes"], {})

    def test_invalid_request_never_reaches_provider(self):
        with patch.object(trend, "_archive") as load:
            for symbol, board in (("510300.XSHG", BOARD), (A, "BK0475"), (A, None)):
                self.assertEqual(asyncio.run(trend.snapshot(symbol, board)), {"ok": False})
            self.assertFalse(asyncio.run(trend.annual("BK0475"))["ok"])
            load.assert_not_called()
