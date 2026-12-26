"""Synthetic regular-session fixtures for the portfolio's Futu candle provider."""

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import foreign_bars as bars

HK = ZoneInfo("Asia/Hong_Kong")
NY = ZoneInfo("America/New_York")


def stamp(day, minute, zone=NY):
    local = datetime.strptime(str(day), "%Y%m%d").replace(tzinfo=zone)
    return int((local + timedelta(minutes=minute)).timestamp()) * 1000


def point(ms):
    return dict(time=ms, open=10, high=11, low=9, cur_price=10.5, volume=45)


def current(code, day):
    return dict(code=code, name="Test", sc_name="测试", date=day, open_price=20, high_price=22,
                low_price=19, close_price=21, volume=150)


def history(day, minute):
    return dict(date=day, time_key=stamp(day, minute), name="Demo", open=20, high=21,
                low=19, close=20, volume=123)


def page(rows, cursor=None):
    return {"data": {"kline_list": rows, "next_time": cursor}, "pagination": {"has_more": bool(cursor)}}


class ForeignBarsTest(unittest.TestCase):
    def fetch(self, responses, symbol="DEMO.US", interval="minute", step=1, sessions=1,
              limit=400, adjust="none"):
        with patch.object(bars, "request", side_effect=responses) as mock:
            result = bars.fetch(symbol, interval=interval, interval_value=step, session_count=sessions,
                                limit=limit, adjust=adjust)
            self.calls = mock.call_args_list
            return result

    def test_hk_auction_empty_points_and_lunch(self):
        def section(label, minutes):
            return dict(code="HK.09888", sc_name="测试", trade_section=label,
                        point_list=[point(stamp(20260108, m, HK)) for m in minutes])

        morning = section("MORNING", [571, 720])
        morning["point_list"].insert(1, {"time": stamp(20260108, 572, HK)})
        result = self.fetch([dict(section_list=[
            section("AUCTION", [570]), morning, section("AFTERNOON", [781, 960]),
            section("HK_DARK", [990]),
        ])], "09888.HK")
        self.assertEqual(self.calls, [call("rt-data", "HK.09888")])
        self.assertEqual(result["exchange_timezone"], HK.key)
        self.assertEqual(result["count"], 5)
        opening, *_, restart, _close = result["rows"]
        self.assertEqual(opening["time"], opening["open_time"])
        self.assertEqual(restart["open_time"], stamp(20260108, 780, HK) // 1000)
        self.assertEqual(restart["session"], "afternoon")
        self.assertEqual(result["volume_unit"], "shares")
        self.assertEqual(restart["volume"], 45)

    def test_us_full_day_has_390_points_and_preserves_no_trade_minutes(self):
        points = [point(stamp(20260610, m)) for m in range(571, 961)]
        del points[100]["volume"]
        section = dict(code="US.DEMO", trade_section="US_REGULAR", point_list=points)
        result = self.fetch([dict(volume_precision=1, section_list=[section])])
        self.assertEqual(self.calls, [call("rt-data", "US.DEMO")])
        self.assertEqual(result["count"], 390)
        self.assertEqual(result["rows"][0]["open_time"], stamp(20260610, 570) // 1000)
        self.assertEqual(result["rows"][100]["volume"], 0)
        self.assertEqual(result["rows"][-1]["volume"], 4.5)
        self.assertEqual(result["rows"][-1]["time"], stamp(20260610, 960) // 1000)

    def test_single_opening_point_explains_wait_without_borrowing_yesterday(self):
        section = dict(code="US.DEMO", point_list=[point(stamp(20260610, 571))])
        result = self.fetch([dict(section_list=[section])])
        self.assertFalse(result["ok"])
        self.assertIn("只有 1 根分钟线", result["message"])
        self.assertEqual(self.calls, [call("rt-data", "US.DEMO")])
        section["point_list"].append(point(stamp(20260610, 572)))
        self.assertEqual(self.fetch([dict(section_list=[section])])["count"], 2)

    def test_empty_realtime_uses_last_session_including_half_days(self):
        rows = [history(20261223, 960)] + [history(20261224, minute) for minute in range(571, 781)]
        for empty in (dict(section_list=[]), bars.FutuError("no data", 404)):
            result = self.fetch([empty, page(rows)])
            end = (datetime.now(NY).date() + timedelta(days=1)).isoformat()
            self.assertEqual(self.calls[-1], call("history-kline", "US.DEMO", ktype=1, num=370, autype=0, end=end))
            self.assertEqual(result["count"], 210)
            self.assertEqual(result["rows"][-1]["time"], stamp(20261224, 780) // 1000)
        with self.assertRaises(bars.FutuError):
            self.fetch([bars.FutuError("requires authorization", 401)])

    def test_five_days_across_dst_paginate_without_cutting_first_day(self):
        dates = [20260305, 20260306, 20260309, 20260310, 20260311]
        rows = [history(day, m) for day in dates for m in range(575, 961, 5)]
        cursor = rows[20]["time_key"] - 1000
        result = self.fetch([page(rows[20:], cursor), page(rows[:20])], step=5, sessions=5)
        end = (datetime.now(NY).date() + timedelta(days=1)).isoformat()
        self.assertEqual(self.calls, [
            call("history-kline", "US.DEMO", ktype=6, num=370, autype=0, end=end),
            call("history-kline", "US.DEMO", ktype=6, num=20, autype=0, next_time=cursor),
        ])
        self.assertEqual(result["available_sessions"], 5)
        self.assertEqual(result["count"], 390)
        self.assertTrue(result["history_complete"])
        self.assertEqual(result["rows"][0]["open_time"], stamp(20260305, 570) // 1000)
        self.assertEqual(result["rows"][-1]["time"], stamp(20260311, 960) // 1000)
        self.assertEqual(result["sessions"], ["regular"])
        truncated = self.fetch([page(rows[20:])], step=5, sessions=5)
        self.assertEqual(truncated["available_sessions"], 5)
        self.assertFalse(truncated["history_complete"])

    def test_short_hk_history_reports_real_sessions(self):
        rows = [dict(current("HK.03067", 20261224), time_key=stamp(20261224, m, HK))
                for m in range(575, 721, 5)]
        result = self.fetch([dict(kline_list=rows)], "03067.HK", step=5, sessions=5)
        self.assertEqual(self.calls, [call("kline", "HK.03067", ktype=6, num=330, autype=0)])
        self.assertEqual(result["requested_sessions"], 5)
        self.assertEqual(result["available_sessions"], 1)
        self.assertFalse(result["history_complete"])

    def test_half_day_does_not_keep_partial_sixth_session(self):
        rows = [history(day, m) for day in (20261217, 20261218, 20261221, 20261222, 20261223)
                for m in range(575, 961, 5)]
        rows.extend(history(20261224, m) for m in range(575, 781, 5))
        result = self.fetch([page(rows[-370:], 1000), page(rows[-390:-370])], step=5, sessions=5)
        self.assertEqual(result["count"], 354)
        self.assertEqual(result["available_sessions"], 5)
        self.assertEqual(result["rows"][0]["time"], stamp(20261218, 575) // 1000)
        self.assertEqual(result["rows"][-1]["time"], stamp(20261224, 780) // 1000)

    def test_week_month_quarter_year_native_bars(self):
        rows = [current("US.DEMO", day) for day in (20240102, 20250102)]
        for interval, kind in (("week", 3), ("month", 4), ("quarter", 11), ("year", 5)):
            result = self.fetch([dict(kline_list=rows)], interval=interval, limit=2)
            self.assertEqual(self.calls, [call("kline", "US.DEMO", ktype=kind, num=2, autype=0)])
            self.assertEqual(result["interval"], interval)

    def test_daily_dates_and_adjustment_modes_across_endpoints(self):
        rows = [current("US.DEMO", day) for day in (20260306, 20260309)]
        past = [history(day, 960) for day in (20260306, 20260309)]
        for adjust, cur_type, hist_type in (("forward", 3, 1), ("backward", 4, 2), ("none", 0, 0)):
            result = self.fetch([dict(kline_list=rows)], interval="day", limit=60, adjust=adjust)
            self.assertEqual(self.calls, [call("kline", "US.DEMO", ktype=2, num=60, autype=cur_type)])
            self.assertEqual(result["name"], "测试")
            self.assertEqual(result["exchange_timezone"], NY.key)
            self.assertEqual(result["source"], "futu")
            self.assertEqual(result["rows"][1]["time"] - result["rows"][0]["time"], 71 * 3600)
            self.assertFalse(result["history_complete"])
            result = self.fetch([page(past)], interval="day", limit=500, adjust=adjust)
            end = datetime.now(NY).date().isoformat()
            self.assertEqual(self.calls, [call("history-kline", "US.DEMO", ktype=2, num=370, autype=hist_type, end=end)])
            self.assertEqual(result["adjust"], adjust)

    def test_bad_feed_never_fabricates_or_leaks_bars(self):
        base = current("US.DEMO", 20260309)
        for bad in (dict(base, code="US.OTHER"), dict(base, low_price=20.1), dict(base, volume=-1),
                    dict(base, high_price=float("inf")), dict(base, date=20260306)):
            result = self.fetch([dict(kline_list=[current("US.DEMO", 20260306), bad])], interval="day", limit=2)
            self.assertFalse(result["ok"])
        rows = [history(20260309, 960)]
        cursor = rows[0]["time_key"] - 1000
        result = self.fetch([page(rows, cursor), page(rows, cursor)], interval="day", limit=500)
        self.assertFalse(result["ok"])
        self.assertIsNone(self.fetch([], "600000.XSHG"))
        self.assertFalse(self.fetch([], step=7)["ok"])


if __name__ == "__main__":
    unittest.main()
