"""Public index response fixtures only. No account, provider key or network needed."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import market_indices as indices


NOW = datetime(2026, 1, 9, 15, 10, tzinfo=indices._ZONES["CN"])
CN = ("000300.XSHG", "沪深300", "sh000300")
US = ("100.DJIA", "道琼斯", "usDJI")


def tencent(code, stamp, **data):
    fields = [""] * 31
    fields[2:5] = [code[2:], "109", "108"]
    fields[30] = stamp
    return {"code": 0, "data": {code: {"qt": {code: fields}, **data}}}


class IndexTests(unittest.TestCase):
    def setUp(self):
        for cache in (indices._cache, indices._attempts):
            cache.clear()
            self.addCleanup(cache.clear)

    def test_independent_trading_day_month_and_year_bases(self):
        days = ["2025-12-08", "2025-12-31", "2026-01-02", "2026-01-05", "2026-01-06",
                "2026-01-07", "2026-01-08", "2026-01-09"]
        history = [(date.fromisoformat(d), value) for d, value in zip(days, [80, 90, 100, 101, 102, 103, 108, 109])]
        row = indices._item(CN, (history, (NOW, 109, 108)), None)
        ranges = row["ranges"]
        self.assertEqual(ranges["1d"]["change"], 1)
        self.assertEqual(ranges["1d"]["points"], [])
        self.assertEqual(ranges["5d"]["points"], [100, 101, 102, 103, 108, 109])
        self.assertEqual(ranges["5d"]["pct"], 9)
        self.assertEqual(ranges["1m"]["base"], 80)
        self.assertEqual(ranges["ytd"]["base"], 90)
        self.assertEqual(ranges["ytd"]["labels"][0], "2025-12-31")

    def test_no_invented_historical_bases_or_wrong_session_minutes(self):
        yesterday = NOW - timedelta(days=1)
        closes = [(yesterday.date(), 108), (NOW.date(), 109)]
        old = ([(yesterday - timedelta(minutes=1), 107), (yesterday, 108)], (yesterday, 108, 107))
        item = indices._item(CN, (closes, None), old)
        self.assertEqual(item["as_of"], "2026-01-09")
        self.assertEqual(item["ranges"]["1d"]["points"], [])
        for span in ("5d", "1m", "ytd"):
            self.assertIsNone(item["ranges"][span]["pct"])
        stale_history = ([(date(2025, 12, 31), 99), (date(2026, 1, 8), 103)], None)
        row = indices._item(CN, stale_history, ([], (NOW, 109, 108)))
        self.assertIsNone(row["ranges"]["ytd"]["pct"])

    def test_hong_kong_half_day_drops_padded_afternoon(self):
        data = {"data": ["1159 108 200", "1200 109 210", "1300 109 210", "1600 109 210"],
                "date": "20260109"}
        doc = tencent("hkHSI", "2026/01/09 18:30:00", data=data)
        with patch.object(indices.cn_quotes, "_get", return_value=doc):
            minutes, _ = indices._intraday("hkHSI", NOW.replace(hour=19))
        self.assertEqual([v for _, v in minutes], [108, 109])

    def test_us_index_feed_uses_index_ticker_and_exchange_timezone(self):
        eastern = indices._ZONES["US"]
        now = datetime(2026, 7, 1, 10, tzinfo=eastern)
        meta = dict(exchangeTimezoneName=eastern.key, symbol="^DJI", regularMarketTime=now.timestamp(),
                    regularMarketPrice=108, chartPreviousClose=110)
        chart = dict(meta=meta, timestamp=[now.timestamp()-300, now.timestamp()],
                     indicators={"quote": [{"close": [107, 108]}]})
        with patch.object(indices.cn_quotes, "_get", return_value={"chart": {"result": [chart]}}) as get:
            row = indices._item(US, None, indices._intraday("usDJI", now))
            self.assertIn("%5EDJI?", get.call_args.args[0])
            self.assertEqual(row["as_of"], "2026-07-01 10:00")
            self.assertEqual(row["ranges"]["1d"]["labels"], ["09:55", "10:00"])
            meta["symbol"] = "DJIA"
            with self.assertRaises(ValueError):
                indices._intraday("usDJI", now)

    def test_fallback_to_dated_closes_rejects_bad_quotes_and_bars(self):
        bars = [["2026-01-08", "", "108"], ["2026-01-09", "", "109"]]
        doc = tencent("sh000300", "20260110113000", day=bars)
        with patch.object(indices.cn_quotes, "_get", return_value=doc):
            closes, quote = indices._history("sh000300", NOW)
            self.assertIsNone(quote)
            self.assertEqual(len(closes), 2)
            bars[-1][2] = "nan"
            with self.assertRaises(ValueError):
                indices._history("sh000300", NOW)
            with self.assertRaises(KeyError):
                indices._history("sh000001", NOW)

    def test_daily_host_outage_uses_alternate_public_host(self):
        bars = [["2026-01-08", "", "108"], ["2026-01-09", "", "109"]]
        doc = tencent("sh000300", "20260109150000", day=bars)
        error = indices.HTTPError("https://ifzq.gtimg.cn", 501, "Not Implemented", {}, None)
        with patch.object(indices.cn_quotes, "_get", side_effect=[error, doc]) as get:
            rows, quote = indices._history("sh000300", NOW)
            self.assertEqual(rows[-1][1], quote[1])
            self.assertIn("https://web.ifzq.gtimg.cn/", get.call_args.args[0])

    def test_cache_shares_calls_and_preserves_labels_on_provider_outage(self):
        closes = [(NOW.date()-timedelta(days=1), 108), (NOW.date(), 109)]
        async def concurrent():
            return await asyncio.gather(indices.snapshot(), indices.snapshot())
        with patch.object(indices, "_INDICES", (CN,)), \
             patch.object(indices, "_history", return_value=(closes, (NOW, 109, 108))) as day, \
             patch.object(indices, "_intraday", side_effect=TimeoutError):
            results = asyncio.run(concurrent())
            self.assertEqual(day.call_count, 1)
            self.assertEqual(results[0], results[1])
            day.side_effect = TimeoutError
            stale = asyncio.run(indices.snapshot(refresh=True))["items"][0]
            self.assertTrue(stale["stale"])
            self.assertEqual(stale["as_of"], "2026-01-09 15:10")
            failed = asyncio.run(indices._collect(datetime.now(timezone.utc) + timedelta(days=3), False))
            self.assertFalse(failed["ok"])
            self.assertIsNone(failed["items"][0]["close"])
