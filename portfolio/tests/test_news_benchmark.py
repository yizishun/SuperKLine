"""Offline benchmark contracts. No real news, credentials or network."""

import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import news_benchmark as bench


def local(market, day, clock):
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=bench.indices._ZONES[market])


def ts(*args):
    return int(local(*args).timestamp())


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(bench, "_cache", {}))
        self.cn = self.enterContext(patch.object(bench.cn_quotes, "_tencent"))
        self.history = self.enterContext(patch.object(bench.indices, "_history"))
        self.futu = self.enterContext(patch.object(bench.foreign_bars, "_kline"))
        self.yahoo = self.enterContext(patch.object(bench.cn_quotes, "_get"))

    def test_reject_unsupported_markets_and_steps_before_network_io(self):
        for symbol in (None, "AAPL", "123456.BJ", "abc.us", "123456.SH?url=secret"):
            self.assertFalse(bench.fetch(symbol, 0)["ok"])
        for step in (False, True, None, 0.0, 15, "5", [], {}):
            self.assertFalse(bench.fetch("123456.SH", step)["ok"])
        for reader in (self.cn, self.history, self.futu, self.yahoo):
            reader.assert_not_called()

    def test_daily_close_alignment_and_unfinished_day_including_dst(self):
        dates = [date.fromisoformat(s) for s in ("2026-03-06", "2026-03-09", "2026-03-10")]
        self.history.return_value = (list(zip(dates, (100, 101, 102))), None)
        for market, code, hour in (("CN", "sh000300", "15:00"), ("HK", "hkHSI", "16:00"), ("US", "usINX", "16:00")):
            now = local(market, "2026-03-10", "14:00")
            source, rows = bench._load(market, 0, now)
            self.history.assert_called_with(code, now)
            self.assertEqual(source, "腾讯行情")
            self.assertEqual(rows, [dict(time=ts(market, day, hour), close=price)
                                    for day, price in zip(dates, (100, 101))])
        self.assertEqual(rows[1]["time"] - rows[0]["time"], 71 * 3600)

    def test_china_uses_benchmark_only_and_excludes_unfinished_minute(self):
        moments = ["0930", "0931", "0932", "0933"]
        bars = [[f"20260310{clock}", "100", "101", "102", "99", "1"] for clock in moments]
        self.cn.return_value = ("沪深300", bars)
        now = local("CN", "2026-03-10", "09:32:42")
        _, rows = bench._load("CN", 1, now)
        self.assertEqual([r["time"] for r in rows],
                         [ts("CN", "2026-03-10", t) for t in ("09:31", "09:32")])
        self.cn.assert_called_once_with("000300", "XSHG", 1, 250)

    def test_hong_kong_omits_auction_lunch_after_hours_and_partials(self):
        moments = ["09:30", "09:35", "12:00", "12:05", "13:00", "13:05", "13:10", "16:05"]
        stamps = [ts("HK", "2026-03-10", t) for t in moments]
        with patch.object(bench, "_foreign", return_value=("富途", [
                (datetime.fromtimestamp(t, bench.indices._ZONES["HK"]), 105) for t in stamps])):
            _, rows = bench._load("HK", 5, local("HK", "2026-03-10", "13:09"))
        self.assertEqual([r["time"] for r in rows], [stamps[1], stamps[2], stamps[5]])

    def test_foreign_uses_fixed_index_and_exact_bar_closes(self):
        times = [ts("HK", "2026-03-10", clock) for clock in ("09:30", "09:31", "09:32")]
        self.futu.return_value = [(dict(time_key=t * 1000, open_price=1, high_price=3,
                                        low_price=1, close_price=2), {}, 1) for t in times]
        source, rows = bench._load("HK", 1, local("HK", "2026-03-10", "11:00"))
        self.futu.assert_called_once_with("HK.800000", 1, 370, "none")
        self.assertEqual(source, "富途")
        self.assertEqual([r["time"] for r in rows], times[1:])

    def test_us_short_page_replaced_with_correctly_timed_half_day_without_splicing(self):
        day = "2026-12-24"
        now = local("US", day, "16:00")
        times = [ts("US", day, t) for t in ("09:30", "09:35", "12:55", "13:00")]
        self.futu.return_value = [(dict(time_key=times[2] * 1000, open_price=42, high_price=43,
                                         low_price=40, close_price=42), {}, 1)]
        meta = dict(symbol="^GSPC", exchangeTimezoneName="America/New_York", dataGranularity="5m",
                    regularMarketTime=times[-1], tradingPeriods=[[dict(start=times[0], end=times[-1])]])
        node = dict(meta=meta, timestamp=times, indicators=dict(quote=[dict(close=[100, None, 102, 103])]))
        self.yahoo.return_value = {"chart": {"result": [node]}}
        source, rows = bench._load("US", 5, now)
        self.futu.assert_called_once_with("US..SPX", 6, 370, "none")
        self.assertEqual(source, "Yahoo Finance")
        self.assertEqual(rows, [dict(time=times[1], close=100), dict(time=times[-1], close=102)])
        for field, bad in (("symbol", "^DJI"), ("exchangeTimezoneName", "Asia/Shanghai"),
                           ("dataGranularity", "15m"), ("regularMarketTime", times[-1] - 1)):
            with patch.dict(meta, {field: bad}), self.assertRaises(ValueError):
                bench._load("US", 5, now)

    def test_short_page_retains_real_endpoints_if_yahoo_is_down(self):
        times = [ts("US", "2026-03-10", clock) for clock in ("09:55", "10:00")]
        self.futu.return_value = [(dict(time_key=t * 1000, open_price=1, high_price=3,
                                        low_price=1, close_price=2), {}, 1) for t in times]
        self.yahoo.side_effect = TimeoutError()
        source, rows = bench._load("US", 5, local("US", "2026-03-10", "12:00"))
        self.assertEqual(source, "富途")
        self.assertEqual([r["time"] for r in rows], times)
        self.yahoo.assert_called_once()

    def test_corrupt_or_incomplete_rows_do_not_generate_returns(self):
        now = local("CN", "2026-03-10", "16:00")
        a, b = date(2026, 3, 9), date(2026, 3, 10)
        for pairs in ([(a, 1)], [(b, 1), (a, 2)], [(a, 1), (a, 2)], [(a, 1), (b, float("nan"))],
                      [(a, 1), (b, 0)], [(a, 1), (b, -1)], [(a, 1), (b, True)]):
            self.history.return_value = (pairs, None)
            with self.assertRaises(ValueError):
                bench._load("CN", 0, now)

    def test_shared_cache_is_scoped_by_market_and_step_and_errors_are_bounded(self):
        with patch.object(bench, "_load", return_value=("fake", [{"time": 1, "close": 2}])) as load, \
                patch.object(bench.time, "monotonic", return_value=0) as now:
            with ThreadPoolExecutor(6) as pool:
                data = list(pool.map(lambda s: bench.fetch(s, 0), ["510300.XSHG", "000001.SZ"] * 4))
            self.assertEqual(load.call_count, 1)
            self.assertTrue(all(d["ok"] and d["name"] == "沪深300" for d in data))
            self.assertEqual(bench.fetch("00700.HK", 0)["market"], "HK")
            self.assertEqual(bench.fetch("SPY.US", 0)["name"], "标普500")
            self.assertEqual(bench.fetch("SPY.US", 5)["step"], 5)
            self.assertEqual(load.call_count, 4)
            now.return_value = 121
            load.side_effect = OSError("private diagnostic")
            failure = bench.fetch("001234.SZ", 0)
            self.assertFalse(failure["ok"])
            self.assertEqual(failure["rows"], [])
            self.assertNotIn("private", str(failure))
            self.assertEqual(bench.fetch("600000.SH", 0), failure)
            self.assertEqual(load.call_count, 5)
            now.return_value = 132
            load.side_effect = None
            self.assertTrue(bench.fetch("600000.SH", 0)["ok"])
