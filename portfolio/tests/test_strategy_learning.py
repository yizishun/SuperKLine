"""Offline acceptance of private memory, paper outcomes and immutable forecasts."""

from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]
import test_daily_recap as source
import test_paper_auto as fixture
from test_paper_auto import BUY, HOLD, CODE, stamp
import paper_auto
import paper_evidence
import paper_messages
import paper_outcomes as out
import paper_store as paper
import paper_validation as check
import research_memory as mem
import research_store as store
import research_worker as worker


class Simulation(unittest.TestCase):
    def setUp(self):
        self.daily = source.Daily()
        self.addCleanup(self.daily.doCleanups)
        self.daily.setUp()
        self.f = self.daily.f

    def change(self, action, identity=0, text="", key="free", rev=None):
        with store.transaction(True) as db:
            if rev is None:
                rev = mem.view(db, self.f.ts)["revision"]
            mem.change(
                db,
                dict(op="memory", action=action, revision=rev, account=key, id=identity, text=text),
                self.f.ts,
            )
            return mem.view(db, self.f.ts)

    def test_user_feedback_is_private_scoped_and_can_be_disabled(self):
        f = self.f
        self.change("add", text="检查是否已充分换手")
        with self.assertRaises(store.Conflict):
            self.change("disable", rev=0)
        self.change("add", text="其他策略提示", key="probe")
        identity = f.study(HOLD)
        self.assertIn("检查是否已充分换手", f.prompt)
        self.assertNotIn("其他策略提示", f.prompt)
        with store.transaction() as db:
            self.assertEqual(len(mem.usage(db, identity)), 1)
        self.assertNotIn("换手", json.dumps(store.snapshot(f.ts, identity=identity), ensure_ascii=False))
        self.change("disable")
        f.study(HOLD)
        self.assertNotIn("检查是否已充分换手", f.prompt)
        self.assertFalse(f.view()["orders"])

    def test_post_learns_in_one_call_without_modifying_policy(self):
        f = self.f

        def learn(*args):
            log = self.daily.response(*args)
            path = args[1] / "report.json"
            obj = json.loads(path.read_text())
            obj["learning"] = [
                dict(account="free", action="add", target=0, idea="先核实突破前成交", test="反证是突然缩量")
            ]
            path.write_text(json.dumps(obj))
            return log

        f.run.side_effect = learn
        f.ts = stamp("15:32")
        self.assertTrue(worker.schedule.poll(f.ts))
        self.assertTrue(worker.dispatch(f.stop))
        self.assertEqual(f.run.call_count, 1)
        with store.transaction() as db:
            (item,) = mem.view(db, f.ts)["items"]
            self.assertEqual(item["state"], "trial")
            self.assertEqual(mem.view(db, item["until_ts"])["items"][0]["state"], "expired")
            self.assertNotIn("先核实突破前成交", db.execute("select report from jobs").fetchone()[0])
        self.assertTrue(paper_auto.drain(lambda: f.ts))
        self.assertEqual(len(f.view()["orders"]), 1)
        self.assertEqual(self.change("pin", item["id"])["items"][0]["state"], "pinned")
        self.assertEqual(self.change("archive", item["id"])["items"][0]["state"], "archived")

    def test_guarded_learning_and_expiry(self):
        f = self.f
        pinned = self.change("add", text="保留这一条")["items"][0]["id"]

        def task(db):
            data = dict(paper=dict(accounts=[dict(id="free")]), dailyFacts=dict(day="2026-06-01"))
            mem.context(db, data, f.ts)
            return data

        with store.transaction(True) as db:
            row = dict(account="free", action="retire", target=pinned, idea="不可删除", test="未证实")
            mem.save(db, 40, task(db), [row], f.ts, True)
            for i in range(4):
                mem.save(
                    db,
                    41 + i,
                    task(db),
                    [dict(row, action="add", target=0, idea="提醒" + str(i))],
                    f.ts,
                    True,
                )
            before = task(db)
            self.assertEqual(len(before["memory"]["free"]), 3)
            self.assertTrue(before["memory"]["free"][0]["fixed"])
            self.assertNotIn("提醒0", str(before))
            self.assertEqual(len(mem.view(db, f.ts)["items"]), 5)
        self.change("disable")
        with store.transaction(True) as db:
            mem.save(db, 47, before, [dict(row, action="add", target=0, idea="迟到的结果")], f.ts, True)
            self.assertEqual(len(mem.view(db, f.ts)["items"]), 5)

    def test_reply_dedup_and_lag_pairs_without_orders(self):
        f = self.f
        f.study(BUY, dict(BUY, account="event"))
        f.tick(qty=100)
        f.ts += 59
        paper_evidence.sample(f.ts, lambda: f.ts)
        msg = paper_messages.handle(ts=f.ts)["items"][0]
        for rev, choice in enumerate(("yes", "no")):
            paper_messages.handle(dict(op="reply", id=msg["id"], revision=rev, choice=choice), f.ts + rev)
        data = check.snapshot(f.ts + 2)
        self.assertEqual(data["totals"]["filled"], 2)
        self.assertEqual(data["totals"]["done"], 0)
        self.assertIsNone(data["totals"]["win"])
        self.assertEqual(data["intentions"]["n"], 1)
        item = data["intentions"]["items"][0]
        self.assertEqual((item["first"], item["group"], item["seconds"], item["last"]), ("yes", "no", 60, 61))
        self.assertEqual(data["delays"][1]["pairs"], 2)
        self.assertEqual(data["delays"][1]["slip"], 0)
        self.assertEqual(data["delays"][2]["counts"], dict(pending=2))
        with paper.transaction(f.ts, read_only=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM orders").fetchone()[0], 2)

    def test_forward_close_missing_partial_and_frozen_forecast(self):
        f = self.f
        f.study()
        f.tick(qty=100)
        ts = stamp("16:00", day="2026-06-02")
        self.assertEqual(check.snapshot(ts, horizon="1")["totals"]["missing"], 1)
        with paper.transaction(ts) as db:
            db.executemany(
                "INSERT INTO study_prices VALUES(?,?,?,?,?)",
                [
                    (sym, "2026-06-0" + str(day), "fixture", ts, json.dumps({"close": price}))
                    for sym, day, price in [
                        (CODE, 1, 10),
                        (CODE, 2, 11),
                        (check.BASE, 1, 100),
                        (check.BASE, 2, 102),
                    ]
                ],
            )
        data = check.snapshot(ts, horizon="1")
        self.assertEqual(data["totals"]["win"], 100)
        self.assertEqual(data["totals"]["relative"], 8)
        self.assertAlmostEqual(data["totals"]["avg"], (1100000 / 1006000 - 1) * 100, 5)
        self.assertEqual(check.snapshot(ts, horizon="5")["totals"]["pending"], 1)
        check.refresh(ts)
        with paper.transaction(ts) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM study_forecasts").fetchone()[0], 0)
            self.assertEqual(check.feedback(db, ts)["free"]["done"], 0)
        f.ts = stamp("10:00", day="2026-06-03")
        f.study()
        with paper.transaction(f.ts, read_only=True) as db:
            rows = list(db.execute("SELECT * FROM study_forecasts ORDER BY horizon"))
            self.assertEqual(len(rows), 3)
            self.assertEqual(json.loads(rows[0]["data"])["n"], 1)
            self.assertIsNone(json.loads(rows[0]["data"])["estimate"])
            self.assertEqual(rows[0]["stamp"], ts)

    def test_memory_outcomes_only_follow_exposed_strategy(self):
        item = self.change("add", text="核对同行强度")["items"][0]
        f = self.f
        job = f.study(BUY, dict(BUY, account="event"))
        f.tick()
        with store.transaction() as db:
            links = mem.links(db, [item["id"]])
        self.assertEqual(links, [(item["id"], "free", job)])
        check.associate(links, [item], f.ts)
        self.assertEqual(item["outcomes"]["filled"], 1)
        self.assertEqual(item["outcomes"]["pending"], 1)
        self.assertIsNone(item["outcomes"]["avg"])

    def test_delay_reasons(self):
        f = self.f
        f.study()
        ledger = out.read(f.ts, full=True)
        r = next(r for r in ledger.orders if r["action"] == "buy")
        b = ledger.books[r["job"], CODE, 0]
        item = json.loads(b["book"])
        for price, qty, status in [
            (10010, 1, "partial"),
            (10020, 10000, "missed"),
            (10010, 5000, "available"),
        ]:
            item["asks"] = [dict(price=price, qty=qty)]
            b["book"] = json.dumps(item)
            self.assertEqual(ledger.delayed(r, 0, "")[0], status)
        r["invalidated"] = f.ts
        self.assertEqual(ledger.delayed(r, 0, "")[0], "invalid")
        b["status"] = "closed"
        self.assertEqual(ledger.delayed(r, 0, "")[0], "closed")
        b["status"] = "pending"
        ledger.now = b["due"] + 30
        self.assertEqual(ledger.delayed(r, 0, "")[0], "pending")
        ledger.now += 1
        self.assertEqual(ledger.delayed(r, 0, "")[0], "missing")

    def test_fifo_exit_fees_and_manual_cutoff(self):
        def fill(identity, day, qty, price, side="buy", automated=1):
            return dict(
                account="free",
                symbol=CODE,
                order_id=identity,
                day=day,
                qty=qty,
                side=side,
                price=price,
                fees=5,
                automated=automated,
            )

        fills = out._fills(
            [
                fill(1, "d1", 100, 10),
                fill(2, "d1", 100, 20),
                fill(3, "d2", 150, 30, "sell"),
                fill(4, "d3", 50, 10, "sell", None),
            ]
        )
        prices = {(CODE, "d1"): 15, (CODE, "d2"): 20}
        self.assertEqual(out._returns(fills[1], ["d2", "d3"], prices, CODE)[0], out.pct(2997, 1005))
        self.assertEqual(out._returns(fills[2], ["d2"], prices, CODE)[0], out.pct(1498 + 1000, 2005))
        self.assertEqual(out._returns(fills[2], ["d2", "d3"], prices, CODE)[2], "manual")

    def test_no_retroactive_estimates_or_duplicate_symbols(self):
        rows = [
            dict(
                id=i,
                stamp=i,
                symbol=CODE,
                start=str(i),
                kind="buy",
                net=1 if i % 2 else -1,
                end=str(i),
                forecast=None if i < 30 else {"estimate": 50},
            )
            for i in range(60)
        ]
        self.assertIsNone(check.calibration(rows[:29])["estimate"])
        self.assertTrue(check.calibration(rows[:59])["reason"])
        result = check.calibration(rows + rows)
        self.assertEqual(
            (result["n"], result["check"]["n"], result["estimate"], result["reason"]), (60, 30, 50, "")
        )
        self.assertTrue(check.calibration([dict(r, net=1) for r in rows])["reason"])
        self.assertIsNone(check.calibration([dict(r, start="same") for r in rows])["estimate"])
        self.assertEqual(out.period("2026-12-31", 1)[0][0], "2027-01-04")
