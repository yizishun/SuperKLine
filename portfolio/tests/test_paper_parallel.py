"""Concurrent reports can share a starting ledger. Commit them one at a time."""

from pathlib import Path
import sys
import unittest

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]

import test_paper_auto as fixture
from test_paper_auto import BUY, CODE, PEER, SELL, stamp
import paper_auto
import paper_store


class ParallelReports(unittest.TestCase):
    def setUp(self):
        self.f = fixture.AutomaticPaper()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def commit(self):
        self.assertTrue(paper_auto.drain(lambda: self.f.ts))

    def queue_buys(self, **peer):
        # Both reports have completed before either has reserved any funds.
        self.f.study(BUY, drain=False)
        self.f.study(dict(BUY, symbol=PEER, **peer), symbol=PEER, drain=False)

    def test_partial_fill_and_other_open_orders_reduce_next_buy(self):
        f = self.f
        f.enable()
        paper_store.handle(
            dict(op="place", account="free", side="buy", symbol="600001.XSHG", price="10",
                 qty=8500, requestId="manual-reserve-01"), f.ts
        )
        self.queue_buys()
        self.commit()
        f.tick(qty=100)
        self.commit()
        data = f.view()
        orders = {o["symbol"]: o for o in data["orders"]}
        self.assertEqual(orders[CODE]["status"], "partial")
        self.assertEqual(orders[PEER]["qty"], 500)
        # Manual order, first fill, unfilled balance and both commissions count.
        self.assertEqual(data["accounts"][0]["available"], "950.50")
        self.assertFalse(paper_auto.drain(lambda: f.ts))

    def test_other_holding_reprices_before_next_commit(self):
        f = self.f
        f.enable()
        self.queue_buys(limit=9.99)
        self.commit()
        f.tick()
        f.tick(last=9000)
        self.commit()
        # The original 10% budget covered 1,000 shares. Cash still does,
        # but the second order must respect the reduced account equity.
        order = next(o for o in f.view()["orders"] if o["symbol"] == PEER)
        self.assertEqual(order["qty"], 900)

    def test_last_daily_buy_is_shared_between_symbols_but_not_accounts(self):
        f = self.f
        f.enable(dailyLimitEnabled=True, dailyBuys=1)
        f.study(BUY, drain=False)
        peer = dict(BUY, symbol=PEER)
        f.study(peer, dict(peer, account="trend"), symbol=PEER, drain=False)
        self.commit()
        self.commit()
        data = f.view()
        self.assertEqual([o["symbol"] for o in data["orders"]], [CODE])
        self.assertIn("买入笔数", data["decisions"][0]["note"])
        self.assertEqual([o["symbol"] for o in f.view("trend")["orders"]], [PEER])

    def test_new_sell_reservation_invalidates_previous_sell_report(self):
        f = self.f
        f.enable()
        f.study(BUY)
        f.tick()
        f.ts = stamp(day="2026-06-02")
        f.study(SELL, drain=False)
        paper_store.handle(
            dict(op="place", account="free", side="sell", symbol=CODE, price="10",
                 qty=100, requestId="manual-reserve-02"), f.ts
        )
        self.commit()
        data = f.view()
        self.assertEqual(data["positions"][0]["frozen"], 100)
        self.assertEqual(data["decisions"][0]["status"], "blocked")
        self.assertIn("已变化", data["decisions"][0]["note"])
