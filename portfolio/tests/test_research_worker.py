"""Research scheduler, budgets and restart behavior with no live accounts or processes."""

import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import research_store as store
import research_worker as worker
import scan_store

CN = "600000.XSHG"
HK = "00700.HK"
US = "ABC.US"
NOW = int(datetime.fromisoformat("2026-06-01T10:00:00+08:00").timestamp())
REPORT = dict(conclusion="watch", summary="需要跟踪新的公开信息", analysis="分析", risks="风险",
              followUp="复核", sources=[])


def lead(key, code=CN, *, kind="market", change=6, focus=True, when=NOW, **fields):
    data = dict(key=key, kind=kind, symbol=code, market=store.market_for(code), name="样例证券",
                stamp=when, detected=when, expires=when+1800, title="公开证据", source="本机样例")
    if kind == "market":
        data.update(price=100+change, base=100, change=change, priority=focus, threshold=5,
                    rule="rise" if change > 0 else "fall")
    return dict(data, **fields)


class ResearchWorker(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(holdings, HOME=self.home, DATABASE=self.home / "dummy.sqlite"))
        self.ts = NOW
        self.stop = threading.Event()
        self.enterContext(patch.multiple(worker, now=lambda: self.ts, _ERRORS=set(), _CANCEL=threading.Event(),
                                         _EVENTS={k: threading.Event() for k in worker._EVENTS}))
        self.read_signals, self.review = worker._signals, worker._refresh
        self.signals = self.enterContext(patch.object(worker, "_signals", return_value=[]))
        self.news = self.enterContext(patch.object(worker.leads, "news_leads", return_value=[]))
        self.focus = self.enterContext(patch.object(worker.scan_priority, "load_priority", return_value=[]))
        self.quotes = self.enterContext(patch.object(worker.scan_feeds, "quotes", return_value={}))
        self.refresh = self.enterContext(patch.object(worker, "_refresh", return_value=True))
        self.screen = self.enterContext(patch.object(worker.leads, "screen", side_effect=self.choose))
        self.codex = self.enterContext(patch.object(worker.codex, "run", side_effect=self.report))

    @staticmethod
    def report(task, *, stop, on_started):
        on_started()
        return REPORT.copy()

    @staticmethod
    def choose(batch, *, limit, before_call, now):
        if not before_call():
            raise RuntimeError("cancelled")
        return {item["key"]: "筛选通过" for item in batch[:limit]}

    def configure(self, **kwargs):
        with store.transaction(True) as db:
            state = store.config(db)
            settings = dict(state["settings"], enabled=True)
            settings.update(kwargs)
            store.change(db, dict(op="settings", settings=settings, revision=state["revision"]), self.ts)

    def run_manual(self, code=CN):
        with store.transaction(True) as db:
            return store.change(db, dict(op="run", symbol=code), self.ts)

    def queue(self, item, priority="P1"):
        with store.transaction(True) as db:
            return store.enqueue(db, item, priority, self.ts)

    def stats(self):
        return store.snapshot(self.ts)["stats"]

    def job(self, identity):
        return store.snapshot(self.ts, identity=identity)["item"]

    def dispatch(self, seconds=0):
        self.ts += seconds
        return worker.dispatch(self.stop)

    def set_markets(self, *codes):
        with scan_store.transaction() as db:
            revision, settings, _, _ = scan_store.config(db)
        settings.update(enabled=True, markets={m: m in codes for m in ("CN", "HK", "US")})
        scan_store.update(dict(op="settings", revision=revision, settings=settings), self.ts)

    def test_paused_markets_ignore_price_and_news_even_for_holdings(self):
        self.configure()
        self.set_markets("CN")
        self.focus.return_value = [dict(symbol=HK, kind="holding")]
        self.signals.return_value = [lead("risk", HK, change=-8), lead("bulk", US, focus=False), lead("cn")]
        self.news.return_value = [lead("us-news", US, kind="news"), lead("cn-news", kind="news")]
        worker.ingest()
        worker.screen()
        self.screen.assert_not_called()
        self.assertEqual((self.stats()["signals"], self.stats()["news"]), (1, 1))
        job, = store.snapshot(self.ts)["items"]
        self.assertEqual((job["symbol"], job["kind"]), (CN, "mixed"))
        self.assertTrue(self.dispatch(16))
        self.assertEqual(self.codex.call_args.args[0]["symbol"], CN)
        self.assertEqual(self.stats()["urgentCalls"], 0)

    def test_market_pause_removes_queued_automatic_jobs_but_keeps_manual_research(self):
        self.configure()
        self.set_markets("CN", "HK", "US")
        urgent = self.queue(lead("risk", HK, change=-7), "P0")
        automatic = self.queue(lead("story", US, kind="news"))
        self.ts += 1
        self.set_markets("CN")
        worker.ingest()
        for identity in (urgent, automatic):
            self.assertEqual(self.job(identity)["status"], "dropped")
        self.assertFalse(self.dispatch(16))
        self.codex.assert_not_called()
        explicit = self.run_manual(HK)
        worker.ingest()
        self.assertTrue(self.dispatch())
        self.assertEqual(self.job(explicit)["status"], "done")
        self.assertEqual([r["kind"] for r in self.codex.call_args.args[0]["leads"]], ["manual"])
        self.assertEqual((self.stats()["normalCalls"], self.stats()["urgentCalls"]), (1, 0))

    def test_screen_scope_is_rechecked_even_before_next_ingest(self):
        self.configure()
        self.set_markets("CN", "US")
        us = self.queue(lead("bulk-us", US, focus=False), "P2")
        cn = self.queue(lead("bulk-cn", focus=False), "P2")
        self.ts += 1
        self.set_markets("CN")
        worker.screen()
        self.assertEqual([x["symbol"] for x in self.screen.call_args.args[0]], [CN])
        self.assertEqual(self.job(us)["status"], "dropped")
        self.assertEqual(self.job(cn)["status"], "queued")
        self.assertEqual((self.stats()["screenCalls"], self.stats()["screenSelected"]), (1, 1))

    def test_pause_during_paid_screen_does_not_promote_stale_pick(self):
        self.configure()
        self.set_markets("CN", "US")
        identity = self.queue(lead("bulk-us", US, focus=False), "P2")
        def pause(batch, **kwargs):
            picks = self.choose(batch, **kwargs)
            self.ts += 1
            self.set_markets("CN")
            return picks
        self.screen.side_effect = pause
        worker.screen()
        self.dispatch()
        self.codex.assert_not_called()
        self.assertEqual(self.job(identity)["status"], "dropped")
        self.assertEqual((self.stats()["screenCalls"], self.stats()["screenSelected"]), (1, 0))

    def test_pause_during_quote_recheck_blocks_codex_before_launch(self):
        self.configure()
        self.set_markets("CN", "HK")
        identity = self.queue(lead("urgent", HK, change=-7), "P0")
        def pause(*args):
            self.ts += 1
            self.set_markets("CN")
            return True
        self.refresh.side_effect = pause
        self.dispatch()
        self.codex.assert_not_called()
        self.assertEqual(self.job(identity)["status"], "dropped")
        self.assertEqual(self.stats()["calls"], 0)

    def test_reopening_one_market_does_not_backfill_its_paused_interval(self):
        self.configure()
        self.set_markets("CN")
        self.ts += 2
        self.signals.return_value = [lead("late-price", HK, when=self.ts)]
        self.news.return_value = [lead("late-news", HK, kind="news", when=self.ts)]
        self.ts += 5
        self.set_markets("CN", "HK")
        worker.ingest()
        self.assertEqual(store.snapshot(self.ts)["items"], [])
        self.ts += 2
        self.news.return_value.append(lead("new-news", HK, kind="news", when=self.ts))
        worker.ingest()
        self.assertTrue(self.dispatch(16))
        self.assertEqual([x["key"] for x in self.codex.call_args.args[0]["leads"]], ["new-news"])

    def test_opt_in_validation_and_multi_window_conflict(self):
        worker.ingest()
        worker.screen()
        self.assertFalse(self.dispatch())
        for mock in (self.signals, self.news, self.focus, self.screen, self.codex):
            mock.assert_not_called()
        with self.assertRaises(ValueError):
            self.run_manual()
        for bad in (dict(reserve=30), dict(limit=True), dict(screenLimit=0), dict(enabled=1),
                    dict(screen="false"), dict(extra=1)):
            with self.assertRaises(ValueError):
                self.configure(**bad)
        self.configure()
        with self.assertRaises(store.Conflict), store.transaction(True) as db:
            store.change(db, dict(op="settings", settings=store.DEFAULTS, revision=0), self.ts)
        with self.assertRaises(ValueError):
            self.run_manual("600000")
        self.assertEqual((self.home/"research.sqlite3").stat().st_mode & 0o077, 0)

    def test_ingest_merges_overlapping_signals_and_late_news_once(self):
        self.configure()
        self.signals.return_value = [lead("bulk", focus=False), lead("watch", HK)]
        worker.ingest()
        self.ts += 30
        self.news.return_value = [lead("event", kind="news")]
        worker.ingest()
        worker.ingest()
        self.assertEqual(self.news.call_args.args[0], NOW)
        self.assertEqual(self.stats()["signals"], 2)
        self.assertEqual((self.stats()["news"], self.stats()["merged"]), (1, 1))
        self.assertEqual(len(store.snapshot(self.ts)["items"]), 2)
        worker.screen()
        self.screen.assert_not_called()
        self.dispatch(16)
        self.dispatch()
        self.assertEqual(self.stats()["calls"], 2)
        self.assertEqual(sorted(len(c.args[0]["leads"]) for c in self.codex.call_args_list), [1,2])
        self.assertEqual(store.snapshot(self.ts, code="600000.SH")["items"][0]["kind"], "mixed")

    def test_repeat_market_crossing_coalesced_but_risk_and_new_article_reopen(self):
        self.configure()
        initial = self.queue(lead("a"))
        self.assertFalse(self.dispatch())
        self.assertTrue(self.dispatch(16))
        self.assertEqual(self.queue(lead("a")), 0)
        self.assertEqual(self.queue(lead("b", when=self.ts)), initial)
        self.assertFalse(self.dispatch())
        urgent = self.queue(lead("c", change=-7, when=self.ts), "P0")
        self.assertNotEqual(urgent, initial)
        self.assertTrue(self.dispatch())
        later = self.queue(lead("d", kind="news", when=self.ts))
        self.assertNotIn(later, [initial, urgent])
        self.assertTrue(self.dispatch(16))
        self.assertEqual(len(self.codex.call_args.args[0]["history"]), 2)
        self.assertEqual(self.stats()["merged"], 1)
        self.assertEqual(self.stats()["success"], 3)

    def test_distinct_news_while_running_and_after_completion_reopens_but_reprint_does_not(self):
        self.configure()
        def news(article, title):
            key = worker.leads._article_key(CN, "longbridge:" + article, title)
            return lead(key, kind="news", title=title, eventId="e"*32, when=self.ts)
        first = news("1", "示例企业披露产能扩建进度")
        self.news.return_value = [first]
        worker.ingest()
        def report(task, **kwargs):
            result = self.report(task, **kwargs)
            self.news.return_value.append(news("2", "示例企业披露产能扩建进度！"))
            self.news.return_value.append(news("3", "示例企业确认项目获得审批"))
            worker.ingest()
            worker.ingest()
            return result
        self.codex.side_effect = report
        self.dispatch(16)
        self.assertEqual((self.stats()["news"],self.stats()["queued"]), (2,1))
        self.codex.side_effect = self.report
        self.dispatch(16)
        self.news.return_value.append(news("4", "示例企业发布正式投产公告"))
        worker.ingest()
        self.dispatch(16)
        worker.ingest()
        self.assertFalse(self.dispatch(16))
        self.assertEqual(self.stats()["calls"], 3)
        self.assertEqual([len(c.args[0]["leads"]) for c in self.codex.call_args_list], [1,1,1])
        self.assertEqual(len(self.codex.call_args.args[0]["history"]), 2)

    def test_revoked_news_is_excluded_before_dispatch_and_new_evidence_survives(self):
        self.configure()
        previous = lead("withdrawn", kind="news", title="旧报道")
        latest = lead("new", kind="news", title="更正公告", when=self.ts+5)
        first = self.queue(previous)
        self.ts += 5
        self.assertEqual(self.queue(latest), first)
        self.refresh.side_effect = lambda item, ts: item["key"] == "new"
        self.dispatch(16)
        self.assertEqual([item["key"] for item in self.codex.call_args.args[0]["leads"]], ["new"])
        gone = self.queue(lead("removed",kind="news",when=self.ts))
        self.dispatch(16)
        self.assertEqual(self.job(gone)["status"], "dropped")
        self.assertEqual(self.stats()["calls"], 1)
        self.assertEqual(self.queue(previous), 0)

    def test_expired_urgent_evidence_cannot_spend_reserved_budget_for_remaining_news(self):
        self.configure(limit=2, reserve=1)
        self.run_manual(US)
        self.dispatch()
        item = self.queue(lead("risk", change=-7, expires=self.ts+5), "P0")
        self.assertEqual(self.queue(lead("update", kind="news")), item)
        self.dispatch(16)
        self.dispatch()
        self.assertEqual(self.job(item)["status"], "dropped")
        self.assertEqual((self.stats()["calls"],self.stats()["urgentCalls"]), (1,0))
        self.assertEqual(self.stats()["remaining"], 1)
        self.codex.assert_called_once()

    def test_market_outage_still_allows_independent_news_with_ordinary_budget(self):
        self.configure()
        item = self.queue(lead("risk",change=-8), "P0")
        self.queue(lead("verified",kind="news",title="新公告"))
        def review(row, ts):
            if row["kind"] == "market":
                raise OSError("private-provider-detail")
            return True
        self.refresh.side_effect = review
        self.assertTrue(self.dispatch(16))
        self.assertEqual(self.job(item)["priority"], "P1")
        self.assertEqual((self.stats()["normalCalls"],self.stats()["urgentCalls"]), (1,0))
        self.assertEqual([r["kind"] for r in self.codex.call_args.args[0]["leads"]], ["news"])

    def test_removed_news_cannot_promote_unscreened_market_evidence(self):
        self.configure()
        item = self.queue(lead("bulk",focus=False), "P2")
        self.assertEqual(self.queue(lead("withdrawn",kind="news")),item)
        self.refresh.side_effect = lambda row, ts: row["kind"] == "market"
        self.dispatch(16)
        self.dispatch()
        self.codex.assert_not_called()
        self.assertIn(self.job(item)["status"], ("screening","dropped"))

    def test_reserved_capacity_priority_and_manual_quota_share(self):
        self.configure(limit=3, reserve=1)
        self.run_manual(US)
        self.dispatch()
        self.run_manual(HK)
        self.dispatch()
        self.configure(screenLimit=12)
        with self.assertRaisesRegex(ValueError, store.BUDGET):
            self.run_manual()
        self.focus.return_value = [dict(symbol=CN, kind="holding"), dict(symbol=HK, kind="watchlist")]
        self.signals.return_value = [lead("watch", HK, change=-7)]
        worker.ingest()
        self.dispatch(16)
        self.assertEqual(self.stats()["dropReasons"], [dict(reason=store.BUDGET,count=1)])
        self.signals.return_value = [lead("held", change=-7)]
        worker.ingest()
        self.assertTrue(self.dispatch())
        self.assertEqual(self.codex.call_args.args[0]["symbol"], CN)
        blocked = self.queue(lead("escalation", US, change=-8), "P0")
        self.assertFalse(self.dispatch())
        stats = self.stats()
        self.assertEqual((stats["calls"], stats["urgentCalls"], stats["remaining"]), (3,1,0))
        self.assertEqual(self.job(blocked)["message"], store.EXHAUSTED)

    def add_bulk(self, start, count):
        return [self.queue(lead(str(i), f"60{i:04d}.XSHG", change=6+i/10, focus=False, when=self.ts), "P2")
                for i in range(start, start+count)]

    def test_accelerates_on_arrivals_reserves_old_slots_and_feeds_pool(self):
        self.configure(limit=100, reserve=5, exploreLimit=90, screenLimit=100)
        self.add_bulk(0, 1)
        worker.screen()
        self.ts += 2
        self.add_bulk(1, 5)
        self.ts += 2
        self.add_bulk(6, 20)
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(self.stats()["screenPace"]["interval"], 5)
        self.ts += 1
        worker.screen()
        self.assertEqual(self.screen.call_count, 2)
        picked = [int(x["key"]) for x in self.screen.call_args.args[0]]
        self.assertEqual(picked, list(range(25,17,-1)) + [1,2,3,4])
        self.assertEqual(self.screen.call_args.kwargs["limit"], 2)
        self.assertFalse(self.stats()["screenPace"]["full"])
        self.assertEqual(self.stats()["screenPace"]["pending"], 3)
        self.ts += 9
        worker.screen()
        self.assertEqual(self.screen.call_count, 2)
        self.ts += 1
        worker.screen()
        self.assertEqual(self.screen.call_count, 3)
        self.assertEqual(self.stats()["screening"], 1)
        self.assertEqual(self.stats()["screenPace"]["interval"], 300)
        self.assertTrue(self.dispatch())
        self.ts += 44
        worker.screen()
        self.assertEqual(self.screen.call_count, 3)
        self.ts += 5
        worker.screen()
        self.assertEqual(self.stats()["screening"], 0)

    def test_small_old_queue_accelerates_but_failed_screen_has_full_backoff(self):
        self.configure(limit=100, reserve=5, screenLimit=100)
        self.add_bulk(1, 1)
        self.ts += 510
        self.add_bulk(2, 12)
        worker.screen()
        # Reserve the oldest four even when new arrivals have higher scores.
        self.assertIn("1", [row["key"] for row in self.screen.call_args.args[0]])
        self.assertTrue(self.dispatch())
        self.assertTrue(self.dispatch())
        self.ts += 50
        worker.screen()
        self.screen.assert_called_once()
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET created=? WHERE status='screening'", (self.ts-600,))
        def fail(batch, **kwargs):
            self.choose(batch, **kwargs)
            raise ValueError("test")
        self.screen.side_effect = fail
        worker.screen()
        self.assertEqual(self.stats()["screenFailed"], 1)
        self.add_bulk(20, 12)
        self.screen.side_effect = self.choose
        self.ts += 299
        worker.screen()
        self.assertEqual(self.screen.call_count, 2)
        self.ts += 1
        worker.screen()
        self.assertEqual(self.screen.call_count, 3)

    def test_double_reservation_and_running_batch_cannot_consume_another_call(self):
        self.configure(limit=100, reserve=5, screenLimit=100, screenConcurrency=1)
        self.add_bulk(1, 30)
        def slow(batch, *, limit, before_call, now):
            self.assertTrue(before_call())
            self.ts += 301
            worker.screen()
            self.assertEqual(self.stats()["screenCalls"], 1)
            return {}
        self.screen.side_effect = slow
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(self.stats()["screening"], 18)

    def test_two_independent_screen_batches_can_finish_out_of_order(self):
        self.configure(limit=100, reserve=5, exploreLimit=80, screenLimit=100)
        self.add_bulk(1, 40)
        batches = []
        def overlapping(batch, **kwargs):
            result = self.choose(batch, **kwargs)
            batches.append({x["key"] for x in batch})
            self.assertEqual(self.stats()["screenPace"]["inFlight"], len(batches))
            self.ts += 10
            worker.screen()
            return result
        self.screen.side_effect = overlapping
        worker.screen()
        self.assertEqual(len(batches), 2)
        self.assertEqual(len(batches[0] | batches[1]), 24)
        stats = self.stats()
        self.assertEqual((stats["screenSelected"], stats["screening"], stats["screenPace"]["inFlight"]), (4,16,0))

    def test_last_paid_screen_batch_is_not_dropped_by_second_worker(self):
        self.configure(limit=100, reserve=5, exploreLimit=80, screenLimit=1)
        self.add_bulk(1, 40)
        def last_batch(batch, **kwargs):
            result = self.choose(batch, **kwargs)
            self.ts += 8
            worker.screen()
            return result
        self.screen.side_effect = last_batch
        worker.screen()
        stats = self.stats()
        self.assertEqual((stats["screenCalls"],stats["screenSelected"],stats["screenRejected"]), (1,2,10))
        self.assertIn(dict(reason=store.SCREEN_LIMIT,count=28), stats["dropReasons"])
        self.assertEqual(stats["queued"],2)

    def test_full_pool_replaces_weaker_member_without_evicting_focus_or_running_jobs(self):
        self.configure(limit=100, reserve=5, exploreLimit=80, screenLimit=100)
        ids = self.add_bulk(1, 21)
        manual = self.run_manual(US)
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='queued' WHERE priority='P2'")
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (ids[0],))
        self.assertTrue(self.stats()["screenPace"]["full"])
        stronger = self.queue(lead("better", HK, focus=False, change=10), "P2")
        worker.screen()
        self.assertEqual(self.job(stronger)["status"], "queued")
        self.assertEqual(self.job(ids[0])["status"], "running")
        self.assertEqual(self.job(ids[1])["message"], store.REPLACED)
        self.assertEqual(self.job(manual)["status"], "queued")
        self.assertEqual(self.stats()["poolReplaced"], 1)
        self.assertEqual(self.stats()["screenPace"]["pending"], 20)

    def test_concurrency_validation_policy_guard_and_legacy_form(self):
        self.configure()
        for key, limit in (("screenConcurrency", 2), ("codexConcurrency", 6)):
            for bad in (0, limit+1, False, 1.2, "1"):
                with self.assertRaises(ValueError):
                    self.configure(**{key:bad})
        before = store.snapshot(self.ts)
        self.configure(**before["settings"])  # Filling in legacy caps preserves effective policy.
        self.configure(screenConcurrency=1, codexConcurrency=6)
        with store.transaction() as db:
            self.assertEqual(store.config(db)["policyRevision"], before["revision"])
        self.configure(limit=40)
        with store.transaction() as db:
            self.assertNotEqual(store.config(db)["policyRevision"], before["revision"])

    def test_multiple_studies_can_overlap_but_a_lower_cap_waits_for_completion(self):
        self.configure()
        for n in range(4):
            self.run_manual(f"60000{n}.XSHG")
        ready = threading.Barrier(4)
        release = threading.Event()
        def study(task, *, on_started, stop):
            on_started()
            ready.wait(5)
            release.wait(5)
            return REPORT.copy()
        self.codex.side_effect = study
        with ThreadPoolExecutor(max_workers=3) as workers:
            jobs = [workers.submit(worker.dispatch, self.stop, "normal") for _ in range(3)]
            try:
                ready.wait(5)
                self.assertEqual(self.stats()["running"], 3)
                self.assertFalse(worker.dispatch(self.stop, "normal"))
                self.configure(codexConcurrency=1)
                self.assertFalse(worker.dispatch(self.stop, "normal"))
                self.assertEqual(self.stats()["queued"], 1)
            finally:
                release.set()
            self.assertTrue(all(job.result(5) for job in jobs))
        self.assertEqual(self.stats()["success"], 3)
        self.codex.side_effect = self.report
        self.assertTrue(worker.dispatch(self.stop, "normal"))

    def test_unstarted_slots_protect_subquotas_and_release_on_failed_launch(self):
        self.configure(limit=8, reserve=2, focusLimit=1, exploreLimit=2)
        self.run_manual(CN)
        self.run_manual(HK)
        self.add_bulk(1, 2)
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='queued' WHERE priority='P2'")
            db.execute("UPDATE jobs SET status='running' WHERE symbol IN (?,?)", (CN, "600001.XSHG"))
            self.assertEqual(store.budget(db, store.config(db)["settings"], self.ts)["calls"], 0)
            self.assertIsNone(worker._next(db, self.ts, "normal"))
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0], 2)
            db.execute("UPDATE jobs SET status='failed' WHERE status='running'")
            self.assertEqual(worker._next(db, self.ts, "normal")["symbol"], HK)

    def test_borrowing_and_portfolio_overlap(self):
        self.configure()
        focus = self.run_manual(CN)
        self.run_manual(HK)
        self.queue(lead("bulk",US,focus=False), "P2")
        worker.screen()
        with store.transaction(True) as db:
            self.assertEqual(worker._next(db, self.ts, "normal")["id"],focus)
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (focus,))
            self.assertEqual(worker._next(db, self.ts, "normal")["symbol"],US)
            db.execute("UPDATE jobs SET status='running' WHERE symbol=?", (US,))
            self.assertEqual(worker._next(db, self.ts, "normal")["symbol"],HK)
            db.execute("UPDATE jobs SET symbol='',kind='portfolio' WHERE id=?", (focus,))
            db.execute("UPDATE evidence SET data=? WHERE job=?",
                       (json.dumps({"targets":[["example",HK,1]]}),focus))
            self.assertIsNone(worker._next(db,self.ts,"normal"))
            db.execute("UPDATE jobs SET status='done' WHERE symbol=?", (US,))
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (focus,))
            db.execute("UPDATE jobs SET status='running' WHERE symbol=?", (HK,))
            self.assertIsNone(worker._next(db,self.ts,"normal"))

    def test_pending_simulated_plan_occupies_only_its_symbol_until_ledger_commit(self):
        self.configure()
        first = self.run_manual(CN)
        self.assertTrue(self.dispatch())
        follow = self.run_manual(CN)
        other = self.run_manual(HK)
        with store.transaction(True) as db:
            db.execute("INSERT INTO paper_queue VALUES(?,?)",
                       (first, json.dumps({"decisions":[{"symbol":CN}]})))
            self.assertEqual(worker._next(db,self.ts,"normal")["id"], other)
            db.execute("DELETE FROM paper_queue WHERE job=?", (first,))
            self.assertEqual(worker._next(db,self.ts,"normal")["id"], follow)

    def test_screening_batch_size_timing_quota_and_beijing_midnight(self):
        self.configure(limit=4,reserve=1,screenLimit=1)
        for n in range(13):
            self.queue(lead(str(n), f"60{n:04d}.XSHG", change=n+6, focus=False), "P2")
        worker.screen()
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(len(self.screen.call_args.args[0]), 12)
        self.assertEqual(self.screen.call_args.kwargs["limit"], 1)
        self.assertEqual(self.stats()["screenSelected"], 1)
        self.assertEqual(self.stats()["screenRejected"], 11)
        self.ts += worker.SCREEN_INTERVAL
        worker.screen()
        self.assertIn(dict(reason=store.SCREEN_LIMIT,count=1), self.stats()["dropReasons"])
        self.assertTrue(self.dispatch())
        self.assertEqual(self.codex.call_args.args[0]["symbol"], "600012.XSHG")
        self.ts = int(datetime.fromisoformat("2026-06-01T23:59:59+08:00").timestamp())
        self.assertEqual((self.stats()["calls"], self.stats()["screenCalls"]), (1,1))
        self.ts += 1
        self.assertEqual((self.stats()["calls"], self.stats()["screenCalls"], self.stats()["dropped"]), (0,0,0))
        self.assertEqual((self.stats()["remaining"], self.stats()["normalRemaining"]), (4,3))
        self.assertEqual(len(store.snapshot(self.ts)["items"]), 13)

    def test_exploration_cap_leaves_capacity_for_tracked_stocks(self):
        self.configure(limit=5,reserve=1)
        self.ts += 3*3600
        first = self.queue(lead("a", focus=False, when=self.ts), "P2")
        second = self.queue(lead("b", HK, focus=False, when=self.ts), "P2")
        worker.screen()
        self.dispatch()
        self.dispatch()
        self.assertEqual([self.job(i)["status"] for i in (first, second)], ["done","done"])
        blocked = self.queue(lead("c", US, focus=False, when=self.ts), "P2")
        self.ts += worker.SCREEN_INTERVAL
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(self.job(blocked)["status"], "dropped")
        self.run_manual()
        self.assertTrue(self.dispatch())
        self.assertEqual(self.stats()["normalRemaining"], 1)

    def test_legacy_budget_default_and_compatible_update(self):
        old = dict(enabled=True, limit=50, reserve=6, screen=True, screenLimit=20)
        with store.transaction(True) as db:
            db.execute("UPDATE control SET settings=?", (json.dumps(old),))
        data = store.snapshot(self.ts)
        self.assertEqual(data["settings"], dict(old, focusLimit=44, exploreLimit=22,
                                                codexConcurrency=3, screenConcurrency=2))
        self.assertEqual(data["stats"]["exploreRemaining"], 12)
        self.configure(exploreLimit=31, focusLimit=14, codexConcurrency=4, screenConcurrency=1)
        with store.transaction(True) as db:
            store.change(db, dict(op="settings", revision=1, settings=dict(old, screenLimit=16)), self.ts)
        self.assertEqual(store.snapshot(self.ts)["settings"],
                         dict(old, screenLimit=16, focusLimit=14, exploreLimit=31,
                              codexConcurrency=4, screenConcurrency=1))
        for key in ("focusLimit", "exploreLimit"):
            for value in (-1, 45, False, 1.2, "1"):
                with self.assertRaises(ValueError):
                    self.configure(**{key:value})

    def test_split_carryover_rounding_and_midnight(self):
        release = store.day_start(NOW) + 13*3600
        for limit in range(201):
            am = store.split(limit, 0, release-1)
            self.assertEqual(sum(am[k] for k in ("morning","afternoon","flexible")), limit)
            self.assertEqual(am["unlocked"], am["morning"] + am["flexible"])
            self.assertEqual(am["available"] > 0, limit > 0)
            self.assertEqual(am["afternoon"] > 0, limit >= 2)
            self.assertEqual(store.split(limit, 1, release)["available"], max(0, limit-1))
        self.assertEqual(store.split(22, 12, release-1), dict(limit=22, used=12, morning=10,
            afternoon=10, flexible=2, unlocked=12, available=0, remaining=10, releaseAt=release))
        self.assertEqual(store.split(22, 3, release)["available"], 19)
        self.assertEqual(store.split(22, 0, release+11*3600)["available"], 12)

    def test_exploration_morning_cap_holds_viable_candidates_without_blocking_priority(self):
        self.configure(limit=6, reserve=1, exploreLimit=2)
        self.ts += 2*3600 + 45*60
        a = self.queue(lead("a", focus=False, when=self.ts), "P2")
        worker.screen()
        self.assertTrue(self.dispatch())
        self.assertEqual(self.job(a)["status"], "done")
        self.ts += 300
        b = self.queue(lead("b", HK, focus=False, when=self.ts), "P2")
        c = self.queue(lead("c", US, focus=False, when=self.ts), "P2")
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (b,))
            db.execute("UPDATE jobs SET expires=? WHERE id=?", (self.ts+30,c))
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(self.job(c)["message"],store.EXPLORE_MORNING)
        self.assertEqual(self.stats()["exploreReason"],store.EXPLORE_MORNING)
        self.assertFalse(self.dispatch())
        self.assertEqual(self.job(b)["status"],"queued")
        self.run_manual(CN)
        self.assertTrue(self.dispatch())
        self.assertEqual(self.stats()["focusCalls"],1)
        self.assertTrue(self.dispatch(10*60))
        self.assertEqual(self.job(b)["status"], "done")
        self.assertEqual(self.stats()["exploreReason"],store.EXPLORE_LIMIT)

    def test_screening_waits_for_afternoon_and_does_not_charge_for_filled_queue(self):
        self.configure(screenLimit=2, exploreLimit=10)
        self.ts += 2*3600 + 45*60
        self.queue(lead("a", focus=False, when=self.ts), "P2")
        worker.screen()
        self.ts += 300
        b = self.queue(lead("b", HK, focus=False, when=self.ts), "P2")
        worker.screen()
        self.assertEqual(self.stats()["screen"]["reason"],store.SCREEN_MORNING)
        self.assertEqual(self.job(b)["status"], "screening")
        self.ts += 600
        self.configure(exploreLimit=1)
        worker.screen()
        self.screen.assert_called_once()
        self.configure(exploreLimit=10)
        worker.screen()
        self.assertEqual(self.stats()["screenCalls"], 2)
        self.assertEqual(self.stats()["screen"]["reason"],store.SCREEN_LIMIT)
        self.assertEqual(self.job(b)["status"], "queued")

    def test_focus_and_explore_limits_independent_with_shared_reserve(self):
        self.configure(limit=6, reserve=1, focusLimit=1, exploreLimit=5)
        self.run_manual()
        self.dispatch()
        with self.assertRaisesRegex(ValueError, store.FOCUS_LIMIT):
            self.run_manual(HK)
        blocked = self.queue(lead("p1", HK))
        self.queue(lead("p2", US, focus=False), "P2")
        worker.screen()
        self.assertTrue(self.dispatch(20))
        self.assertEqual(self.job(blocked)["message"],store.FOCUS_LIMIT)
        self.assertEqual(self.stats()["explore"]["used"], 1)
        self.configure(exploreLimit=0)
        self.queue(lead("other",HK,focus=False), "P2")
        self.ts += 300
        worker.screen()
        self.screen.assert_called_once()
        self.queue(lead("urgent",CN,change=-7),"P0")
        self.assertTrue(self.dispatch())
        self.assertEqual(self.stats()["urgentCalls"], 1)
        self.assertEqual(self.stats()["calls"], 3)

    def test_screening_discard_after_disable_or_promote_during_request(self):
        self.configure()
        a = self.queue(lead("a", focus=False), "P2")
        b = self.queue(lead("b", HK, focus=False), "P2")
        def promote(batch, **kwargs):
            chosen = self.choose(batch, **kwargs)
            self.run_manual()
            self.configure(screen=False)
            return chosen
        self.screen.side_effect = promote
        worker.screen()
        self.assertEqual(self.job(b)["message"], store.SCREEN_OFF)
        self.assertEqual((self.job(a)["priority"], self.job(a)["status"]), ("P1","queued"))
        self.assertEqual((self.stats()["screenCalls"],self.stats()["screenSelected"]), (1,0))
        self.assertTrue(self.dispatch())

    def test_screening_failure_is_charged_once_no_raw_error_saved(self):
        self.configure()
        identity = self.queue(lead("a", focus=False), "P2")
        def fail(batch, **kwargs):
            self.choose(batch, **kwargs)
            raise OSError("private-details")
        self.screen.side_effect = fail
        worker.screen()
        self.ts += worker.SCREEN_INTERVAL
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(self.job(identity)["status"], "dropped")
        self.assertEqual((self.stats()["screenCalls"],self.stats()["screenFailed"]), (1,1))
        self.assertNotIn("private-", json.dumps(store.snapshot(self.ts)))
        self.codex.assert_not_called()

    def test_interrupted_paid_screening_is_not_replayed_after_restart(self):
        self.configure()
        identity = self.queue(lead("reserved",focus=False), "P2")
        def interrupted(batch, **kwargs):
            self.choose(batch, **kwargs)
            raise KeyboardInterrupt
        self.screen.side_effect = interrupted
        with self.assertRaises(KeyboardInterrupt):
            worker.screen()
        self.assertEqual(self.stats()["screenCalls"],1)
        self.ts += worker.SCREEN_INTERVAL + 1
        with store.transaction(True) as db:
            store.recover(db,self.ts)
        self.screen.side_effect = self.choose
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual((self.stats()["screenCalls"], self.stats()["screenFailed"]), (1,1))
        self.assertEqual(self.job(identity)["status"], "dropped")
        self.assertFalse(self.dispatch())
        self.codex.assert_not_called()

    def test_manual_double_click_and_concurrent_dispatch_start_only_one_process(self):
        self.configure()
        identity = self.run_manual()
        self.assertEqual(identity, self.run_manual("600000.SH"))
        gate = threading.Barrier(2)
        def meet(*args):
            if not self.codex.called:
                gate.wait(timeout=3)
            return True
        self.refresh.side_effect = meet
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker.dispatch, [self.stop,self.stop]))
        self.assertEqual(results.count(True), 1)
        self.codex.assert_called_once()
        self.assertEqual((self.job(identity)["status"],self.stats()["calls"]), ("done",1))

    def test_call_accounting_distinguishes_failure_before_and_after_start(self):
        self.configure()
        one = self.run_manual()
        self.codex.side_effect = worker.codex.ResearchError("start")
        self.dispatch()
        self.assertEqual(self.job(one)["status"], "failed")
        self.assertEqual(self.stats()["calls"], 0)
        self.queue(lead("a", HK))
        self.assertFalse(self.dispatch(20))
        def fail(task, *, on_started, stop):
            on_started()
            raise OSError("private-details")
        self.codex.side_effect = fail
        two = self.run_manual(US)
        self.assertTrue(self.dispatch())
        self.assertFalse(self.dispatch())
        self.assertEqual((self.stats()["failed"],self.stats()["calls"]), (2,1))
        self.assertNotIn("private-", self.job(two)["message"])
        self.assertEqual(self.codex.call_count, 2)

    def test_estimate_excludes_failures_market_reports_and_old_or_invalid_durations(self):
        self.configure()
        self.assertEqual(self.stats()["estimatedSeconds"], 120)
        with store.transaction(True) as db:
            def sample(seconds, code=CN, age=1, status="done"):
                end = self.ts - age
                db.execute("INSERT INTO jobs(status,symbol,started,finished) VALUES(?,?,?,?)",
                           (status,code,end-seconds,end))
            for seconds in (30,70,86,90,240):
                sample(seconds)
            sample(160, status="failed")
            sample(171, code="")
            sample(205, age=15*86400)
            sample(241)
            self.assertEqual(store.estimated_seconds(db,self.ts), 86)
            for _ in range(30):
                sample(30)
            self.assertEqual(store.estimated_seconds(db,self.ts), 60)

    def test_insufficient_time_drops_only_unclaimed_market_jobs_without_charge(self):
        self.configure()
        deadline = self.ts + 120 + store.TIME_BUFFER
        late = self.queue(lead("a", expires=deadline))
        screen = self.queue(lead("b",HK,focus=False,expires=deadline),"P2")
        worker.screen()
        self.assertFalse(self.dispatch(16))
        self.assertEqual([self.job(i)["message"] for i in (late,screen)], [store.TOO_LATE]*2)
        self.screen.assert_not_called()
        self.codex.assert_not_called()
        stats = self.stats()
        self.assertEqual((stats["tooLate"], stats["expired"], stats["calls"], stats["screenCalls"]), (2,0,0,0))
        self.queue(lead("risk", change=-7, expires=deadline), "P0")
        self.queue(lead("article", HK, kind="news", expires=deadline))
        self.run_manual(US)
        for _ in range(3):
            self.assertTrue(self.dispatch(16))
        self.assertEqual(self.codex.call_count, 3)

    def test_time_spent_gathering_screen_context_can_cancel_before_billing(self):
        self.configure()
        pending = self.queue(lead("p", focus=False, expires=self.ts+132), "P2")
        def slow_batch(batch, *, limit, before_call, now):
            self.ts += 3
            self.assertFalse(before_call())
            raise RuntimeError("cancelled before sending")
        self.screen.side_effect = slow_batch
        worker.screen()
        self.assertEqual(self.job(pending)["message"],store.TOO_LATE)
        self.assertEqual(self.stats()["screenCalls"],0)

    def test_near_deadline_exploration_takes_precedence_over_score_while_still_viable(self):
        self.configure()
        fast = self.queue(lead("strong", change=10,focus=False),"P2")
        soon = self.queue(lead("soon", HK,change=5,focus=False,expires=self.ts+202),"P2")
        with patch.object(store, "SCREEN_QUEUE", 1):
            worker.screen()
        self.assertEqual(self.job(fast)["message"], store.REPLACED)
        other = self.queue(lead("another", US, change=10, focus=False),"P2")
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (other,))
        self.assertTrue(self.dispatch())
        self.assertEqual(self.job(soon)["status"],"done")
        self.assertEqual(self.job(other)["status"],"queued")

    def test_close_blocks_new_ordinary_study_but_lunch_does_not(self):
        self.configure()
        self.ts = NOW + 89*60
        morning = self.queue(lead("morning",when=self.ts,expires=scan_store.market_expiry("CN",self.ts)))
        self.assertTrue(self.dispatch(16))
        self.assertEqual(self.job(morning)["status"],"done")
        self.ts = NOW + 299*60
        closing = self.queue(lead("closing",when=self.ts))
        self.assertFalse(self.dispatch(16))
        self.assertEqual(self.job(closing)["message"],store.TOO_LATE)
        self.codex.assert_called_once()

    def test_lunch_outage_does_not_use_a_stale_quote_or_repeat_a_paid_call(self):
        self.configure()
        self.set_markets("CN")
        self.refresh.side_effect = self.review
        self.ts = NOW + 88*60
        job = self.queue(lead("at_break", when=self.ts, expires=scan_store.market_expiry("CN", self.ts)))
        self.ts = NOW + 91*60
        with patch("paper_market.fetch_morning_close", return_value=None) as bars:
            self.assertFalse(self.dispatch())
            self.assertFalse(self.dispatch(60))
            bars.assert_called_once()
        self.assertEqual(self.job(job)["status"],"queued")
        self.assertIn("待复市",self.job(job)["message"])
        self.ts = NOW + 180*60
        self.quotes.return_value = {CN:dict(symbol=CN,stamp=NOW+90*60,price=106)}
        self.assertFalse(self.dispatch())
        self.codex.assert_not_called()
        self.quotes.return_value = {CN:dict(symbol=CN,stamp=self.ts+10,price=106)}
        self.assertTrue(self.dispatch(10))
        self.assertEqual(self.job(job)["status"],"done")
        self.codex.assert_called_once()

    def test_lunch_quote_that_arrives_after_reopen_must_not_override_new_live_price(self):
        self.configure()
        self.set_markets("CN")
        self.refresh.side_effect = self.review
        self.ts = NOW + 88*60
        job = self.queue(lead("crossing",when=self.ts,expires=scan_store.market_expiry("CN",self.ts)))
        self.ts = NOW + 179*60
        def slow_quote(code):
            self.ts = NOW + 180*60 + 1
            self.quotes.return_value = {CN:dict(symbol=code,stamp=self.ts,price=101)}
            return dict(symbol=code,stamp=NOW+90*60,price=106000)
        with patch("paper_market.fetch_morning_close", side_effect=slow_quote):
            self.dispatch()
        self.assertEqual(self.job(job)["status"], "dropped")
        self.codex.assert_not_called()

    def test_expired_before_during_preflight_and_after_launch(self):
        self.configure()
        expired = self.queue(lead("a", expires=self.ts))
        self.assertFalse(self.dispatch())
        self.assertEqual(self.job(expired)["message"], store.EXPIRED)
        def pause(*args):
            self.ts += 5
            return True
        self.refresh.side_effect = pause
        # Urgent checks bypass the duration estimate but still have to be
        # valid at the end of preflight.
        self.queue(lead("b", expires=self.ts+18), "P0")
        self.dispatch(16)
        self.codex.assert_not_called()
        self.assertEqual(self.stats()["expired"], 2)
        self.refresh.side_effect = [True,False]
        done = self.run_manual()
        self.dispatch()
        self.assertEqual(self.job(done)["status"], "done")
        self.assertIn("回顾", self.job(done)["message"])

    def test_disable_during_validation_and_after_process_starts(self):
        self.configure()
        a = self.run_manual()
        def disable(*args):
            self.configure(enabled=False)
            return True
        self.refresh.side_effect = disable
        self.assertFalse(self.dispatch())
        self.codex.assert_not_called()
        self.assertEqual(self.job(a)["message"], store.DISABLED)
        self.refresh.side_effect = None
        self.configure()
        b = self.run_manual()
        def cancel(task, *, on_started, stop):
            on_started()
            self.configure(enabled=False)
            worker.wake(cancel=True)
            if stop.is_set():
                raise worker.codex.ResearchError("stopped")
            return REPORT
        self.codex.side_effect = cancel
        self.dispatch()
        self.assertEqual(self.job(b)["status"], "failed")
        self.assertEqual(self.stats()["calls"], 1)
        self.configure()
        self.assertFalse(self.dispatch())
        self.codex.assert_called_once()

    def test_recheck_no_data_defer_then_recover_or_drop(self):
        self.configure()
        a = self.run_manual()
        self.refresh.side_effect = [OSError("private-details"),False]
        self.assertFalse(self.dispatch())
        self.assertEqual(self.job(a)["status"], "queued")
        self.assertFalse(self.dispatch(59))
        self.assertTrue(self.dispatch(1))
        self.assertEqual(self.job(a)["status"], "dropped")
        self.assertNotIn("private-", self.job(a)["message"])
        self.codex.assert_not_called()

    def test_read_real_signal_contract_and_public_quote_revalidation_offline(self):
        item = lead("a")
        self.assertFalse(self.review(item,self.ts))
        scan_store.update(dict(op="settings", revision=0, settings=dict(scan_store.DEFAULTS, enabled=True)), NOW)
        quote = dict(symbol=CN, name="测试", stamp=NOW, source="样例", price=106, previous=100)
        with scan_store.transaction(True) as db:
            scan_store.observe(db,"CN",[CN],{CN:quote},{CN},scan_store.DEFAULTS,NOW)
        item, = self.read_signals(NOW, NOW)
        self.assertEqual((item["kind"],item["symbol"],item["threshold"]), ("market",CN,5))
        self.assertEqual(self.read_signals(NOW+1, NOW+1), [])
        self.quotes.return_value = {CN:quote}
        self.assertTrue(self.review(item,NOW))
        for changed in (dict(stamp=NOW-1), dict(stamp=NOW+1), dict(price=104), dict(price=94)):
            self.quotes.return_value = {CN:dict(quote,**changed)}
            self.assertFalse(self.review(item,NOW))

    def test_private_fields_do_not_reach_prompt_or_detail(self):
        self.configure()
        a = self.queue(lead("private-key", kind="news", note="private-note", eventId="private-event",
                            keywords="private-keywords", cost="private-cost"))
        self.dispatch(16)
        task = self.codex.call_args.args[0]
        self.assertNotIn(b"private-", worker.codex._prompt(task))
        detail = store.snapshot(self.ts, identity=a)
        self.assertNotIn("private-", json.dumps(detail))
        self.assertEqual(detail["report"],REPORT)
        self.assertTrue(store.has_job(str(a),CN))
        self.assertFalse(store.has_job(str(a),HK))

    def test_restart_marks_interrupted_work_failed_and_reaps_expired_history(self):
        self.configure()
        a = self.run_manual()
        b = self.queue(lead("stale", HK, expires=self.ts+5))
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='running',started=? WHERE id=?", (self.ts,a))
            db.execute("INSERT INTO batches(started,state) VALUES(?,'running')", (self.ts,))
        self.ts += 10
        with store.transaction(True) as db:
            store.recover(db,self.ts)
        self.assertEqual((self.stats()["failed"],self.stats()["calls"],self.stats()["screenFailed"]), (1,1,1))
        self.assertEqual(self.job(b)["message"], store.EXPIRED)
        self.assertFalse(self.dispatch())
        self.ts += 8*86400
        worker.ingest()
        self.assertFalse(store.has_job(str(b),HK))
        self.assertTrue(store.has_job(str(a),CN))
        self.ts += 181*86400
        worker.ingest()
        self.assertEqual(store.snapshot(self.ts)["items"], [])
        self.codex.assert_not_called()

    def test_urgent_runs_alongside_ordinary_with_one_worker_per_lane(self):
        self.configure(codexConcurrency=1)
        normal = self.run_manual(CN)
        started, release = threading.Event(), threading.Event()
        def study(task, *, on_started, stop):
            on_started()
            if task["symbol"] == CN:
                started.set()
                self.assertTrue(release.wait(5))
            else:
                counts = self.stats()
                self.assertEqual((counts["running"], counts["runningUrgent"]), (2, 1))
                self.assertEqual((counts["calls"], counts["urgentCalls"]), (2, 1))
                self.assertFalse(worker.dispatch(self.stop, "urgent"))
            return REPORT.copy()
        self.codex.side_effect = study
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(worker.dispatch, self.stop, "normal")
            try:
                self.assertTrue(started.wait(5))
                self.run_manual(US)
                urgent = self.queue(lead("risk", HK, change=-7), "P0")
                same = self.queue(lead("escalation", CN, change=-8), "P0")
                self.assertFalse(worker.dispatch(self.stop, "normal"))
                self.assertTrue(worker.dispatch(self.stop, "urgent"))
                self.assertEqual(self.job(urgent)["status"], "done")
                self.assertEqual(self.job(normal)["status"], "running")
                self.assertEqual(self.job(same)["status"], "queued")
                self.assertFalse(worker.dispatch(self.stop, "urgent"))
            finally:
                release.set()
            self.assertTrue(job.result(5))
        self.assertTrue(worker.dispatch(self.stop, "urgent"))
        self.assertEqual(self.job(same)["status"], "done")
        self.assertEqual(self.stats()["calls"], 3)
        self.assertEqual(self.stats()["queued"], 1)

    def test_final_slot_reserved_during_launch_and_released_if_launch_fails(self):
        self.configure(limit=1, reserve=0)
        self.run_manual(CN)
        claim, release = threading.Event(), threading.Event()
        def delayed(task, *, on_started, stop):
            claim.set()
            release.wait(5)
            raise worker.codex.ResearchError("invalid")
        self.codex.side_effect = delayed
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(worker.dispatch, self.stop, "normal")
            try:
                self.assertTrue(claim.wait(5))
                urgent = self.queue(lead("risk", HK, change=-7), "P0")
                self.assertFalse(worker.dispatch(self.stop, "urgent"))
                self.assertEqual(self.job(urgent)["status"], "queued")
                self.assertEqual(self.stats()["calls"], 0)
            finally:
                release.set()
            self.assertTrue(job.result(5))
        self.codex.side_effect = self.report
        self.assertTrue(worker.dispatch(self.stop, "urgent"))
        self.assertEqual(self.job(urgent)["status"], "done")
        self.assertEqual(self.stats()["calls"], 1)

    def test_one_remaining_call_goes_to_ready_emergency(self):
        self.configure(limit=1, reserve=0)
        m = self.run_manual(CN)
        urgent = self.queue(lead("risk", HK, change=-7), "P0")
        self.assertFalse(worker.dispatch(self.stop, "normal"))
        self.assertTrue(worker.dispatch(self.stop, "urgent"))
        self.assertFalse(worker.dispatch(self.stop, "normal"))
        self.assertEqual(self.job(urgent)["status"], "done")
        self.assertEqual(self.job(m)["message"], store.EXHAUSTED)
        self.assertEqual(self.stats()["calls"], 1)

    def test_timeout_is_terminal_only_for_that_job_and_never_replayed(self):
        self.configure()
        failed = self.queue(lead("a"))
        self.ts += 16
        def timeout(task, *, on_started, stop):
            on_started()
            raise worker.codex.ResearchError("timeout")
        self.codex.side_effect = timeout
        self.assertTrue(worker.dispatch(self.stop, "normal"))
        self.assertEqual(self.job(failed)["status"], "failed")
        self.assertEqual(self.stats()["pauses"], [])
        self.queue(lead("screen", US, focus=False), "P2")
        self.queue(lead("risk", HK, change=-7), "P0")
        self.assertEqual((self.stats()["screening"], self.stats()["queued"], self.stats()["queuedUrgent"]), (1, 1, 1))
        worker.screen()
        self.assertEqual((self.stats()["screening"], self.stats()["queued"]), (0, 2))
        self.codex.side_effect = self.report
        self.assertTrue(worker.dispatch(self.stop, "urgent"))
        self.assertTrue(worker.dispatch(self.stop, "normal"))
        self.assertFalse(worker.dispatch(self.stop))
        self.assertEqual(self.stats()["calls"], 3)
        self.assertEqual(self.stats()["failed"], 1)
        self.assertEqual([c.args[0]["symbol"] for c in self.codex.call_args_list], [CN, HK, US])

    def test_service_pause_survives_concurrent_success_but_does_not_freeze_deepseek(self):
        self.configure()
        self.run_manual(CN)
        self.queue(lead("risk", HK, change=-7), "P0")
        def overlap(task, *, on_started, stop):
            on_started()
            if task["symbol"] == CN:
                self.ts += 1
                self.assertTrue(worker.dispatch(self.stop, "urgent"))
                return REPORT.copy()
            raise worker.codex.ResearchError("auth")
        self.codex.side_effect = overlap
        self.assertTrue(worker.dispatch(self.stop, "normal"))
        pause, = self.stats()["pauses"]
        self.assertEqual((pause["lane"], pause["resumeAt"]), ("all", self.ts+1800))
        self.queue(lead("bulk", US, focus=False, expires=self.ts+2000), "P2")
        worker.screen()
        self.assertEqual(self.stats()["screenSelected"], 1)
        self.assertFalse(worker.dispatch(self.stop, "normal"))
        self.ts += 1800
        self.codex.side_effect = self.report
        self.assertEqual(self.stats()["pauses"], [])
        self.assertTrue(worker.dispatch(self.stop, "normal"))

    def test_downgraded_emergency_uses_normal_lane_after_fresh_validation(self):
        self.configure()
        identity = self.queue(lead("risk", change=-7), "P0")
        self.queue(lead("news", kind="news"))
        self.refresh.side_effect = lambda item, ts: item["kind"]=="news"
        self.assertTrue(worker.dispatch(self.stop, "urgent"))
        self.assertEqual(self.job(identity)["status"], "queued")
        self.assertEqual(self.job(identity)["priority"], "P1")
        self.codex.assert_not_called()
        self.assertTrue(worker.dispatch(self.stop, "normal"))
        self.assertEqual((self.stats()["normalCalls"], self.stats()["urgentCalls"]), (1,0))

    def test_stop_signal_cannot_be_cleared_by_new_generation(self):
        self.configure()
        self.run_manual(CN)
        def overlap(task, *, on_started, stop):
            on_started()
            if task["symbol"] == CN:
                self.configure(enabled=False)
                worker.wake(cancel=True)
                self.configure()
                self.queue(lead("risk", HK, change=-7), "P0")
                self.assertTrue(worker.dispatch(self.stop, "urgent"))
                self.assertTrue(stop.is_set())
                raise worker.codex.ResearchError("stopped")
            self.assertFalse(stop.is_set())
            return REPORT.copy()
        self.codex.side_effect = overlap
        self.assertTrue(worker.dispatch(self.stop, "normal"))
        self.assertEqual((self.stats()["success"], self.stats()["failed"]), (1,1))
        self.assertFalse(self.stats()["pauses"])

    def test_background_pollers_wake_urgent_during_running_ordinary_study(self):
        self.configure()
        self.run_manual(US)
        normal, urgent, finish = threading.Event(), threading.Event(), threading.Event()
        def study(task, *, on_started, stop):
            on_started()
            (urgent if task["symbol"]==CN else normal).set()
            finish.wait(5)
            return REPORT.copy()
        self.codex.side_effect = study
        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(worker._poll, name, self.stop) for name in ("codex","urgent")]
            try:
                self.assertTrue(normal.wait(3))
                self.focus.return_value = [dict(symbol=CN,kind="holding")]
                self.signals.return_value = [lead("urgent-on-holding", change=-6)]
                worker.ingest()
                self.assertTrue(urgent.wait(3))
                stats = self.stats()
                self.assertEqual((stats["running"], stats["runningUrgent"], stats["screening"]), (2,1,0))
                self.screen.assert_not_called()
            finally:
                self.stop.set()
                finish.set()
                worker.wake()
                for w in workers:
                    w.result(timeout=5)
        self.assertEqual(self.stats()["success"], 2)
        self.assertFalse(worker.health())

    def test_old_timeout_migrates_without_replaying_job_or_resetting_settings(self):
        self.configure(limit=47)
        old = self.run_manual(CN)
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='failed',started=?,finished=?,message=? WHERE id=?",
                       (self.ts-240,self.ts,worker.codex.ResearchError("timeout").message,old))
            db.execute("UPDATE control SET backoff=?", (self.ts+300,))
            db.execute("DROP TABLE dispatch_pauses")
            db.execute("PRAGMA user_version=5")
        snapshot = store.snapshot(self.ts)
        self.assertEqual(snapshot["settings"]["limit"], 47)
        self.assertEqual(snapshot["stats"]["pauses"], [])
        self.assertEqual(self.job(old)["status"], "failed")
        self.queue(lead("direct",HK, change=-8),"P0")
        self.assertTrue(worker.dispatch(self.stop,"urgent"))
        self.assertEqual(self.stats()["calls"],2)
        self.codex.assert_called_once()

    def test_stale_ordinary_preflight_cannot_defer_a_new_emergency(self):
        self.configure()
        first = self.queue(lead("rise"))
        self.ts += 16
        def escalate(_item, _ts):
            self.queue(lead("adverse",change=-7,when=self.ts), "P0")
            raise OSError()
        self.refresh.side_effect = escalate
        self.assertFalse(worker.dispatch(self.stop,"normal"))
        self.refresh.side_effect = None
        self.assertTrue(worker.dispatch(self.stop,"urgent"))
        self.assertEqual(self.job(first)["status"],"done")
        self.assertEqual(self.stats()["urgentCalls"],1)
