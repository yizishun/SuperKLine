"""No network, real clock, real account or real model."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]
import test_paper_auto as fixture
from test_paper_auto import BUY, HOLD, CODE, stamp
import paper_auto
import paper_evidence as ev
import paper_performance as perf
import paper_store as paper
import research_store as store
import research_worker as worker
import research_recap as review


class Daily(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.AutomaticPaper()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.enable()
        f.set_cn(True)
        self.enterContext(
            patch.object(
                ev,
                "fetch",
                side_effect=lambda codes, ts: {
                    c: {
                        "2026-05-29": dict(close=10),
                        "2026-06-01": dict(close=10.4),
                        "2026-06-02": dict(close=10.6),
                    }
                    for c in codes
                },
            )
        )
        self.enterContext(patch.object(worker.research_brief, "context", return_value={}))
        self.complete = True

    def response(self, args, directory, env, prompt, stop, on_started):
        receipt = self.f.cli(args, directory, env, prompt, stop, on_started)
        path = directory / "report.json"
        data = json.loads(prompt.decode().split(worker.codex._DATA_MARKER)[-1])
        facts = data["dailyFacts"]
        output = json.loads(path.read_text()) if "schedule" in data else {}
        output["daily"] = dict(
            market="分化",
            skipped="观察",
            lesson="核实",
            next="看成交量",
            strategies=[dict(id=r["id"], text="确认") for r in facts["strategies"]],
            trades=[dict(id=r["id"], text="核实原假设") for r in facts["fills"]],
        )
        if not self.complete:
            output["daily"]["strategies"].pop()
        path.write_text(json.dumps(output))
        return receipt if "schedule" in data else b""

    def queue(self, day="2026-06-01"):
        with store.transaction(True) as db:
            return review.enqueue(db, dict(op="recap", day=day), self.f.ts)

    def test_backfill_isolated_counted_and_versioned(self):
        f = self.f
        f.study()
        f.tick()
        f.ts = stamp("16:00")
        with self.assertRaises(ValueError):
            self.queue("2026-06-02")
        first = self.queue()
        with self.assertRaises(ValueError):
            self.queue()
        f.run.side_effect = self.response
        with patch.object(paper_auto, "stage") as stage, patch.object(worker.watch, "apply") as apply:
            for _ in range(2):
                self.assertTrue(worker.dispatch(f.stop))
                if not _:
                    second = self.queue()
            self.assertFalse(stage.called or apply.called)
        with store.transaction() as db:
            self.assertEqual([second, first], [r["id"] for r in review.history(db)])
            item = review.detail(db, first)
            self.assertEqual(len(item["body"]["trades"]), 1)
            self.assertEqual(item["facts"]["fills"][0]["close"], 10.4)
            self.assertEqual(review.previous(db, "2026-06-02")["next"], "看成交量")
            self.assertIsNone(review.previous(db, "2026-06-03"))
            self.assertFalse(db.execute("SELECT * FROM paper_queue").fetchall())
        self.assertNotIn("daily", store.snapshot(f.ts, identity=first)["report"])
        self.assertNotIn('"paper":', f.prompt)
        self.assertEqual(f.run.call_count, 3)
        self.assertEqual(store.snapshot(f.ts)["stats"]["calls"], 3)

    def test_post_shared_call_and_incomplete_review_does_not_veto_orders(self):
        f = self.f
        f.run.side_effect = self.response
        for i in [1, 2]:
            self.complete = i == 1
            f.ts = stamp("15:32", day=f"2026-06-0{i}")
            self.assertTrue(worker.schedule.poll(f.ts))
            self.assertTrue(worker.dispatch(f.stop))
            self.assertTrue(paper_auto.drain(lambda: f.ts))
            self.assertIn('"dailyFacts"', f.prompt)
            with store.transaction() as db:
                row = review.history(db)[0]
                self.assertEqual(row["status"], "done")
                self.assertEqual(row["available"], self.complete)
                self.assertFalse(row["message"])
                self.assertIsNone(db.execute("SELECT * FROM paper_queue").fetchone())
        self.assertIn('"previousDaily"', f.prompt)
        self.assertEqual(f.run.call_count, 2)
        self.assertEqual(len(f.view()["orders"]), 2)

    def test_malformed_recap_fails_closed(self):
        f = self.f
        f.ts = stamp("15:32")
        self.complete = False
        f.run.side_effect = self.response
        job = self.queue()
        self.assertTrue(worker.dispatch(f.stop))
        self.assertEqual(store.snapshot(f.ts, identity=job)["item"]["status"], "failed")
        with store.transaction() as db:
            self.assertIsNone(review.detail(db, job))
            self.assertFalse(db.execute("SELECT * FROM dispatch_pauses").fetchall())
        self.assertFalse(paper_auto.drain(lambda: f.ts))

    def test_existing_jobs_recover_context_without_replay(self):
        f = self.f
        j = f.study(HOLD)
        with paper.transaction(f.ts) as db:
            db.execute("UPDATE study_cases SET context=?", (json.dumps(dict(legacy=True)),))
        self.assertFalse(ev.restore_context(f.ts))
        with paper.transaction(f.ts, read_only=True) as db:
            data = json.loads(db.execute("SELECT context FROM study_cases WHERE job=?", (j,)).fetchone()[0])
        self.assertTrue(data["legacy"])
        self.assertEqual(data["kind"], "manual")
        self.assertEqual(data["market"], "CN")
        self.assertEqual(f.run.call_count, 1)

    def test_capture_books_once_including_hold(self):
        f = self.f
        at = f.ts
        j = f.study(HOLD)
        for sec in (0, 5, 60, 336, 900):
            f.ts = at + sec
            ev.sample(f.ts, lambda: f.ts)
        with paper.transaction(f.ts) as db:
            rows = db.execute(
                """SELECT minutes,status,quote_stamp FROM study_books WHERE job=?
                 AND symbol=? ORDER BY minutes""",
                (j, CODE),
            ).fetchall()
        self.assertEqual(
            [tuple(r) for r in rows],
            [(0, "sample", at), (1, "sample", at + 60), (5, "missing", None), (15, "sample", at + 900)],
        )
        ev.collect_close(stamp("16:00"))
        with paper.transaction(f.ts) as db:
            self.assertEqual(
                db.execute("SELECT day FROM study_prices WHERE symbol=?", (CODE,)).fetchone()[0], "2026-06-01"
            )
            self.assertFalse(db.execute("SELECT 1 FROM marks").fetchone())

    def test_path_equity_fees_closed_roundtrip_missing_mark_and_manual(self):
        days = ["2026-05-29", "2026-06-01", "2026-06-02", "2026-06-03"]

        def fill(qty, px):
            return dict(symbol=CODE, side="buy" if qty > 0 else "sell", price=px, qty=abs(qty), fees=5000)

        fills = {days[1]: [fill(200, 10000)], days[2]: [fill(-100, 11000)], days[3]: [fill(-100, 12000)]}
        closes = {("free", days[1]): paper.INITIAL - 42}
        a = perf._account("free", days, fills, closes, {}, False)
        self.assertEqual(a["values"], [paper.INITIAL, paper.INITIAL - 42, None, paper.INITIAL + 285000])
        self.assertEqual(a["closed"], [dict(day=days[-1], days=2, pnl=285000)])
        b = perf._account("free", days[:2], fills, closes, {(CODE, days[1]): 10100}, True)
        self.assertEqual(b["values"][-1], paper.INITIAL + 15000)
        self.assertFalse(b["closed"])
        self.assertFalse(perf._account("free", days[:2], {}, closes, {}, True)["used"])
