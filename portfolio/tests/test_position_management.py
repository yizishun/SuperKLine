"""Local synthetic quotes and CLI receipts. Never connect to a real account."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]
import test_paper_auto as fixture
from test_paper_auto import BUY, HOLD, CODE, PEER, stamp
import paper_auto
import paper_plans as plans
import paper_planning
import paper_store as paper
import research_conditions
import research_hub as hub
import research_positions as reviews
import research_store as store
import research_watch as watch
import research_worker as worker
import scan_store


class PositionManagement(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.AutomaticPaper()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.enable()
        with scan_store.transaction() as db:
            rev, s, *_ = scan_store.config(db)
        scan_store.update(dict(op="settings", revision=rev, settings=dict(s, enabled=True)), f.ts)
        f.study(BUY, dict(BUY, account="trend"))
        self.assertEqual(hub.snapshot(f.ts)["positions"], [])
        f.tick()
        with store.transaction(True) as db:
            watch.sync_paper(db, f.ts)
            self.assertEqual(len(watch.active(db, f.ts)), 1)
        f.proposals = [HOLD, dict(HOLD, account="trend")]

    def queued(self):
        with store.transaction() as db:
            return [dict(j) for j in db.execute("SELECT * FROM jobs WHERE status='queued'")]

    def run_job(self):
        f = self.f
        self.assertTrue(worker.dispatch(f.stop))
        self.assertTrue(paper_auto.drain(lambda: f.ts), store.snapshot(f.ts)["items"][0])

    def test_fills_and_dated_scope(self):
        f = self.f
        data = hub.snapshot(f.ts)
        self.assertEqual(len(data["positions"]), 2)
        self.assertEqual(len(data["fills"]), 2)
        self.assertEqual(len(data["conditions"]), 2)
        self.assertEqual(len(reviews.group(f.ts)[CODE]), 2)
        self.assertEqual(watch.snapshot(f.ts)["managed"], [CODE])
        self.assertEqual(paper_planning.run(), 0)
        self.assertEqual(
            plans.next_time(stamp("15:31", "2026-12-31"), 1, "10:00"), stamp("10:00", "2027-01-04")
        )
        self.assertEqual(
            watch.deadline("CN", stamp("15:31", "2026-12-31"), 1, morning=True), stamp("10:00", "2027-01-04")
        )
        self.assertEqual({p["due"] for p in data["positions"]}, {stamp("10:00", "2026-06-02")})

    def test_time_and_price_coalesce_one_call_no_automatic_sale(self):
        f = self.f
        f.ts = stamp("10:00", "2026-06-02")
        with store.transaction(True) as db:
            w = watch.active(db, f.ts)[0]
            for i in range(2):
                reviews.timers(db, w, f.ts + i, [])
                reviews.prices(db, w, f.ts + i, 9.3, f.ts + i)
            leads = db.execute("SELECT count(*) FROM evidence WHERE kind='position'").fetchone()[0]
            self.assertEqual(leads, 4)
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(len(f.view()["orders"]), 1)
        f.ts += 20
        self.run_job()
        self.assertEqual(f.run.call_count, 2)
        self.assertIn('"overview"', f.prompt)
        self.assertIn('"currentPlans"', f.prompt)
        self.assertEqual(len(f.view()["orders"]), 1)
        data = hub.snapshot(f.ts)
        self.assertEqual([len(r["versions"]) for r in data["positions"]], [2, 2])
        self.assertEqual({p["due"] for p in data["positions"]}, {stamp("10:00", "2026-06-03")})
        with store.transaction(True) as db:
            w = watch.active(db, f.ts)[0]
            reviews.prices(db, w, f.ts, 9.2, f.ts)
        self.assertFalse(self.queued())

    def test_early_trigger_does_not_defer_ten_oclock(self):
        f = self.f
        f.ts = stamp("09:48", "2026-06-02")
        with patch.object(research_conditions.time, "time", return_value=f.ts), patch.object(
            research_conditions.scan_feeds,
            "quotes",
            return_value={CODE: dict(symbol=CODE, price=9.5, stamp=f.ts)},
        ):
            research_conditions.poll(f.stop)
        f.ts += 20
        self.run_job()
        f.ts = stamp("10:00", "2026-06-02")
        with store.transaction(True) as db:
            w = watch.active(db, f.ts)[0]
            reviews.timers(db, w, f.ts, [])
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(self.queued()[0]["kind"], "position")
        f.enable(enabled=False)
        with store.transaction(True) as db:
            self.assertFalse(watch.active(db, f.ts))
        f.ts += 20
        self.assertTrue(worker.dispatch(f.stop))
        self.assertEqual(f.run.call_count, 2)

    def test_close_threshold_needs_an_actual_close(self):
        f = self.f
        with paper.transaction(f.ts) as db:
            row = plans.positions(db)[0]
            plan = json.loads(row["body"])
            plan["conditions"][0]["kind"] = "close_below"
            plans.save(db, plan, 123, f.ts, "复核")
        with store.transaction(True) as db:
            w = watch.active(db, f.ts)[0]
            reviews.prices(db, w, stamp("15:01"), 9.2, stamp("14:59"), closing=True)
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE status='queued'").fetchone())
            reviews.prices(db, w, stamp("15:01"), 9.2, stamp("15:00"), closing=True)
        self.assertEqual(len(self.queued()), 1)

    def test_batch_only_existing_pairs_and_no_repeat(self):
        f = self.f
        f.ts = stamp("14:30")
        self.assertTrue(reviews.coverage(f.ts))
        self.assertFalse(reviews.coverage(f.ts))
        self.assertEqual([r["kind"] for r in self.queued()], ["portfolio"])
        f.proposals.append(dict(BUY, symbol=PEER))
        self.run_job()
        self.assertIn('"review"', f.prompt)
        self.assertEqual(len(f.view()["orders"]), 1)
        self.assertFalse(reviews.coverage(f.ts + 10))
        self.assertEqual(hub.snapshot(f.ts)["checks"][0]["n"], 2)
        self.assertEqual(hub.snapshot(f.ts)["checks"][0]["status"], "完成")

    def test_scheduled_study_covers_one_and_only_missed_pair_retried(self):
        f = self.f
        f.ts = stamp("12:01")
        self.assertTrue(worker.schedule.poll(f.ts))
        self.assertFalse(reviews.coverage(f.ts))
        f.proposals = [HOLD]
        with patch.object(worker.research_brief, "context", return_value={}):
            self.run_job()
        f.ts += 1
        self.assertTrue(reviews.coverage(f.ts))
        with store.transaction() as db:
            lead = store.evidence(db, self.queued()[0]["id"])[0]
            self.assertEqual(reviews.batch(db, lead, f.ts), [["trend", CODE]])
        f.proposals = [dict(HOLD, account="trend")]
        self.run_job()
        self.assertFalse(reviews.coverage(f.ts + 1))
        self.assertTrue(all(r["status"] == "完成" for r in hub.snapshot(f.ts)["checks"]))

    def test_skipped_quota_is_visible_and_no_retroactive_batch(self):
        f = self.f
        with store.transaction(True) as db:
            cfg = store.config(db)
            store.change(
                db,
                dict(op="settings", revision=cfg["revision"], settings=dict(cfg["settings"], focusLimit=0)),
                f.ts,
            )
        f.ts = stamp("14:31")
        self.assertFalse(reviews.coverage(f.ts))
        self.assertFalse(self.queued())
        f.ts = stamp("15:02")
        self.assertFalse(reviews.coverage(f.ts))
        self.assertEqual(hub.snapshot(f.ts)["checks"][0]["status"], "漏检")
        self.assertTrue(hub.snapshot(f.ts)["alerts"])

    def test_simple_daily_base_uses_close_and_does_not_require_real_portfolio(self):
        f = self.f
        f.ts = stamp("15:00")
        # Closing prices are valuation-only, never executable depth.
        with paper.transaction(f.ts + 65) as db:
            paper.mark(db, f.book(CODE, last=9900), f.ts + 65)
        hub.save_close(f.ts + 65)
        self.assertEqual(hub.snapshot(stamp("09:30", "2026-06-02"))["dayPnl"], "0.00")

    def test_pause_during_research_blocks_follow_up_and_restores_no_stale_job(self):
        f = self.f

        def pause():
            with store.transaction(True) as db:
                w = watch.active(db, f.ts)[0]
                watch.change(
                    db, dict(op="watchAction", id=w["id"], version=w["version"], action="pause"), f.ts
                )

        f.during = pause
        f.ts = stamp("10:01", "2026-06-02")
        f.study(fixture.SELL)
        self.assertEqual(len(f.view()["orders"]), 1)
        self.assertIn("暂停", f.view()["decisions"][0]["note"])
        self.assertTrue(all(p["state"] == "暂停中" for p in hub.snapshot(f.ts)["positions"]))
        self.assertFalse(reviews.coverage(stamp("14:31", "2026-06-02")))

    def test_exit_retires_plan_only_for_that_account(self):
        f = self.f
        f.ts = stamp("10:01", "2026-06-02")
        f.study(fixture.SELL, dict(HOLD, account="trend"))
        f.tick()
        self.assertEqual([r["account"] for r in hub.snapshot(f.ts)["positions"]], ["trend"])
        with paper.transaction(f.ts) as db:
            self.assertIsNone(plans.current(db, "free", CODE))
            self.assertGreater(
                db.execute("SELECT count(*) FROM plan_history WHERE account='free'").fetchone()[0], 0
            )

    def test_peer_cannot_trade_or_revise_another_stock(self):
        f = self.f
        f.ts = stamp("10:01", "2026-06-02")
        f.study(fixture.SELL, dict(HOLD, symbol=PEER), symbol=PEER)
        self.assertEqual(len(f.view()["orders"]), 1)
        self.assertEqual([len(r["versions"]) for r in hub.snapshot(f.ts)["positions"]], [1, 1])

    def test_old_plan_no_longer_authorizes_queued_condition(self):
        f = self.f
        with store.transaction(True) as db:
            w = watch.active(db, f.ts)[0]
            reviews.prices(db, w, f.ts, 9, f.ts)
        with paper.transaction(f.ts) as db:
            for r in plans.positions(db):
                plans.save(db, json.loads(r["body"]), 100, f.ts + 10, "复核")
        f.ts += 20
        self.assertTrue(worker.dispatch(f.stop))
        self.assertEqual(f.run.call_count, 1)
        self.assertFalse(self.queued())

    def test_appointment_at_portfolio_time_shares_one_check(self):
        f = self.f
        with paper.transaction(f.ts) as db:
            for r in plans.positions(db):
                data = dict(json.loads(r["body"]), nextDays=0, nextTime="14:30")
                plans.save(db, data, 211, f.ts, "复核")
        f.ts = stamp("14:30")
        with store.transaction(True) as db:
            reviews.timers(db, watch.active(db, f.ts)[0], f.ts, [])
        self.assertTrue(reviews.coverage(f.ts))
        with store.transaction(True) as db:
            reviews.timers(db, watch.active(db, f.ts)[0], f.ts, [])
        self.assertEqual([r["kind"] for r in self.queued()], ["portfolio"])
        self.run_job()
        self.assertFalse(reviews.coverage(f.ts + 30))
        self.assertEqual(f.run.call_count, 2)

    def test_batch_boundaries_keep_all_strategies_of_one_stock_together(self):
        rows = [dict(symbol=s) for s in ("A", "A", "B", "B", "B", "C", "C", "D", "D", "D", "E")]
        groups = list(reviews._chunks(rows))
        self.assertEqual(list(map(len, groups)), [7, 4])
        self.assertEqual({r["symbol"] for r in groups[1]}, {"D", "E"})

    def test_clock_not_cancelled_by_a_study_finishing_after_the_deadline(self):
        f = self.f
        appointment = stamp("10:00", "2026-06-02")
        with paper.transaction(f.ts) as db:
            r = plans.positions(db)[0]
            plans.save(db, json.loads(r["body"]), 200, appointment + 50, "持仓复核", started=appointment - 10)
            self.assertEqual(plans.current(db, r["account"], CODE)["next_at"], appointment)
