"""Synthetic calendars, isolated ledgers and fake model receipts for overdue checks."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]

import test_position_management as managed
import test_research_watch as observed
from test_paper_auto import CODE, stamp
import paper_plans
import paper_store
import research_conditions as rules
import research_positions as positions
import research_store as store
import research_watch as watch
import research_worker as worker


def recover(ts):
    with store.transaction(True) as db:
        store.recover(db, ts)


def pending():
    with store.transaction() as db:
        return [store.evidence(db, r[0]) for r in db.execute("SELECT id FROM jobs WHERE status='queued'")]


class HoldingAppointments(unittest.TestCase):
    def setUp(self):
        m = self.m = managed.PositionManagement()
        self.addCleanup(m.doCleanups)
        m.setUp()
        self.f = m.f
        self.f.ts = stamp("10:00", "2026-06-02")
        self.enterContext(patch.object(rules.time, "time", side_effect=lambda: self.f.ts))
        self.quotes = self.enterContext(patch.object(rules.scan_feeds, "quotes", return_value={}))
        self.poll()
        self.original = self.m.queued()[0]["id"]
        self.f.ts += 1801
        recover(self.f.ts)

    def poll(self):
        rules.poll(self.f.stop)

    def test_restarted_two_strategies_one_fresh_review_and_no_stale_quote(self):
        f = self.f
        self.poll()
        self.poll()
        (leads,) = pending()
        self.assertEqual(len(leads), 2)
        self.assertEqual({x["retryOf"] for x in leads}, {self.original})
        self.assertEqual({x["stamp"] for x in leads}, {f.ts})
        self.assertTrue(all(x["trigger"] == "time" and "price" not in x for x in leads))
        self.assertTrue(all("补查" in x["title"] for x in leads))
        f.ts += 20
        self.quotes.return_value = {CODE: dict(symbol=CODE, stamp=f.ts - 190, price=10)}
        self.assertFalse(worker.dispatch(f.stop))
        self.assertEqual(f.run.call_count, 1)
        self.assertEqual(len(pending()), 1)
        f.ts += 61
        self.quotes.reset_mock()
        self.quotes.return_value = {CODE: dict(symbol=CODE, stamp=f.ts, price=10)}
        self.m.run_job()
        self.quotes.assert_called_once_with("CN", [CODE])
        self.assertEqual(f.run.call_count, 2)
        self.poll()
        self.assertFalse(pending())
        self.assertEqual(len(f.view()["orders"]), 1)
        with store.transaction() as db:
            row = db.execute("SELECT message,started FROM jobs WHERE id=?", (self.original,)).fetchone()
            self.assertEqual(tuple(row), (store.EXPIRED, 0))

    def test_expired_replacement_does_not_repeat_after_another_restart(self):
        self.poll()
        self.assertEqual(len(pending()), 1)
        self.f.ts += 1801
        recover(self.f.ts)
        self.poll()
        self.assertFalse(pending())

    def test_valid_independent_request_still_runs_if_catch_up_quote_missing(self):
        self.poll()
        with store.transaction(True) as db:
            store.change(db, dict(op="run", symbol=CODE), self.f.ts)
        self.assertEqual(len(pending()), 1)
        self.quotes.reset_mock()
        self.m.run_job()
        self.assertEqual(self.f.run.call_count, 2)
        self.quotes.assert_not_called()

    def test_dispatch_pause_preserves_one_retry(self):
        with store.transaction(True) as db:
            db.execute("INSERT INTO dispatch_pauses VALUES('normal',?,'测试')", (self.f.ts + 90,))
        self.poll()
        self.assertFalse(pending())
        self.f.ts += 91
        self.poll()
        self.assertEqual(len(pending()), 1)

    def test_invalidated_plan_before_dispatch_no_call(self):
        self.poll()
        with paper_store.transaction(self.f.ts) as db:
            for item in paper_plans.positions(db):
                paper_plans.save(db, json.loads(item["body"]), 105, self.f.ts, "复核")
        self.f.ts += 20
        self.quotes.reset_mock()
        self.assertTrue(worker.dispatch(self.f.stop))
        self.quotes.assert_not_called()
        self.assertFalse(pending())
        self.assertEqual(self.f.run.call_count, 1)

    def test_billed_or_unrelated_expired_job_not_replayed(self):
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET started=created+30 WHERE id=?", (self.original,))
        self.poll()
        self.assertFalse(pending())
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET started=0, message='已停用' WHERE id=?", (self.original,))
        self.poll()
        self.assertFalse(pending())

    def test_account_pause_and_reenable_does_not_backfill(self):
        self.f.enable(enabled=False)
        self.f.ts += 30
        self.f.enable()
        self.poll()
        self.assertFalse(pending())

    def test_no_retries_after_close_or_on_later_days(self):
        for clock, day in [("15:05", "2026-06-02"), ("10:30", "2026-06-03")]:
            self.f.ts = stamp(clock, day)
            self.poll()
            self.assertFalse(pending())


class ObservationAppointments(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Unexpected network")))
        w = self.w = observed.WatchLoop()
        self.addCleanup(w.doCleanups)
        w.setUp()
        w.submit(observed.plan())
        w.tick(advance=86400)
        self.original = watch.snapshot()["items"][0]["lastJob"]
        w.ts += 1801
        recover(w.ts)

    def test_lunch_deferred_until_reopen_and_exactly_one_retry(self):
        w = self.w
        w.ts = stamp("11:36", "2026-06-02")
        w.tick(advance=0)
        self.assertFalse(pending())
        w.ts = stamp("13:00", "2026-06-02")
        w.tick(advance=0)
        w.tick()
        ((lead,),) = pending()
        self.assertEqual(lead["retryOf"], self.original)
        self.assertEqual(lead["stamp"], stamp("13:00", "2026-06-02"))
        w.output = []
        w.quotes.return_value = {CODE: dict(symbol=CODE, stamp=w.ts, price=10)}
        self.assertTrue(worker.dispatch(w.stop))
        w.tick(advance=1801)
        self.assertFalse(pending())
        self.assertEqual(w.model.call_count, 2)

    def test_no_replay_on_pause_or_replacement(self):
        self.w.action("pause")
        self.w.tick()
        self.w.action("resume")
        self.w.tick()
        self.assertFalse(pending())

    def test_early_recovery_bypasses_only_its_own_cooldown(self):
        w = self.w
        w.tick()
        ((lead,),) = pending()
        self.assertEqual(lead["retryOf"], self.original)
        with store.transaction(True) as db:
            row, = watch.active(db, w.ts)
            self.assertFalse(watch.queue(db, row, w.ts, "news", "other", "独立新闻", stamp=w.ts))
        w.tick(advance=1801)
        recover(w.ts)
        w.tick()
        self.assertFalse(pending())

    def test_quota_blocks_retry_without_consuming_the_appointment(self):
        w = self.w
        for limit in (0, 5):
            with store.transaction(True) as db:
                cfg = store.config(db)
                store.change(db, dict(op="settings", revision=cfg["revision"],
                                      settings=dict(cfg["settings"], focusLimit=limit)), w.ts)
            w.tick()
            self.assertEqual(len(pending()), int(bool(limit)))
        self.assertEqual(w.model.call_count, 1)

    def test_later_successful_study_already_covers_the_appointment(self):
        w = self.w
        w.submit()
        w.tick()
        self.assertFalse(pending())
