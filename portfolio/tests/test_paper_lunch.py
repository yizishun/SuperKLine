"""Delayed market reports with isolated ledgers, synthetic quotes and no network."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]
import test_paper_auto as fixture
from test_paper_auto import BUY, CODE, PEER, SELL, stamp
import paper_auto as auto
import paper_market
import paper_store as paper
import research_conditions as rules
import research_store as research
import research_worker as worker
import scan_store


class LunchOrders(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.AutomaticPaper()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.enable()
        with scan_store.transaction() as db:
            rev, settings, *_ = scan_store.config(db)
        scan_store.update(dict(op="settings", revision=rev, settings=dict(settings, enabled=True)), f.ts)
        self.day = "2026-06-01"
        self.resume = stamp("13:00")
        self.quotes = self.enterContext(patch.object(worker.scan_feeds, "quotes", side_effect=self.quote))
        self.price = 10

    def quote(self, market, codes):
        return {CODE: dict(symbol=CODE, stamp=self.f.ts, previous=9.5, price=self.price)}

    def enqueue(self):
        at = stamp("11:26", self.day)
        lead = dict(key="morning", kind="market", market="CN", name="样例", symbol=CODE, stamp=at,
                    detected=at, title="测试", base=9.5, change=5.26, threshold=5, rule="rise",
                    price=10, expires=scan_store.market_expiry("CN", at))
        with research.transaction(True) as db:
            return research.enqueue(db, lead, "P1", at)

    def stage(self, decision=BUY, duration=120):
        f = self.f
        f.ts = stamp("11:31", self.day)
        self.resume = stamp("13:00", self.day)
        at = stamp("11:26", self.day)
        job = self.enqueue()
        with research.transaction(True) as db:
            db.execute("""UPDATE jobs SET status='done',started=?,finished=?,report=? WHERE id=?""",
                       (f.ts-duration, f.ts, json.dumps(dict(summary="复核", risks="测试", webSearches=1,
                           sources=[dict(url="https://example.org/filing")])), job))
            revision = research.config(db)["policyRevision"]
        task = dict(market="CN", symbol=CODE)
        guard = auto.prepare(task, dict(created=at), f.ts-duration, revision, scan_store.market_scope())
        guard.update(resumeAt=self.resume, signalKeys=["morning"])
        with research.transaction(True) as db:
            auto.stage(db, job, guard, dict(decisions=[decision]), False)
        return job

    def drain(self):
        return auto.drain(lambda: self.f.ts)

    def inbox(self):
        with paper.transaction(self.f.ts, read_only=True) as db:
            return [tuple(r) for r in db.execute("SELECT job,stamp,quote_stamp FROM message_inbox")]

    def test_morning_dispatch_finishes_at_lunch_and_reopens_once_without_another_model_call(self):
        f = self.f
        job = self.enqueue()
        f.ts = stamp("11:28")
        f.during = lambda: setattr(f, "ts", stamp("11:31"))
        close = dict(symbol=CODE, stamp=stamp("11:30"), price=10000)
        with patch.object(paper_market, "fetch_morning_close", return_value=close):
            self.assertTrue(worker.dispatch(f.stop))
        self.assertFalse(self.drain())
        self.assertFalse(f.view()["orders"] or self.inbox())
        f.ts = self.resume
        self.quotes.side_effect = None
        self.quotes.return_value = {CODE: dict(symbol=CODE, stamp=stamp("11:30"), price=10)}
        self.assertTrue(self.drain())
        self.assertFalse(self.inbox())
        f.ts += 6
        self.quotes.side_effect = self.quote
        self.assertTrue(self.drain())
        f.run.assert_called_once()
        self.assertEqual(self.inbox(), [(job, f.ts, f.ts)])
        self.assertEqual(len(f.view()["orders"]), 1)

    def test_lunch_study_uses_verified_close_and_outage_at_completion_only_allows_pending_review(self):
        f = self.f
        job = self.enqueue()
        f.ts = stamp("11:45")
        f.during = lambda: setattr(f, "ts", stamp("11:47"))
        close = dict(symbol=CODE, stamp=stamp("11:30"), price=10000)
        with patch.object(paper_market, "fetch_morning_close", side_effect=[close, None]):
            self.assertTrue(worker.dispatch(f.stop))
        self.assertEqual(research.snapshot(f.ts)["stats"]["awaitingReopen"], 1)
        self.assertFalse(self.drain())
        self.assertFalse(f.view()["orders"] or self.inbox())
        f.ts = self.resume
        self.price = 9.51
        self.assertTrue(self.drain())
        self.assertFalse(f.view()["orders"] or self.inbox())
        self.assertEqual(research.snapshot(f.ts,identity=job)["item"]["status"], "done")
        f.run.assert_called_once()

    def test_restart_skips_sleeping_report_and_allows_manual_lunch_order(self):
        f = self.f
        job = self.stage()
        self.assertFalse(self.drain())
        self.quotes.assert_not_called()
        f.fetch.assert_not_called()
        self.assertFalse(f.view()["orders"] or self.inbox())
        detail = {}
        auto.annotate(detail, job)
        self.assertTrue(detail["paperPending"])
        self.assertEqual(detail["resumeAt"], self.resume)
        with research.transaction(True) as db:
            research.recover(db, f.ts)
            self.assertNotIn(CODE, auto.pending_symbols(db, f.ts))
            self.assertIn(CODE, auto.pending_symbols(db, self.resume))
        f.fetch.side_effect = lambda code: dict(f.book(code), stamp=stamp("11:30"))
        f.study(dict(BUY, symbol=PEER), symbol=PEER)
        self.assertEqual([o["symbol"] for o in f.view()["orders"]], [PEER])
        f.ts = self.resume
        self.assertTrue(self.drain())  # Only the morning book is available.
        self.assertFalse(self.drain())
        self.assertEqual(len(self.inbox()), 1)
        f.ts += 6
        f.fetch.side_effect = f.book
        self.assertTrue(self.drain())
        self.assertFalse(self.drain())
        self.assertIn((job, f.ts, f.ts), self.inbox())
        self.assertEqual(len(f.view()["orders"]), 2)
        f.tick()
        f.study(BUY)
        self.assertIn("30 分钟", f.view()["decisions"][0]["note"])

    def test_midday_monitor_restart_does_not_reactivate_an_old_price_decision(self):
        self.stage()
        scope = scan_store.market_scope()
        for enabled in (False, True):
            with scan_store.transaction() as db:
                rev, settings, *_ = scan_store.config(db)
            scan_store.update(dict(op="settings", revision=rev, settings=dict(settings, enabled=enabled)),
                              self.f.ts+60)
        self.assertEqual(scan_store.market_scope(), scope)
        self.f.ts = self.resume
        self.assertTrue(self.drain())
        self.assertIn("重新开启", self.f.view()["decisions"][0]["note"])
        self.assertFalse(self.f.view()["orders"] or self.inbox())
        self.f.fetch.assert_not_called()

    def test_missing_quotes_retry_then_ignore_unrelated_evidence(self):
        f = self.f
        job = self.stage()
        with research.transaction(True) as db:
            db.execute("INSERT INTO evidence VALUES(?,?,'manual',?,1,?)", ("extra", job, f.ts,
                       json.dumps(dict(key="extra", kind="manual", expires=self.resume+600))))
        f.ts = self.resume
        self.quotes.side_effect = OSError("暂不可用")
        self.assertTrue(self.drain())
        self.assertFalse(self.drain())
        self.assertFalse(f.view()["decisions"])
        f.ts += 6
        self.quotes.side_effect = self.quote
        self.price = 9.7
        self.assertTrue(self.drain())
        self.assertIn("失效", f.view()["decisions"][0]["note"])
        self.assertFalse(self.inbox())
        f.fetch.assert_not_called()

    def test_sell_waits_for_fresh_book_and_rechecks_price_risk(self):
        f = self.f
        f.study(BUY)
        f.tick()
        self.day = "2026-06-02"
        self.stage(SELL)
        self.assertFalse(self.drain())
        f.ts = self.resume
        self.price = 10.5
        f.fetch.side_effect = lambda code: f.book(code, last=10500)
        self.assertTrue(self.drain())
        self.assertIn("3%", f.view()["decisions"][0]["note"])
        self.assertEqual(len(self.inbox()), 1)

    def test_changed_policy_blocks_an_otherwise_valid_order(self):
        self.stage()
        self.f.enable(maxBuyPct=5)
        self.f.ts = self.resume
        self.assertTrue(self.drain())
        self.assertIn("设置", self.f.view()["decisions"][0]["note"])
        self.assertFalse(self.inbox())

    def test_newer_book_must_still_meet_price_trigger_even_within_order_tolerance(self):
        self.stage()
        f = self.f
        f.ts = self.resume

        def reversal(code):
            # Original quote 10.00 vs 9.50 passes +5%. 9.95 no longer does.
            f.ts += 1
            return f.book(code, last=9950)

        f.fetch.side_effect = reversal
        self.assertTrue(self.drain())
        self.assertIn("盘口已不满足", f.view()["decisions"][0]["note"])
        self.assertFalse(f.view()["orders"] or self.inbox())

    def test_older_book_than_trigger_or_ledger_waits_for_an_update(self):
        self.stage()
        f = self.f
        f.ts = self.resume + 3
        f.fetch.side_effect = lambda code: dict(f.book(code), stamp=f.ts-1)
        self.assertTrue(self.drain())
        self.assertFalse(self.drain())
        self.assertFalse(f.view()["orders"] or self.inbox())
        f.ts += 6
        self.quotes.side_effect = lambda *_: {CODE: dict(symbol=CODE, stamp=f.ts-2, price=10)}
        f.tick()  # Matching has already seen a better timestamp than the next book.
        self.assertTrue(self.drain())
        self.assertFalse(f.view()["orders"] or self.inbox())
        f.ts += 6
        f.fetch.side_effect = f.book
        self.assertTrue(self.drain())
        self.assertEqual(len(self.inbox()), 1)

    def test_watch_and_position_price_triggers_use_original_thresholds_and_verified_volume(self):
        f = self.f
        f.ts = self.resume
        for kind, criterion in (
            ("watch", dict(kind="price_range", value=9.98, upper=10.10)),
            ("position", dict(kind="rise", value=5)),
        ):
            with self.subTest(kind=kind), paper.transaction(f.ts, read_only=True) as db:
                lead = dict(symbol=CODE, market="CN", kind=kind, criteria=[criterion],
                            stamp=stamp("11:26"), base=9.5, cost=9.5, high=10, _resumeCheck={})
                self.assertTrue(rules.price_trigger(lead, f.ts, lambda: f.ts))
                self.assertFalse(auto._resumed_trigger(db, [lead], f.book(CODE, last=9950), self.resume, f.ts))
                lead["criteria"] = [dict(kind="volume", value=2, upper=0)]
                with patch.object(rules, "_volume", return_value=2.1):
                    self.assertTrue(rules.price_trigger(lead, f.ts, lambda: f.ts))
                self.assertTrue(auto._resumed_trigger(db, [lead], f.book(CODE, last=9950), self.resume, f.ts))

    def test_missing_book_cannot_extend_the_two_minute_window(self):
        self.stage()
        self.f.ts = self.resume
        self.f.fetch.side_effect = OSError("暂不可用")
        self.assertTrue(self.drain())
        self.f.ts += 121
        self.f.fetch.side_effect = self.f.book
        self.assertTrue(self.drain())
        self.assertIn("超时", self.f.view()["decisions"][0]["note"])
        self.assertFalse(self.inbox())

    def test_wait_does_not_hide_overlong_research(self):
        self.stage(duration=361)
        self.f.ts = self.resume
        self.assertTrue(self.drain())
        self.assertIn("超时", self.f.view()["decisions"][0]["note"])
        self.quotes.assert_not_called()
        self.assertFalse(self.inbox())

    def test_expired_original_trigger_during_book_read_cannot_use_longer_merged_job(self):
        job = self.stage()
        f = self.f
        f.ts = self.resume
        with research.transaction(True) as db:
            db.execute("UPDATE evidence SET data=json_set(data,'$.expires',?) WHERE job=?", (f.ts+2, job))

        def slow_book(code):
            f.ts += 3
            return f.book(code)

        f.fetch.side_effect = slow_book
        self.assertTrue(self.drain())
        self.assertIn("失效", f.view()["decisions"][0]["note"])
        self.assertFalse(self.inbox())

    def test_watch_update_runs_after_commit_and_lost_ack_cannot_duplicate_order(self):
        job = self.stage()
        f = self.f
        with research.transaction(True) as db:
            db.execute("UPDATE paper_queue SET payload=json_set(payload,'$.pendingWatch',1) WHERE job=?",
                       (job,))
            staged = db.execute("SELECT * FROM paper_queue WHERE job=?", (job,)).fetchone()

        def after_commit(db, original, guard, ts):
            self.assertEqual(self.inbox(), [(job, ts, ts)])

        with patch.object(worker, "apply_resumed_watch", side_effect=after_commit) as apply:
            self.assertFalse(self.drain())
            apply.assert_not_called()
            f.ts = self.resume
            self.assertTrue(self.drain())
            apply.assert_called_once()
            # Simulate a crash between a committed ledger and the outbox acknowledgement.
            with research.transaction(True) as db:
                db.execute("INSERT INTO paper_queue VALUES(?,?)", tuple(staged))
                research.recover(db, f.ts)
            self.assertTrue(self.drain())
            self.assertEqual(len(f.view()["orders"]), 1)
            self.assertEqual(len(self.inbox()), 1)

    def test_next_day_never_reuses_prior_session_proposal(self):
        self.stage()
        self.f.ts = stamp("13:00", "2026-06-02")
        self.assertTrue(self.drain())
        self.assertIn("跨委托交易日", self.f.view()["decisions"][0]["note"])
        self.quotes.assert_not_called()
        self.assertFalse(self.inbox())
