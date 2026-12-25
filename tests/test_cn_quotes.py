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


class OrderBook(unittest.TestCase):
    now = datetime(2025, 1, 10, 10, 0, 3, tzinfo=quotes.ZONE)

    def response(self, **changes):
        fields = [""] * 31
        fields[:5] = ["1", "测试基金", "510300", "3.902", "3.940"]
        fields[9:19] = ["3.902", "30", "3.901", "20", "3.900", "15", "3.899", "36", "3.898", "41"]
        fields[19:29] = ["3.903", "31", "3.904", "26", "3.905", "10", "3.906", "17", "3.907", "35"]
        fields[30] = "20250110100000"
        for key, value in changes.items():
            fields[int(key)] = value
        return 'v_sh510300="' + "~".join(fields) + '";\n'

    def parse(self, changes=None):
        return quotes._parse_book("510300.XSHG", "sh510300", self.response(**(changes or {})), self.now)

    def test_levels_in_native_lots(self):
        result = self.parse()
        self.assertEqual(result["digits"], 3)
        self.assertEqual(result["bids"][0], {"price": 3.902, "lots": 30})
        self.assertEqual(result["asks"][4], {"price": 3.907, "lots": 35})
        self.assertEqual(result["as_of"], "2025-01-10 10:00:00")
        self.assertEqual(result["refresh_after"], 3)

    def test_missing_asks_and_unmatched_auction(self):
        result = self.parse({str(i): "0" for i in range(19, 29)})
        self.assertEqual(result["asks"], [None] * 5)
        self.assertEqual(result["bids"][0]["lots"], 30)
        self.assertIsNone(self.parse({"3": "0"})["last"])

    def test_bad_identity_timestamp_and_depth(self):
        for invalid in (
            {"2": "000001"},
            {"30": "bad"},
            {"30": "20250110101000"},
            {"9": "nan"},
            {"10": "-5"},
            {"9": "0"},
            {"11": "4.000"},
            {"20": "0", "19": "0"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.parse(invalid)
        with self.assertRaises(ValueError):
            quotes._parse_book("510300.XSHG", "sh510300", self.response().replace("v_sh", "v_sz"), self.now)

    def test_polling_breaks_delay_and_weekends(self):
        def check(hour, minute, seconds_old=2):
            now = self.now.replace(hour=hour, minute=minute, second=0)
            return quotes._book_timing(now, now - timedelta(seconds=seconds_old))

        self.assertEqual(check(9, 14), ("休市快照", 60))
        self.assertEqual(check(9, 15), ("盘中快照", 3))
        self.assertEqual(check(11, 30), ("午间快照", 5400))
        self.assertEqual(check(13, 0), ("盘中快照", 3))
        self.assertEqual(check(14, 0, 60), ("报价延迟", 15))
        self.assertEqual(check(14, 0, 86400), ("非当日快照", 60))
        self.assertEqual(check(15, 0), ("休市快照", (48 + 18) * 3600 + 900))

    def test_provider_only_gets_quote_code(self):
        stock = (
            self.response()
            .replace("sh510300", "sz000001")
            .replace("510300", "000001")
            .replace("20250110", "20200110")
        )
        with patch.object(quotes.free_sources, "_http_get_text", return_value=stock) as request:
            self.assertEqual(quotes.fetch_book("000001.XSHE")["digits"], 2)
            request.assert_called_once_with("https://qt.gtimg.cn/q=sz000001")
            for bad in ["AAPL.US", "000001.XSHG", "000001.XSHE&x=1"]:
                with self.assertRaises(ValueError):
                    quotes.fetch_book(bad)
            self.assertEqual(request.call_count, 1)

    def test_quote_timeout_uses_embedded_snapshot_only(self):
        fields = self.response().split('"')[1].split("~")
        fallback = {"code": 0, "data": {"sh510300": {"qt": {"sh510300": fields}}}}
        with patch.object(quotes.free_sources, "_http_get_text", return_value=None), patch.object(
            quotes, "_get", return_value=fallback
        ) as get:
            q = quotes.fetch_book("510300.XSHG")
            self.assertEqual(q["asks"], self.parse()["asks"])
            self.assertIn("sh510300,day,,,2,", get.call_args.args[0])
            fields[2] = "000001"
            with self.assertRaises(ValueError):
                quotes.fetch_book("510300.XSHG")
            get.return_value = {"code": 0, "data": {}}
            with self.assertRaises(ValueError):
                quotes.fetch_book("510300.XSHG")
            get.side_effect = TimeoutError()
            with self.assertRaises(OSError):
                quotes.fetch_book("510300.XSHG")
