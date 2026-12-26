"""Offline daily/interval market aggregation and exact-session checks."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import market


DAYS = ["2023-12-29", "2024-02-29", "2024-03-22", "2024-03-25", "2024-03-26", "2024-03-27",
        "2024-03-28", "2024-03-29"]
DAY = DAYS[-1]


def stock(symbol, price, change, cap):
    return dict(symbol=symbol, name="示例", industry="银行", close=price, dayChange=change, cap=cap)


A, B = "600000.XSHG", "000001.XSHE"
PRICES = {A: stock(A, 10, 3, 300), B: stock(B, 20, -1, 100)}


class MarketTests(unittest.TestCase):
    def setUp(self):
        for clear in [market._cache.clear, market._actions.cache_clear, market._history.cache_clear]:
            clear()
            self.addCleanup(clear)

    def test_period_boundaries_use_previous_trading_close_and_calendar_month(self):
        self.assertEqual(market._base(DAYS, "day"), "2024-03-28")
        self.assertEqual(market._base(DAYS, "5d"), "2024-03-22")
        self.assertEqual(market._base(DAYS, "1m"), "2024-02-29")
        self.assertEqual(market._base(DAYS, "3m"), "2023-12-29")
        self.assertEqual(market._base(["2024-02-29", "2024-03-31"], "1m"), "2024-02-29")
        with self.assertRaises(ValueError):
            market.snapshot("1y")

    def test_sessions_and_market_scope_are_verified(self):
        def raw(code, day=DAY):
            return dict(SECUCODE=code, TRADE_DATE=day, CLOSE_PRICE=10, CHANGE_RATE=3,
                        SECURITY_NAME_ABBR="样本", BOARD_NAME="银行", TOTAL_MARKET_CAP=300)
        data = [raw(v) for v in ["600000.SH", "900001.SH", "300750.SZ", "920001.BJ", "510300.SH"]]
        result = dict(data=data, count=len(data))
        with patch.object(market.company, "_query", return_value={"result": result}):
            self.assertEqual(set(market._prices(DAY, detailed=True)), {A, "300750.XSHE"})
            result["count"] += 1
            with self.assertRaises(ValueError):
                market._prices(DAY)
            data.append(raw("600000.SH"))
            with self.assertRaises(ValueError):
                market._prices(DAY)
            data[-1] = raw("000001.SZ", DAYS[-2])
            with self.assertRaises(ValueError):
                market._prices(DAY)

    def test_suspensions_are_not_flat_and_notices_must_cover_the_session(self):
        def notice(code, start, end):
            return dict(SECUCODE=code, SUSPEND_START_TIME=start, SUSPEND_END_TIME=end)
        rows = [notice("600000.SH", DAY + " 09:30:00", None),
                notice("000001.SZ", "2024-04-01 09:30:00", None),
                notice("600001.SH", DAY + " 09:30:00", DAY + " 10:00:00"),
                notice("600002.SH", DAYS[-2] + " 09:30:00", DAYS[-2] + " 15:00:00")]
        with patch.object(market.company, "_query", return_value={"result": dict(count=4, data=rows)}):
            halted = market._suspended(DAY)
        self.assertEqual(halted, {A})
        flat = {code: dict(r, dayChange=0) for code, r in PRICES.items()}
        counts = market._compose("day", DAYS, flat, {}, halted)["breadth"]
        self.assertEqual((counts["flat"], counts["missing"]), (1, 1))
        self.assertIsNone(counts["amount"])
        self.assertEqual(market._compose("day", DAYS, flat, {}, None)["breadth"]["missing"], 2)

    def test_same_day_supplements_amount_and_new_session_moves_both_period_boundaries(self):
        quotes = dict(date=DAY, time="14:00", quotes={
            A: dict(close=11, change=10, amount=500), B: dict(close=18, change=-10, amount=200)})
        snapshot = market._compose("day", DAYS, PRICES, quotes, set())
        self.assertFalse(snapshot["live"])
        self.assertEqual(snapshot["stocks"][0]["close"], 10)
        self.assertEqual(snapshot["industries"][0]["change"], 1)
        self.assertEqual(snapshot["breadth"]["amount"], 700)
        quotes["date"] = "2024-04-01"
        with patch.object(market, "_history", return_value={A: 10}), patch.object(market, "_actions", return_value={}):
            current = market._compose("5d", DAYS, PRICES, quotes, set())
        self.assertTrue(current["live"])
        self.assertEqual(current["baseDate"], "2024-03-25")
        self.assertEqual(current["stocks"][0]["cap"], 330)
        self.assertEqual(current["industries"][0]["missing"], 1)
        self.assertEqual(current["industries"][0]["change"], 10)
        self.assertEqual(current["breadth"]["down"], 1)
        self.assertEqual(PRICES[A]["cap"], 300)
        del quotes["quotes"][B]
        fallback = market._compose("day", DAYS, PRICES, quotes, set())
        self.assertEqual(fallback["date"], DAY)
        self.assertIsNone(fallback["breadth"]["amount"])

    def test_missing_live_quotes_cannot_be_reported_as_full_turnover(self):
        prices = {f"6000{i:02d}.XSHG": stock(f"6000{i:02d}.XSHG", 10, 1, 100) for i in range(20)}
        quotes = dict(date="2024-04-01", time="10:00", quotes={
            code: dict(close=11, change=10, amount=500) for code in list(prices)[1:]})
        data = market._compose("day", DAYS, prices, quotes, set())
        self.assertTrue(data["live"])
        self.assertEqual(data["breadth"]["missing"], 1)
        self.assertIsNone(data["breadth"]["amount"])
        self.assertIsNone(data["industries"][0]["amount"])

    def test_ex_dates_use_tax_inclusive_dividends_on_then_held_shares_across_pages(self):
        def action(day, bonus, cash):
            return dict(result=dict(count=2, pages=2, data=[
                dict(SECUCODE="600000.SH", EX_DIVIDEND_DATE=day, BONUS_IT_RATIO=bonus, PRETAX_BONUS_RMB=cash)]))
        # 1 share becomes 1.5 and receives 1 RMB. Next dividend pays 2 RMB per share.
        with patch.object(market.company, "_read", side_effect=[
                action(DAY, None, 20), action(DAYS[-3], 5, 10)]) as read:
            events = market._actions(DAYS[-4], DAY)
            self.assertEqual(parse_qs(urlparse(read.call_args.args[0]).query)["pageNumber"], ["2"])
            self.assertEqual(market._change(10, 6, events[A]), 30)
        with patch.object(market, "_actions", side_effect=TimeoutError), patch.object(market, "_history", return_value={A: 8}):
            snapshot = market._compose("1m", DAYS, PRICES, {}, set())
            self.assertFalse(snapshot["adjusted"])
            self.assertEqual(snapshot["stocks"][0]["change"], 25)

    def test_stale_result_is_labeled_and_only_used_for_its_period(self):
        with patch.object(market, "_calendar", side_effect=[DAYS, TimeoutError, TimeoutError]), \
             patch.object(market, "_prices", return_value=PRICES), patch.object(market, "_suspended", return_value=set()), \
             patch.object(market.market_quotes, "latest", side_effect=TimeoutError):
            first = market.snapshot()
            self.assertFalse(first["stale"])
            last = market.snapshot(refresh=True)
            self.assertTrue(last["stale"])
            self.assertEqual(first["date"], last["date"])
            with self.assertRaises(ValueError):
                market.snapshot("3m", refresh=True)
