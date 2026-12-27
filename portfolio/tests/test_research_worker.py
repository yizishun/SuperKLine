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
        first = self.queue(lead("a", focus=False), "P2")
        second = self.queue(lead("b", HK, focus=False), "P2")
        worker.screen()
        self.dispatch()
        self.dispatch()
        self.assertEqual([self.job(i)["status"] for i in (first, second)], ["done","done"])
        blocked = self.queue(lead("c", US, focus=False), "P2")
        self.ts += worker.SCREEN_INTERVAL
        worker.screen()
        self.screen.assert_called_once()
        self.assertEqual(self.job(blocked)["status"], "dropped")
        self.run_manual()
        self.assertTrue(self.dispatch())
        self.assertEqual(self.stats()["normalRemaining"], 1)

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

    def test_expired_before_during_preflight_and_after_launch(self):
        self.configure()
        expired = self.queue(lead("a", expires=self.ts))
        self.assertFalse(self.dispatch())
        self.assertEqual(self.job(expired)["message"], store.EXPIRED)
        def pause(*args):
            self.ts += 5
            return True
        self.refresh.side_effect = pause
        self.queue(lead("b", expires=self.ts+18))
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
