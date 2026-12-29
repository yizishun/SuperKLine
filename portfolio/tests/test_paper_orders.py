"""Paper execution invariants using synthetic Shanghai books and isolated storage."""

import importlib.util
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]

import holdings
import paper_market
import paper_store as store


STOCK = "600000.XSHG"
OTHER = "000001.XSHE"
ETF = "510300.XSHG"
ACCOUNTS = ("free", "event", "value", "trend", "probe")
INITIAL = Decimal("100000.00")


def stamp(clock, day="2026-06-01"):
    return int(datetime.fromisoformat(f"{day}T{clock}+08:00").timestamp())


NOW = stamp("10:00")
TOMORROW = stamp("10:00", "2026-06-02")


def book(ts, symbol=STOCK, *, asks=((10100, 500),), bids=((9900, 500),), last=10000, halted=False):
    """One public snapshot. Depth uses integer milli-yuan and individual shares."""

    def side(levels):
        return [dict(price=price, qty=qty) for price, qty in levels]

    return dict(
        symbol=symbol, name="模拟标的", last=last, stamp=ts, halted=halted, bids=side(bids), asks=side(asks)
    )


def account(data):
    return next(a for a in data["accounts"] if a["id"] == data["account"])


def amounts(row, *fields):
    return tuple(Decimal(row[field]) for field in fields)


