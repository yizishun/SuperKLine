"""Synthetic mainland paper-order checks. No database, account or live feeds."""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import paper_market as market
import paper_risk as risk


STOCK = "600000.XSHG"
STAR = "688001.XSHG"
ETF = "510300.XSHG"


def stamp(clock, day="2026-06-01"):
    return int(datetime.fromisoformat(f"{day}T{clock}+08:00").timestamp())


def quote(timestamp, **changes):
    book = dict(
        symbol=STOCK,
        stamp=timestamp,
        last=10000,
        bids=[dict(price=9990, qty=400)],
        asks=[dict(price=10010, qty=100)],
        halted=False,
    )
    return dict(book, **changes)


def size(**changes):
    order = dict(
        symbol=STOCK,
        side="buy",
        limit=10000,
        size_pct=10,
        equity=100_000_000,
        cash=100_000_000,
        held=0,
        sellable=0,
        last=10000,
        max_buy_pct=20,
        max_position_pct=30,
    )
    return risk.quantity(**dict(order, **changes))


class Deadline(unittest.TestCase):
    def test_only_continuous_auction_seconds_count(self):
        for start, end in [
            ("08:30", "10:00"),
            ("09:30", "10:00"),
            ("10:59:59", "11:29:59"),
            ("11:00", "11:30"),
            ("11:00:01", "13:00:01"),
            ("11:15", "13:15"),
            ("11:29:59", "13:29:59"),
            ("11:30", "13:30"),
            ("12:59:59", "13:30"),
            ("13:00", "13:30"),
            ("14:27", "14:57"),
            ("14:40", "14:57"),
            ("14:56:59", "14:57"),
        ]:
            with self.subTest(start=start):
                self.assertEqual(risk.deadline(stamp(start)), stamp(end))

    def test_after_cutoff_and_closures_roll_into_next_session(self):
        for day, clock, target in [
            ("2026-06-01", "14:57", "2026-06-02"),
            ("2026-06-06", "10:00", "2026-06-08"),
            ("2026-06-18", "15:00", "2026-06-22"),
            ("2026-10-01", "12:00", "2026-10-08"),
            ("2026-12-31", "18:00", "2027-01-04"),
        ]:
            with self.subTest(day=day):
                self.assertEqual(risk.deadline(stamp(clock, day)), stamp("10:00", target))

    def test_missing_calendar_or_invalid_clock_fails_closed(self):
        for value in [None, True, 0, -1, stamp("10:00", "2028-01-03"), stamp("15:00", "2027-12-31")]:
            with self.subTest(ts=value), self.assertRaises(ValueError):
                risk.deadline(value)


