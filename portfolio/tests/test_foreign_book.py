"""Synthetic quote and order-book payloads, without any broker credentials."""

from datetime import datetime, timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_book as book


HK = ZoneInfo("Asia/Hong_Kong")
US = ZoneInfo("America/New_York")
NOW = datetime(2026, 7, 1, 10, 30, tzinfo=US)


def ms(dt):
    return int(dt.timestamp() * 1000)


def levels(exchange, now, depth):
    return dict(
        exchange=exchange, exchange_data_time_ms=ms(now), ask_flag=1, bid_flag=1,
        bid_list=[dict(price=10 - i / 100, volume=301 + i) for i in range(depth)],
        ask_list=[dict(price=10.01 + i / 100, volume=401 + i) for i in range(depth)],
    )


class ForeignBookTests(unittest.TestCase):
    def read(self, quote, books, symbol="USDEMO.US", now=NOW):
        with patch.object(book, "datetime", wraps=datetime) as clock, \
             patch.object(book, "request", side_effect=[quote, books]) as request:
            clock.now.return_value = now
            result = book.fetch_book(symbol)
            self.calls = request.call_args_list
            return result

    def setUp(self):
        self.quote = dict(code="US.USDEMO", data_time=ms(NOW), data_date="2026-07-01",
                          name="Demo", last_price=10.01, prev_close_price=9.92)
        self.book = levels("US", NOW, 1)
        self.rows = [dict(code=self.quote["code"], books=[self.book])]

    def test_hong_kong_etf_ten_levels_shares_and_calendar(self):
        now = datetime(2026, 7, 2, 10, tzinfo=HK)
        quote = dict(code="HK.03067", sc_name="港股测试", name="Demo", data_time=ms(now),
                     data_date="2026-07-02", last_price=10.005, prev_close_price=10,
                     high_price=10.02, low_price=9.6, open_price=9.8, volume=3021, turnover=30000)
        books = [dict(code="HK.03067", books=[levels("SEHK", now - timedelta(seconds=1), 11)])]
        result = self.read({"quote_list": [quote]}, books, "03067.HK", now)
        self.assertEqual(self.calls, [call("quote", "HK.03067"), call("order-book", "HK.03067", num=10)])
        self.assertEqual(result["depth"], 10)
        self.assertEqual(result["bids"][0], {"price": 10, "lots": 301})
        self.assertEqual(result["asks"][-1]["lots"], 410)
        self.assertEqual((result["unit"], result["currency"], result["digits"]), ("股", "HKD", 3))
        self.assertEqual(result["name"], "港股测试")
        self.assertEqual((result["volume"], result["turnover"]), (3021, 30000))
        self.assertEqual((result["high"], result["low"], result["open"]), (10.02, 9.6, 9.8))
        self.assertEqual(result["zone_label"], "香港时间")
        self.assertEqual(result["as_of"], "2026-07-02 10:00:00")
        self.assertEqual(result["book_as_of"], "2026-07-02 09:59:59")
        self.assertEqual(result["status"], "盘中快照")

    def test_empty_ticks_preserve_deeper_quotes_and_level_numbers(self):
        depth = levels("SEHK", NOW, 10)
        depth["ask_list"][1]["volume"] = 0
        depth["bid_list"][2]["volume"] = 0
        quote = dict(self.quote, code="HK.03067")
        rows = [dict(code="HK.03067", books=[depth])]
        result = self.read([quote], rows, "03067.HK", NOW.astimezone(HK))
        self.assertEqual((result["depth"], result["notice"]), (10, ""))
        self.assertIsNone(result["asks"][1])
        self.assertIsNone(result["bids"][2])
        self.assertEqual(result["asks"][2]["lots"], 403)
        self.assertEqual(result["bids"][3]["lots"], 304)
        for side in ("ask_list", "bid_list"):
            for level in depth[side]:
                level["volume"] = 0
        result = self.read([quote], rows, "03067.HK", NOW.astimezone(HK))
        self.assertEqual((result["depth"], result["notice"]), (0, ""))
        depth["bid_list"][1]["volume"] = -1
        result = self.read([quote], rows, "03067.HK", NOW.astimezone(HK))
        self.assertIn("盘口暂不可用", result["notice"])

    def test_dual_counter_currencies(self):
        for code, expected in (("HK.09888", "HKD"), ("HK.09618", "HKD"), ("HK.09067", "USD"),
                               ("HK.09826", "USD"), ("HK.83067", "CNY"), ("HK.80700", "CNY")):
            self.assertEqual(book._currency(code), expected)

    def test_us_single_level_never_invents_depth_or_a_zero_move(self):
        self.quote["prev_close_price"] = 0
        result = self.read([self.quote], self.rows)
        self.assertEqual(result["depth"], 1)
        self.assertEqual(result["zone_label"], "美东时间")
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["as_of"], "2026-07-01 10:30:00")
        self.assertEqual(result["digits"], 2)
        self.assertEqual(result["last"], 10.01)
        for key in ("previous", "open", "high", "low", "volume", "turnover"):
            self.assertIsNone(result[key])
        self.assertEqual(result["bids"], [{"price": 10, "lots": 301}])
        self.assertEqual(result["asks"], [{"price": 10.01, "lots": 401}])

    def test_distinct_venues_and_missing_side(self):
        other = levels("NASDAQ", NOW, 4)
        other.update(bid_flag=0, order_volume_precision=1)
        other["ask_list"][0].update(price=10.0001, volume=123)
        self.rows[0]["books"].append(other)
        result = self.read([self.quote], self.rows)
        self.assertIn("NASDAQ", result["source"])
        self.assertEqual(result["depth"], 4)
        self.assertEqual(result["digits"], 4)
        self.assertEqual(result["bids"], [])
        self.assertEqual(result["asks"][0]["lots"], 12.3)

    def test_empty_depth_differs_from_unavailable_or_invalid_depth(self):
        result = self.read([self.quote], [dict(code=self.quote["code"], books=[])])
        self.assertEqual(result["notice"], "")
        self.assertEqual(result["depth"], 0)
        denied = self.read([self.quote], book.FutuError("权限不足", 403))
        self.assertIn("无盘口权限", denied["notice"])
        self.book["ask_list"].append(dict(price=9, volume=100))
        for response in (book.FutuError("获取失败"), TimeoutError(), [dict(code="US.WRONG")], self.rows):
            result = self.read([self.quote], response)
            self.assertEqual(result["last"], 10.01)
            self.assertEqual(result["depth"], 0)
            self.assertIn("盘口暂不可用", result["notice"])

    def test_mismatched_or_invalid_quotes_never_displayed(self):
        for bad in (dict(code="US.WRONG"), dict(data_date="2026-06-30"), dict(last_price=float("nan")),
                    dict(low_price=12, high_price=10), dict(prev_close_price=-1),
                    dict(data_time=ms(NOW + timedelta(minutes=5)))):
            with self.assertRaises(ValueError):
                self.read([dict(self.quote, **bad)], self.rows)

    def test_no_mainland_or_index_requests_and_no_depth_on_login_failure(self):
        with patch.object(book, "request", side_effect=book.FutuError("需要登录", 401)) as request:
            for symbol in ("000001.XSHE", "510300.XSHG", "100.HSI", "bad/.US"):
                with self.assertRaises(ValueError):
                    book.fetch_book(symbol)
            request.assert_not_called()
            with self.assertRaises(book.FutuError) as error:
                book.fetch_book("USDEMO.US")
            self.assertEqual(error.exception.status, 401)
            request.assert_called_once_with("quote", "US.USDEMO")

    def test_pause_weekend_dst_and_session_handling(self):
        lunch = datetime(2026, 7, 2, 12, 45, tzinfo=HK)
        self.assertEqual(book._timing("HK", lunch, lunch, False), ("午间快照", 900))
        saturday = datetime(2026, 3, 7, 10, tzinfo=US)
        status, pause = book._timing("US", saturday, saturday - timedelta(days=1), False)
        self.assertEqual(status, "休市快照")
        self.assertEqual(datetime.fromtimestamp(saturday.timestamp() + pause, US),
                         datetime(2026, 3, 9, 4, tzinfo=US))
        self.assertIn("盘后", book._timing("US", NOW.replace(hour=18), NOW, False)[0])
        self.assertIn("停牌", book._timing("US", NOW, NOW, True)[0])
        self.assertIn("非当日", book._timing("US", NOW, NOW - timedelta(days=1), False)[0])
