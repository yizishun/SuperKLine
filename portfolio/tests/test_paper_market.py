"""Offline exchange boundaries and synthetic, public-format five-level quotes."""

from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import paper_market as market


def stamp(clock, date="2026-06-01"):
    return int(datetime.fromisoformat(f"{date}T{clock}+08:00").timestamp())


NOW = stamp("10:00")


def stream(key="sh600000", fields=None):
    data = [""] * 49
    data[:7] = ["1" if key.startswith("sh") else "51", "示例", key[2:], "10.00", "9.90", "", "20"]
    data[9:13] = ["9.99", "1", "9.98", "3"]
    data[19:23] = ["10.01", "2", "10.02", "4"]
    data[30] = "20260601100000"
    for i, value in (fields or {}).items():
        data[i] = value
    return f'v_{key}="{"~".join(data)}";'


class PaperMarket(unittest.TestCase):
    def setUp(self):
        self.read = self.enterContext(patch.object(market.scan_feeds, "_read", return_value=stream()))
        clock = self.enterContext(patch.object(market, "datetime", wraps=datetime))
        clock.now.return_value = datetime.fromtimestamp(NOW, market.cn_quotes.ZONE)

    def test_morning_close_reads_complete_unadjusted_one_minute_series(self):
        code, end = "510300.XSHG", stamp("11:30")
        rows = [dict(time=end - n * 60, close=4.017) for n in reversed(range(120))]
        data = dict(ok=True, symbol=code, interval="minute", interval_value=1, adjust="none",
                    timestamp_convention="bar_close", rows=rows)
        with patch.object(market.cn_quotes, "fetch", return_value=data) as feed:
            self.assertEqual(market.fetch_morning_close(code), dict(symbol=code, price=4017, stamp=end))
            feed.assert_called_once_with(code, interval="minute", interval_value=1,
                                         session_count=1, limit=240, adjust="none", mode="auto")
            for bad in (
                None, {}, dict(ok=False), dict(data, symbol="510500.XSHG"),
                dict(data, interval_value=5), dict(data, adjust="pre"),
                dict(data, rows=rows[1:]), dict(data, rows=rows + [rows[-1]]),
                dict(data, rows=rows[:-1] + [dict(time=end, close=4.0171)]),
            ):
                feed.return_value = bad
                self.assertIsNone(market.fetch_morning_close(code))
            feed.side_effect = TimeoutError()
            self.assertIsNone(market.fetch_morning_close(code))

    def test_symbols_reject_other_markets_and_instruments_before_fetch(self):
        for code in (
            "600000",
            "601123",
            "603777",
            "605000",
            "688000",
            "510300",
            "526000",
            "530100",
            "551000",
            "560000",
            "581000",
            "588000",
            "589130",
        ):
            for suffix in ("", ".XSHG", ".sh"):
                self.assertEqual(market.normalize(code + suffix), code + ".XSHG")
        for code in ("000001", "001234", "002222", "003000", "300001", "301234", "302132", "158001", "159919"):
            for suffix in ("", ".XSHE", ".sz"):
                self.assertEqual(market.normalize("  " + code + suffix + "  "), code + ".XSHE")
        for code in (
            None,
            600000,
            {},
            "60000",
            "６０００００",
            "600000.SZ",
            "000001.XSHG",
            "000000",
            "689009",
            "900123",
            "200123",
            "920123.BJ",
            "AAPL.US",
            "00700.HK",
            "110000",
            "161123",
            "508001",
            "519111",
            "521111",
            "580000",
            "600000,sh600001",
            "600000.?ticker=SZ",
        ):
            with self.subTest(symbol=code), self.assertRaises(ValueError):
                market.fetch(code)
        self.read.assert_not_called()

    def test_price_tick_limit_quantity_and_order_caps(self):
        for code, kind, digits, minimum, step, ceiling in (
            ("600000", "stock", 2, 100, 100, 1_000_000),
            ("000001", "stock", 2, 100, 100, 1_000_000),
            ("510300", "etf", 3, 100, 100, 1_000_000),
            ("159919", "etf", 3, 100, 100, 1_000_000),
            ("300001", "stock", 2, 100, 100, 300_000),
            ("688001", "stock", 2, 200, 1, 100_000),
        ):
            self.assertEqual(market.instrument(code), dict(kind=kind, digits=digits, minimum=minimum, step=step))
            tick = 10 if digits == 2 else 1
            for count in (minimum, minimum + step, ceiling):
                market.validate(code, "buy", 10_000 + tick, count)
            for count in (0, True, -1, minimum - 1, ceiling + step, 200.0):
                with self.subTest(code=code, count=count), self.assertRaises(ValueError):
                    market.validate(code, "buy", 10_000, count)
            for price in [0, -100, True, 10_000.0] + ([10_001] if digits == 2 else []):
                with self.subTest(code=code, price=price), self.assertRaises(ValueError):
                    market.validate(code, "sell", price, minimum, sellable=minimum)
        with self.assertRaises(ValueError):
            market.validate("600000", "short", 10_000, 100)

    def test_odd_lot_sale_cannot_split_the_remaining_odd_lot(self):
        for code in ("600000", "300001", "159919"):
            for qty in (50, 100, 150, 200, 250):
                market.validate(code, "sell", 10_000, qty, sellable=250)
            for qty in (10, 101, 251, 300):
                with self.assertRaises(ValueError):
                    market.validate(code, "sell", 10_000, qty, sellable=250)
        market.validate("688001", "sell", 10_000, 199, sellable=199)
        market.validate("688001", "sell", 10_000, 201, sellable=250)
        with self.assertRaises(ValueError):
            market.validate("688001", "sell", 10_000, 199, sellable=200)

    def test_continuous_auction_only(self):
        for clock, live in (
            ("09:15", False),
            ("09:29:59", False),
            ("09:30", True),
            ("11:29:59", True),
            ("11:30", False),
            ("12:59:59", False),
            ("13:00", True),
            ("14:56:59", True),
        ):
            with self.subTest(clock=clock):
                self.assertEqual(
                    market.session(stamp(clock)),
                    dict(day="2026-06-01", opens=stamp("09:30"), closes=stamp("14:57"), live=live),
                )
        for clock in ("14:57", "15:00", "23:59"):
            self.assertEqual(market.day(stamp(clock)), "2026-06-01")
            self.assertEqual(
                market.session(stamp(clock)),
                dict(
                    day="2026-06-02",
                    opens=stamp("09:30", "2026-06-02"),
                    closes=stamp("14:57", "2026-06-02"),
                    live=False,
                ),
            )

    def test_weekends_holidays_rollover_and_unsupported_years(self):
        for date, clock, expected in (
            ("2026-06-05", "15:30", "2026-06-08"),
            ("2026-06-06", "10:30", "2026-06-08"),
            ("2026-10-01", "10:30", "2026-10-08"),
            ("2026-12-31", "15:00", "2027-01-04"),
        ):
            slot = market.session(stamp(clock, date))
            self.assertEqual(slot["day"], expected)
            self.assertFalse(slot["live"])
            self.assertEqual(slot["opens"], stamp("09:30", expected))
        for value in (True, 0, 1.2, stamp("12:00", "2025-12-31"), stamp("15:00", "2027-12-31")):
            with self.assertRaises(ValueError):
                market.session(value)

    def test_raw_identity_status_ticks_and_lots(self):
        book = market.fetch("600000")
        self.read.assert_called_once_with(["sh600000"])
        self.assertEqual(
            book,
            dict(
                symbol="600000.XSHG",
                name="示例",
                stamp=NOW,
                last=10000,
                bids=[dict(price=9990, qty=100), dict(price=9980, qty=300)],
                asks=[dict(price=10010, qty=200), dict(price=10020, qty=400)],
                halted=False,
            ),
        )
        self.read.return_value = stream("sz159919", {3: "9.999", 9: "9.998", 19: "10.001"})
        fund = market.fetch("159919.SZ")
        self.read.assert_called_with(["sz159919"])
        self.assertEqual((fund["last"], fund["asks"][0]["price"]), (9999, 10001))
        self.assertTrue(market.valid(fund, NOW))
        for fields in ({40: "S"}, {40: "I"}, {6: "0"}, {6: "nan"}):
            self.read.return_value = stream(fields=fields)
            blocked = market.fetch("600000")
            self.assertEqual(blocked["last"], 10000)
            self.assertTrue(blocked["halted"])
            self.assertFalse(market.valid(blocked, NOW))

    def test_optional_price_band_checks_depth_and_limit_in_mills(self):
        self.read.return_value = stream(fields={47: "10.89", 48: "8.91"})
        book = market.fetch("600000")
        self.assertEqual(book["band"], (8910, 10890))
        self.assertTrue(market.in_band(book, 10890))
        self.assertFalse(market.in_band(book, 10900))
        self.assertTrue(market.valid(book, NOW))
        self.assertFalse(market.valid(dict(book, asks=[dict(price=10900, qty=100)]), NOW))

    def test_malformed_or_mismatched_raw_quote_is_not_executable(self):
        for raw in ["", stream("sh600001"), stream() + stream()] + [
            stream(fields=fields)
            for fields in (
                {0: "51"},
                {2: "000001"},
                {3: "10.00000001"},
                {9: "9.991"},
                {9: "0", 10: "0"},
                {19: "NaN"},
                {20: "-9"},
                {21: "9.80"},
                {30: "yesterday"},
            )
        ]:
            self.read.return_value = raw
            with self.assertRaises(ValueError):
                market.fetch("600000")
        self.read.side_effect = OSError("provider PRIVATE_DATA")
        with self.assertRaises(ValueError) as error:
            market.fetch("600000")
        self.assertNotIn("PRIVATE_DATA", str(error.exception))

    def test_only_fresh_quotes_within_one_continuous_session_match(self):
        book = market.fetch("600000")
        self.assertTrue(market.valid(book, NOW + 15))
        for ts in (NOW - 1, NOW + 16, NOW + 86400):
            self.assertFalse(market.valid(book, ts))
        for clock, tick in (
            ("09:30", "09:29:59"),
            ("11:30", "11:29:59"),
            ("13:00", "12:59:58"),
            ("14:57", "14:56:59"),
            ("15:10", "15:10"),
        ):
            self.assertFalse(market.valid(dict(book, stamp=stamp(tick)), stamp(clock)))
        for date in ("2026-06-06", "2026-10-01", "2028-06-01"):
            ts = stamp("10:00", date)
            self.assertFalse(market.valid(dict(book, stamp=ts), ts))

    def test_no_locked_crossed_or_invalid_depth(self):
        book = market.fetch("600000")
        for changes in (
            dict(last=0),
            dict(last=10001),
            dict(halted=True),
            dict(bids=[], asks=[]),
            dict(asks=[book["bids"][0]]),
            dict(bids=[book["asks"][1]]),
            dict(asks=list(reversed(book["asks"]))),
            dict(bids=[dict(price=9900, qty=True)]),
            dict(bids=[dict(price=9900, qty=0)]),
            dict(bids=[dict(price=9901, qty=10)]),
            dict(asks=[dict(price=p, qty=1) for p in range(10010, 10070, 10)]),
        ):
            self.assertFalse(market.valid(dict(book, **changes), NOW))
        for side, missing in (("buy", "asks"), ("sell", "bids")):
            one_sided = dict(book, **{missing: []})
            self.assertTrue(market.valid(one_sided, NOW))
            self.assertEqual(market.take(one_sided[missing], side, 10000, 100), [])

    def test_walk_depth_in_place_with_partial_fills_and_limits(self):
        book = market.fetch("600000")
        self.assertEqual(market.take(book["asks"], "buy", 10010, 300), [(10010, 200)])
        self.assertEqual(market.take(book["asks"], "buy", 10020, 25), [(10020, 25)])
        self.assertEqual(market.take(book["asks"], "buy", 10020, 400), [(10020, 375)])
        self.assertEqual(market.take(book["asks"], "buy", 20000, 400), [])
        self.assertEqual(market.take(book["bids"], "sell", 10000, 100), [])
        self.assertEqual(market.take(book["bids"], "sell", 9980, 257), [(9990, 100), (9980, 157)])
        self.assertEqual(market.take(book["bids"], "sell", 9980, 300), [(9980, 143)])
        self.assertTrue(all(row["qty"] == 0 for row in book["asks"] + book["bids"]))