class ReferenceBook(unittest.TestCase):
    def test_live_requires_fresh_executable_depth_and_current_price_band(self):
        now = stamp("10:10")
        risk.check_book(quote(now - 15), now, 10000)
        for invalid in [
            quote(now - 16),
            quote(now + 1),
            quote(now, halted=True),
            quote(now, bids=[], asks=[]),
            quote(now, bids=[dict(price=10020, qty=200)]),
            quote(now, asks=[dict(price=10010, qty=0)]),
        ]:
            with self.subTest(book=invalid), self.assertRaises(ValueError):
                risk.check_book(invalid, now, 10000)
        with self.assertRaises(ValueError):
            risk.check_book(quote(now, band=(9500, 10100)), now, 10200)

    def test_lunch_needs_nearby_morning_close_not_yesterday_or_reopening(self):
        noon = stamp("12:00")
        for clock in ("11:15", "11:29:59", "11:30"):
            risk.check_book(quote(stamp(clock), bids=[], asks=[]), noon, 9900)
        for when in [stamp("11:14:59"), stamp("11:30:01"), noon + 1, stamp("15:00", "2026-05-29")]:
            with self.subTest(when=when), self.assertRaises(ValueError):
                risk.check_book(quote(when), noon, 10000)
        with self.assertRaises(ValueError):
            risk.check_book(quote(stamp("11:30")), stamp("13:00"), 10000)

    def test_lunch_orders_still_observe_the_sessions_price_band(self):
        close, noon = stamp("11:30"), stamp("12:15")
        for band in [(9900, 10020), (9999, 10300), (9900,), ("bad", 10100)]:
            with self.subTest(band=band), self.assertRaises(ValueError):
                risk.check_book(quote(close, band=band), noon, 10100)
        risk.check_book(quote(close, band=(9900, 10100)), noon, 10100)

    def test_restamped_lunch_needs_same_symbol_date_time_and_exact_price(self):
        noon, close = stamp("12:00"), stamp("11:30")
        bar = dict(symbol=ETF, stamp=close, price=4017)
        book = quote(noon, symbol=ETF, last=4017, morning_close=bar, bids=[], asks=[])
        self.assertEqual(risk.check_book(book, noon, 4017), close)
        self.assertEqual(book["stamp"], noon)
        for bad in (
            None, {}, dict(bar, symbol=STOCK), dict(bar, stamp=close - 86400),
            dict(bar, stamp=close - 60), dict(bar, price=4018), dict(bar, price=4017.0),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "11:30"):
                risk.check_book(dict(book, morning_close=bad), noon, 4017)
        for invalid in (
            dict(book, stamp=noon + 1), dict(book, stamp=noon - 86400),
            dict(book, halted=True), dict(book, band=(4050, 4100)),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                risk.check_book(invalid, noon, 4017)
        with self.assertRaisesRegex(ValueError, "3%"):
            risk.check_book(book, noon, 4140)

    def test_morning_evidence_never_promotes_lunch_depth_to_live(self):
        noon, reopen = stamp("12:59:59"), stamp("13:00")
        bar = dict(symbol=STOCK, stamp=stamp("11:30"), price=10000)
        book = quote(noon, morning_close=bar)
        self.assertEqual(risk.check_book(book, noon, 10000), bar["stamp"])
        with self.assertRaisesRegex(ValueError, "盘口"):
            risk.check_book(book, reopen, 10000)
        self.assertEqual(risk.check_book(quote(reopen), reopen, 10000), reopen)

    def test_close_reference_window_and_prior_day_band(self):
        evening = stamp("18:00")
        for clock in ("14:45", "14:57", "15:00", "16:39", "17:00"):
            # The prior session's band does not apply to tomorrow's order.
            risk.check_book(quote(stamp(clock), bids=[], asks=[], band=(9800, 10100)), evening, 10200)
        for clock in ("11:30", "14:44:59", "17:00:01"):
            with self.subTest(clock=clock), self.assertRaises(ValueError):
                risk.check_book(quote(stamp(clock)), evening, 10000)
        with self.assertRaises(ValueError):
            risk.check_book(quote(stamp("15:00")), stamp("14:59"), 10000)

    def test_only_last_completed_session_across_weekends_and_holidays(self):
        for current, previous, wrong in [
            ("2026-06-01", "2026-05-29", "2026-05-28"),
            ("2026-06-20", "2026-06-18", "2026-06-19"),
            ("2026-06-22", "2026-06-18", "2026-06-17"),
            ("2026-10-08", "2026-09-30", "2026-10-07"),
            ("2027-01-04", "2026-12-31", "2026-12-30"),
        ]:
            with self.subTest(day=current):
                now = stamp("09:00", current)
                risk.check_book(quote(stamp("15:00", previous)), now, 10000)
                with self.assertRaises(ValueError):
                    risk.check_book(quote(stamp("15:00", wrong)), now, 10000)
                with self.assertRaises(ValueError):
                    risk.check_book(quote(stamp("08:59", current)), now, 10000)

    def test_three_percent_limit_is_inclusive_and_never_rounded_up(self):
        now = stamp("10:10")
        for limit in (9700, 10300):
            risk.check_book(quote(now), now, limit)
        for limit in (9690, 10310, 9991, True, 0, "10000"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                risk.check_book(quote(now), now, limit)
        etf = quote(stamp("15:00"), symbol=ETF, last=1001, bids=[], asks=[])
        risk.check_book(etf, stamp("18:00"), 1031)
        with self.assertRaises(ValueError):
            risk.check_book(etf, stamp("18:00"), 1032)

    def test_invalid_reference_never_uses_fallback_prices(self):
        now = stamp("17:30")
        close = stamp("15:00")
        for invalid in [
            None,
            {},
            quote(close, halted=True),
            quote(close, halted=0),
            quote(close, last=0),
            quote(close, last=True),
            quote(close, last=10001),
            quote(close, symbol="AAPL.US"),
            quote(close, symbol="600000"),
            quote(0),
            quote(None),
        ]:
            with self.subTest(quote=invalid), self.assertRaises(ValueError):
                risk.check_book(invalid, now, 10000)


class Size(unittest.TestCase):
    def test_minimum_whole_percent_includes_fees_and_matches_execution(self):
        for code, limit, equity, expected in (
            (STOCK, 25890, 100_000_000, 3),
            (STOCK, 26140, 100_000_000, 3),
            (STOCK, 19950, 100_000_000, 2),
            (STOCK, 19960, 100_000_000, 3),
            (STOCK, 25890, 150_000_000, 2),
            (STAR, 25000, 100_000_000, 6),
            (ETF, 9950, 100_000_000, 1),
            (ETF, 9951, 100_000_000, 2),
            (STOCK, 200000, 100_000_000, 21),
        ):
            with self.subTest(code=code, price=limit, equity=equity):
                self.assertEqual(risk.minimum_buy_pct(code, limit, equity), expected)
                args = dict(symbol=code, limit=limit, last=limit, equity=equity,
                            cash=equity, max_buy_pct=30, max_position_pct=30)
                self.assertGreaterEqual(size(**args, size_pct=expected), market.instrument(code)["minimum"])
                if expected > 1:
                    with self.assertRaisesRegex(ValueError, "不足一手"):
                        size(**args, size_pct=expected - 1)
        for limit, equity in [(25891, 100_000_000), (0, 10), (10000, 0), (10000, -1)]:
            with self.assertRaises(ValueError):
                risk.minimum_buy_pct(STOCK, limit, equity)

    def test_size_budget_and_available_cash_both_cover_fees(self):
        # 1,000 shares at 10 would use the entire proposed 10,000 before fees.
        self.assertEqual(size(), 900)
        self.assertEqual(size(cash=1_005_000), 100)
        for params in (dict(cash=1_004_999), dict(size_pct=1), dict(cash=0)):
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, "不足一手"):
                size(**params)
        self.assertEqual(size(cash=20_006_000, size_pct=30, max_buy_pct=30), 2000)
        self.assertEqual(size(cash=20_005_999, size_pct=30, max_buy_pct=30), 1900)

    def test_total_holding_uses_more_conservative_price_not_just_sellable(self):
        self.assertEqual(size(held=800, max_position_pct=10), 200)
        for prices in [dict(last=10100), dict(limit=10100)]:
            self.assertEqual(size(held=800, sellable=0, max_position_pct=10, **prices), 100)
            with self.assertRaisesRegex(ValueError, "仓位"):
                size(held=900, sellable=0, max_position_pct=10, **prices)

    def test_star_and_etf_use_their_actual_increments(self):
        self.assertEqual(size(symbol=STAR, cash=2_015_000), 201)
        with self.assertRaisesRegex(ValueError, "200"):
            size(symbol=STAR, cash=2_004_999)
        self.assertEqual(size(symbol=ETF, last=1001, limit=1001, cash=105100), 100)
        with self.assertRaisesRegex(ValueError, "不足一手"):
            size(symbol=ETF, last=1001, limit=1001, cash=105099)

    def test_sells_use_available_quantity_and_only_full_exit_can_clear_odd_lots(self):
        args = dict(side="sell", held=900, sellable=350, cash=0, max_position_pct=1)
        self.assertEqual(size(size_pct=50, **args), 100)
        self.assertEqual(size(size_pct=99, **args), 300)
        self.assertEqual(size(size_pct=100, **args), 350)
        self.assertEqual(size(symbol=STAR, size_pct=60, **args), 210)
        self.assertEqual(size(symbol=STAR, side="sell", held=90, sellable=33, size_pct=100), 33)
        for pct in [0, 1, 101]:
            with self.subTest(pct=pct), self.assertRaises(ValueError):
                size(size_pct=pct, **args)
        with self.assertRaisesRegex(ValueError, "可卖"):
            size(side="sell", held=500, sellable=0, size_pct=100)
        with self.assertRaisesRegex(ValueError, "费用"):
            size(side="sell", held=1, sellable=1, limit=1000, last=1000, size_pct=100)

    def test_invalid_values_cannot_silently_change_proposed_risk(self):
        for params in [
            dict(size_pct=0),
            dict(size_pct=21),
            dict(size_pct=True),
            dict(size_pct=10.0),
            dict(limit=0),
            dict(limit=10001),
            dict(last=0),
            dict(equity=-1),
            dict(held=-1),
            dict(sellable=1),
            dict(cash=1.2),
            dict(max_buy_pct=0),
            dict(max_position_pct=101),
            dict(symbol="AAPL.US"),
            dict(side="short"),
        ]:
            with self.subTest(params=params), self.assertRaises(ValueError):
                size(**params)

    def test_final_order_passes_the_same_market_validation_as_manual_orders(self):
        with patch.object(market, "validate", wraps=market.validate) as validate:
            size()
            size(side="sell", held=100, sellable=100, size_pct=100)
            self.assertEqual(validate.call_count, 2)
        with self.assertRaises(ValueError):
            size(symbol=STAR, limit=100, last=100, size_pct=20)