class PaperOrders(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(holdings, HOME=self.home, DATABASE=self.home / "private.sqlite3"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Unexpected network request")))
        self.fetch = self.enterContext(patch.object(paper_market, "fetch", side_effect=self.quote))
        self.ts = NOW
        self.sequence = 0

    def quote(self, symbol, *args, **kwargs):
        if symbol == ETF:
            return book(self.ts, symbol, last=1000, asks=[(1001, 500)], bids=[(999, 500)])
        return book(self.ts, symbol)

    def request(self, qty=100, price="10.20", **changes):
        self.sequence += 1
        body = dict(
            op="place",
            symbol=STOCK,
            side="buy",
            price=price,
            qty=qty,
            account="free",
            requestId=f"paper-order-{self.sequence:08d}",
        )
        return dict(body, **changes)

    def place(self, *args, **kwargs):
        return store.handle(self.request(*args, **kwargs), self.ts)

    def cancel(self, order, strategy="free"):
        return store.handle(dict(op="cancel", id=order["id"], account=strategy), self.ts)

    def view(self, strategy="free"):
        return store.handle(None, self.ts, account=strategy)

    def tick(self, symbol=STOCK, **kwargs):
        self.ts += 1
        snapshot = book(self.ts, symbol, **kwargs)
        store.process(snapshot, self.ts)
        return snapshot

    def check_balance(self, data):
        # The complete short ledger must reconcile to cash, irrespective of
        # how many order reservations, revisions or fills were made.
        a = account(data)
        cash, frozen, available, market, equity, pnl, booked, unrealized = amounts(
            a, "cash", "frozen", "available", "marketValue", "equity", "pnl", "realized", "unrealized"
        )
        self.assertEqual(cash, available + frozen)
        self.assertGreaterEqual(min(available, frozen), 0)
        self.assertEqual(cash, sum(Decimal(row["delta"]) for row in data["ledger"]))
        self.assertEqual(frozen, sum(Decimal(order["frozen"]) for order in data["orders"]))
        self.assertEqual(a["pending"], sum(order["status"] in ("open", "partial") for order in data["orders"]))
        self.assertEqual(market, sum(Decimal(p["value"]) for p in data["positions"]))
        self.assertEqual(equity, cash + market)
        self.assertEqual(pnl, equity - INITIAL)
        self.assertEqual(pnl, booked + unrealized)
        for position in data["positions"]:
            self.assertGreaterEqual(min(position["available"], position["frozen"], position["today"]), 0)
            self.assertEqual(position["qty"], position["available"] + position["frozen"] + position["today"])
        for order in data["orders"]:
            fills = [f for f in data["fills"] if f["orderId"] == order["id"]]
            self.assertEqual(order["filled"], sum(f["qty"] for f in fills))
            self.assertLessEqual(order["filled"], order["qty"])
            self.assertEqual(Decimal(order["fees"]), sum(Decimal(f["fees"]) for f in fills))
            for fill in fills:
                execution, limit = Decimal(fill["price"]), Decimal(order["price"])
                self.assertTrue(execution <= limit if order["side"] == "buy" else execution >= limit)

    def test_five_separate_ledgers_initialized_once_no_real_portfolio(self):
        for code in ACCOUNTS:
            data = self.view(code)
            self.assertEqual({a["id"] for a in data["accounts"]}, set(ACCOUNTS))
            self.assertEqual(data["account"], code)
            self.assertEqual(amounts(account(data), "initial", "cash", "available"), (INITIAL,) * 3)
            self.assertEqual([e["type"] for e in data["ledger"]], ["initial"])
            self.assertFalse(data["positions"] or data["orders"] or data["fills"])
            self.check_balance(data)
        self.assertFalse(holdings.DATABASE.exists())
        self.fetch.assert_not_called()
        with self.assertRaises(ValueError):
            self.view("unknown")

    def test_daily_turnover_sums_fills_before_fees_and_keeps_order_days_separate(self):
        self.place(300)
        self.assertEqual(self.view()["auto"]["today"]["turnoverPct"], "0.00")
        self.tick(asks=[(10100, 100)])
        self.assertEqual(self.view()["auto"]["today"]["turnoverAmount"], "1010.00")
        self.tick(asks=[(10000, 200)])
        today = self.view()["auto"]["today"]
        self.assertEqual(today,dict(day="2026-06-01",buys=0,turnoverAmount="3010.00",
                                    turnoverPct="3.01",base="initial"))
        self.ts = TOMORROW
        self.place(300, "9.90", side="sell")
        self.tick(bids=[(9900,100)])
        self.tick(bids=[(9900,200)])
        self.place(100, symbol=OTHER)
        self.tick(OTHER)
        self.assertIsNone(self.view()["auto"]["today"]["turnoverPct"])
        with store.transaction(self.ts) as db:
            db.execute("INSERT INTO equity_closes VALUES(?,?,?,?)", ("2026-06-01","free",99_500_000,NOW))
        self.ts = stamp("15:10", "2026-06-02")
        snapshot = self.view()
        self.assertEqual(snapshot["session"]["day"],"2026-06-03")
        self.assertEqual(snapshot["auto"]["today"],dict(day="2026-06-02",buys=0,turnoverAmount="3980.00",
                                                         turnoverPct="4.00",base="previous"))
        self.assertEqual(account(snapshot)["todaySellCount"], 1)
        other = self.view("event")
        self.assertEqual(other["auto"]["today"]["turnoverAmount"], "0.00")
        self.assertEqual(other["accounts"][0]["todaySellCount"], 1)
        self.assertEqual(account(other)["todaySellCount"], 0)

    def test_next_book_only_no_fill_on_last_price_or_same_instant(self):
        # The quote used for placement already crosses the limit. It cannot fill the order.
        data = self.place(300)
        (order,) = data["orders"]
        self.assertEqual((order["status"], order["filled"]), ("open", 0))
        self.assertEqual(amounts(account(data), "frozen", "available"), (3065, 96935))
        for snapshot in (book(NOW - 1), book(NOW), book(NOW + 5)):
            store.process(snapshot, NOW)
        self.tick(asks=[], last=9000)
        self.tick(asks=[(10210, 500)])  # ask above the buy limit
        self.tick(halted=True)
        self.assertFalse(self.view()["fills"])
        self.tick(asks=[(10200, 300)])
        data = self.view()
        self.assertEqual(data["orders"][0]["status"], "filled")
        self.assertEqual(amounts(account(data), "frozen", "available"), (0, 96935))
        self.assertEqual(amounts(data["fills"][0], "price", "amount", "fees"), (Decimal("10.2"), 3060, 5))
        self.check_balance(data)

    def test_stale_and_lunch_snapshots_cannot_fill_even_after_resume(self):
        self.place()
        store.process(book(NOW + 1), NOW + 60)
        self.ts = stamp("11:30")
        store.process(book(self.ts), self.ts)
        store.process(book(self.ts - 1), self.ts)
        self.ts = stamp("13:00")
        store.process(book(self.ts - 1), self.ts)
        self.assertFalse(self.view()["fills"])
        self.tick()
        self.assertEqual(self.view()["orders"][0]["status"], "filled")

    def test_buy_walks_depth_and_cancel_only_returns_unfilled_reservation(self):
        self.place(300)
        self.tick(asks=[(10000, 60), (10050, 90), (10210, 900)])
        data = self.view()
        (order,) = data["orders"]
        self.assertEqual((order["status"], order["filled"]), ("partial", 150))
        self.assertEqual(amounts(order, "average", "fees"), (Decimal("10.03"), 5))
        self.assertEqual(
            amounts(account(data), "cash", "frozen", "available"), (Decimal("98490.50"), 1530, Decimal("96960.50"))
        )
        self.check_balance(data)
        with self.assertRaises(ValueError):
            self.cancel(order, "trend")
        cancelled = self.cancel(order)
        self.assertEqual(cancelled["orders"][0]["status"], "cancelled")
        self.assertEqual(amounts(account(cancelled), "frozen", "available"), (0, Decimal("98490.50")))
        self.assertEqual(self.cancel(order)["ledger"], cancelled["ledger"])
        self.tick()
        data = self.view()
        self.assertEqual(data["positions"][0]["qty"], 150)
        self.assertEqual(data["fills"], cancelled["fills"])
        self.check_balance(data)

    def test_fee_rounding_is_cumulative_per_order_and_realized_pnl_reconciles(self):
        placed = self.place(4000, "10.25")
        self.assertEqual(Decimal(account(placed)["frozen"]), Decimal("41012.30"))
        # 10,000 -> 20,050 -> 40,250, including two exact half-cent ties.
        for price, qty, fees, reserve in [
            (10000, 1000, "5", "30757.23"),
            (10050, 1000, "6.02", "20506.15"),
            (10100, 2000, "12.08", "0"),
        ]:
            self.tick(asks=[(price, qty)])
            data = self.view()
            self.assertEqual(amounts(data["orders"][0], "fees", "frozen"), (Decimal(fees), Decimal(reserve)))
            self.check_balance(data)
        self.assertEqual(amounts(account(data), "cash", "frozen"), (Decimal("59737.92"), 0))
        self.ts = TOMORROW
        self.place(4000, "10.20", side="sell")
        self.tick(bids=[(10230, 4000)], asks=[(10240, 100)])
        data = self.view()
        sale = next(o for o in data["orders"] if o["side"] == "sell")
        self.assertEqual(amounts(sale, "fees"), (Decimal("32.74"),))
        self.assertFalse(data["positions"])
        self.assertEqual(
            amounts(account(data), "cash", "realized", "unrealized"), (Decimal("100625.18"), Decimal("625.18"), 0)
        )
        self.check_balance(data)

    def test_mixed_trade_dates_freeze_only_eligible_shares_and_no_shorting(self):
        with self.assertRaises(ValueError):
            self.place(100, side="sell")
        self.place(300)
        self.tick(asks=[(10000, 300)])
        with self.assertRaises(ValueError):
            self.place(100, side="sell")
        self.ts = TOMORROW
        self.assertEqual(self.view()["positions"][0]["available"], 300)
        self.place(100)
        self.tick(asks=[(10100, 100)])
        data = self.place(200, "10.20", side="sell")
        (position,) = data["positions"]
        self.assertEqual((position["available"], position["frozen"], position["today"]), (100, 200, 100))
        with self.assertRaises(ValueError):
            self.place(200, "10.20", side="sell")
        self.tick(bids=[(10210, 80), (10190, 200)], asks=[(10220, 100)])
        data = self.view()
        (position,) = data["positions"]
        self.assertEqual((position["available"], position["frozen"], position["today"]), (100, 120, 100))
        self.check_balance(data)
        sale = next(o for o in data["orders"] if o["side"] == "sell")
        data = self.cancel(sale)
        self.assertEqual(data["positions"][0]["available"], 220)
        self.check_balance(data)
        self.ts += 86400
        self.assertEqual(self.view()["positions"][0]["available"], 320)

    def test_half_cent_basis_split_reconciles_partial_and_final_sale(self):
        self.place(800)
        self.tick(asks=[(10000, 800)])
        self.ts = TOMORROW
        self.place(100, "10.00", side="sell")
        self.tick(bids=[(10000, 100)])
        data = self.view()
        # One eighth of 8,005.00 is 1,000.625. Independently rounding both
        # P&L components away from zero would invent a one-cent loss.
        self.assertEqual(Decimal(account(data)["pnl"]), Decimal("-10.50"))
        self.assertEqual(data["positions"][0]["pnl"], account(data)["unrealized"])
        self.check_balance(data)
        self.place(700, "10.00", side="sell")
        self.tick(bids=[(10000, 700)])
        flat = self.view()
        self.assertEqual(amounts(account(flat), "realized", "unrealized"), (-19, 0))
        self.check_balance(flat)

    def test_no_borrowing_even_for_commission_or_pending_other_symbols(self):
        with self.assertRaises(ValueError):
            self.place(10000, "10.00")
        data = self.place(9900, "10.00")
        self.assertEqual(Decimal(account(data)["available"]), Decimal("970.30"))
        with self.assertRaises(ValueError):
            self.place(100, "10.00", symbol=OTHER)
        after = self.cancel(data["orders"][0])
        self.assertEqual(amounts(account(after), "cash", "available"), (INITIAL, INITIAL))
        self.assertEqual(len(self.place(100, symbol=OTHER)["orders"]), 2)
        self.check_balance(self.view())

    def test_depth_shared_in_one_ledger_independent_between_strategies(self):
        for strategy in ACCOUNTS:
            self.place(200, account=strategy)
        self.place(100)
        snapshot = self.tick(asks=[(10000, 120)])
        # A replay, even with a revised size, cannot restore consumed liquidity.
        store.process(snapshot, self.ts)
        store.process(book(self.ts, asks=[(10000, 10000)]), self.ts + 1)
        for strategy in ACCOUNTS:
            data = self.view(strategy)
            self.assertEqual(sum(o["filled"] for o in data["orders"]), 120)
            self.assertEqual(data["positions"][0]["qty"], 120)
            self.check_balance(data)
        self.tick(asks=[(10000, 1000)])
        for strategy in ACCOUNTS:
            self.assertEqual(self.view(strategy)["positions"][0]["qty"], 300 if strategy == "free" else 200)

    def test_buy_priority_better_price_then_earlier_order(self):
        for limit in ("10.10", "10.30", "10.30"):
            self.place(100, limit)
            self.ts += 1

        def filled():
            return [o["filled"] for o in sorted(self.view()["orders"], key=lambda o: o["id"])]

        self.tick(asks=[(10090, 150)])
        self.assertEqual(filled(), [0, 100, 50])
        self.tick(asks=[(10110, 500)])
        self.assertEqual(filled(), [0, 100, 100])
        self.tick(asks=[(10100, 100)])
        self.assertEqual(filled(), [100, 100, 100])
        self.check_balance(self.view())

    def test_sell_priority_lowest_then_earliest_and_only_incremental_tax(self):
        self.place(400)
        self.tick(asks=[(10000, 400)])
        self.ts = TOMORROW
        for limit in ("10.30", "10.15", "10.15"):
            self.place(100, limit, side="sell")
            self.ts += 1
        self.tick(bids=[(10350, 150)], asks=[(10360, 100)])
        data = self.view()
        sales = sorted((o for o in data["orders"] if o["side"] == "sell"), key=lambda o: o["id"])
        self.assertEqual([o["filled"] for o in sales], [0, 100, 50])
        self.assertEqual(data["positions"][0]["frozen"], 150)
        self.check_balance(data)
        self.tick(bids=[(10200, 500)], asks=[(10210, 100)])
        data = self.view()
        # Proceeds 2,062.50 minus 10.00 commissions, 1.03 tax and 2,002.50 cost.
        self.assertEqual(amounts(account(data), "cash", "realized"), (Decimal("98046.47"), Decimal("48.97")))
        self.assertEqual(data["positions"][0]["frozen"], 100)
        self.check_balance(data)

    def test_repeat_request_and_book_after_reopening_database(self):
        body = self.request(300)
        first = store.handle(body, self.ts)
        snapshot = self.tick(asks=[(10000, 100)])
        before = self.view()
        spec = importlib.util.spec_from_file_location("paper_store_reopened", store.__file__)
        reopened = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: reopened}):
            spec.loader.exec_module(reopened)
            self.fetch.side_effect = AssertionError("Duplicate submission must not contact the market")
            reopened.handle(dict(body, symbol="600000"), self.ts + 2)
            reopened.process(snapshot, self.ts + 2)
            after = reopened.handle(None, self.ts + 2)
        self.assertEqual(after["orders"][0]["id"], first["orders"][0]["id"])
        for key in ("orders", "ledger", "positions", "fills"):
            self.assertEqual(before[key], after[key])
        with self.assertRaises(store.Conflict):
            store.handle(dict(body, qty=200), self.ts + 3)
        self.check_balance(after)

    def test_partial_expires_at_session_cutoff_and_later_order_belongs_to_next_day(self):
        self.place(300)
        self.tick(asks=[(10000, 100)])
        self.ts = stamp("14:57")
        data = self.view()
        self.assertEqual(data["orders"][0]["status"], "expired")
        self.assertEqual(Decimal(account(data)["frozen"]), 0)
        self.assertEqual(data["positions"][0]["qty"], 100)
        self.assertEqual(self.view()["ledger"], data["ledger"])
        with self.assertRaises(ValueError):
            self.place(day="2026-06-01")
        self.fetch.side_effect = None
        self.fetch.return_value = book(self.ts, bids=[], asks=[])
        pending = self.place(day="2026-06-02")
        (order,) = [o for o in pending["orders"] if o["status"] == "open"]
        self.assertEqual(order["day"], "2026-06-02")
        self.tick()
        self.assertEqual(len(self.view()["fills"]), 1)
        self.ts = TOMORROW
        self.tick()
        data = self.view()
        self.assertEqual(data["positions"][0]["qty"], 200)
        self.check_balance(data)

    def test_queued_order_skips_exchange_holiday_and_weekend(self):
        self.ts = stamp("15:30", "2026-06-18")
        self.fetch.side_effect = None
        self.fetch.return_value = book(stamp("15:00", "2026-06-18"), bids=[], asks=[])
        placed = self.place(day="2026-06-22")
        self.assertEqual(placed["orders"][0]["day"], "2026-06-22")
        for day in ("2026-06-19", "2026-06-20", "2026-06-21"):
            self.ts = stamp("10:00", day)
            self.tick()
            self.assertEqual(self.view()["orders"][0]["status"], "open")
        self.ts = stamp("09:30", "2026-06-22")
        self.tick()
        data = self.view()
        self.assertEqual(data["orders"][0]["status"], "filled")
        self.assertEqual(data["positions"][0]["available"], 0)
        self.check_balance(data)

    def test_invalid_requests_unavailable_and_halted_securities_do_not_reserve(self):
        for updates in [
            dict(qty=0),
            dict(qty=101),
            dict(qty=True),
            dict(price="10.001"),
            dict(price="-1"),
            dict(price="NaN"),
            dict(side="short"),
            dict(symbol="AAPL.US"),
            dict(symbol="600000.SZ"),
            dict(account="real"),
            dict(requestId="invalid"),
            dict(day="2026-06-02"),
            dict(extra="unexpected"),
        ]:
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                store.handle(self.request(**updates), self.ts)
        self.fetch.side_effect = OSError("synthetic outage")
        with self.assertRaises(ValueError):
            self.place()
        self.fetch.side_effect = None
        self.fetch.return_value = book(self.ts, halted=True)
        with self.assertRaises(ValueError):
            self.place()
        data = self.view()
        self.assertFalse(data["orders"] or data["fills"])
        self.assertEqual(Decimal(account(data)["available"]), INITIAL)
        self.check_balance(data)

    def test_etf_tick_precision_t_plus_one_and_no_stock_stamp_duty(self):
        self.place(1000, "1.002", symbol=ETF)
        self.tick(ETF, last=1001, bids=[(1000, 1000)], asks=[(1001, 1000)])
        with self.assertRaises(ValueError):
            self.place(1000, "1.000", symbol=ETF, side="sell")
        self.ts = TOMORROW
        self.place(1000, "1.000", symbol=ETF, side="sell")
        self.tick(ETF, last=1001, bids=[(1001, 1000)], asks=[(1002, 1000)])
        data = self.view()
        self.assertFalse(data["positions"])
        self.assertEqual(Decimal(account(data)["realized"]), -10)
        self.check_balance(data)

    def test_concurrent_requests_cannot_double_reserve_or_double_fill(self):
        body = self.request(6000, "10.00")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: store.handle(body, self.ts), range(6)))
            self.assertEqual(len({r["orders"][0]["id"] for r in results}), 1)
            self.ts += 1
            shared = book(self.ts, asks=[(10000, 100)])
            list(pool.map(lambda _: store.process(shared, self.ts), range(6)))
        data = self.view()
        self.assertEqual(len(data["orders"]), 1)
        self.assertEqual(data["orders"][0]["filled"], 100)
        self.check_balance(data)

    def test_two_affordable_orders_cannot_together_overdraw_available_cash(self):
        def submit(body):
            try:
                store.handle(body, self.ts)
            except ValueError:
                return False
            return True

        orders = [self.request(6000, "10.00", symbol=s) for s in (STOCK, OTHER)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(submit, orders)), 1)
        data = self.view()
        self.assertEqual(len(data["orders"]), 1)
        self.assertEqual(Decimal(account(data)["available"]), 39982)
        self.check_balance(data)
