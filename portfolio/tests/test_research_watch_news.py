"""Independent AI news checks. Synthetic feeds, a temporary DB, no credentials."""

import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import news_events
import news_finance_search
import research_conditions
import research_store as store
import research_watch as watch
import research_watch_news as worker
import scan_store

NOW = 1798000000
SYMBOL = "600000.XSHG"
BODY = "样例公司称量产计划延期，原定开工时间已推后。只有核验时可见的完整报道。"


def story(i, *, when=NOW-10, provider="longbridge", title="样例公司新工厂量产进展"):
    return dict(provider=provider, id=f"{provider}:{i}", time=when, title=title+str(i),
                publisher="媒体", summary="量产时间", url="https://example.org/"+str(i),
                _revision="private-revision", _issuer="private-issuer")


class WatchNewsTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "research.sqlite3"
        self.stop = threading.Event()
        self.enterContext(patch.object(holdings, "HOME", directory))
        self.enterContext(patch.object(news_events, "DATABASE", directory / "untouched.sqlite3"))
        with store.transaction(True) as db:
            start = NOW-1000
            store.change(db, dict(op="settings", revision=0, settings=dict(store.DEFAULTS, enabled=True)), start)
            task = dict(symbol=SYMBOL, market="CN", leads=[])
            condition = dict(kind="risk", text="工厂延期", keywords=["新工厂 量产"], value=0, upper=0)
            plan = dict(symbol=SYMBOL, name="样例公司", reason="跟踪后续进展", days=7,
                        action="watch", conditions=[condition])
            guard = watch.prepare(db, task, start)
            watch.apply(db, task, 1, dict(plans=[plan]), start, guard)
            self.w, = watch.eligible(db, NOW)
        self.clock = self.enterContext(patch.object(worker.time, "time", return_value=NOW))
        self.available = self.enterContext(patch.object(worker.news_model, "available", return_value=True))
        self.ai = self.enterContext(patch.object(worker.news_model, "complete",
                                                return_value=dict(relevance="high", reason="量产延期")))
        self.read = self.enterContext(patch.object(worker.news_article, "read", return_value=(BODY, "example.org")))
        self.search = self.enterContext(patch.object(news_finance_search, "search", return_value=("ok", [])))
        self.feed = dict(sources=[dict(provider=p, state="ok") for p in ("longbridge", "futu")], items=[story(1)])
        self.fetch = self.enterContext(patch.object(worker.news_feed, "fetch", return_value=self.feed))

    def settings(self, **changes):
        with store.transaction(True) as db:
            control = watch.config(db)
            watch.change(db, dict(op="watchSettings", revision=control["revision"],
                                  settings=dict(control["settings"], **changes)), self.clock.return_value)

    def set_market(self, enabled):
        with scan_store.transaction() as db:
            revision, settings, _, _ = scan_store.config(db)
        settings["markets"]["CN"] = enabled
        scan_store.update(dict(op="settings", revision=revision, settings=settings), self.clock.return_value)

    def tick(self, advance=0, ok=True):
        self.clock.return_value += advance
        self.assertEqual(worker.run_due(self.stop), ok)
        with store.transaction() as db:
            return worker.pending(db, self.w, self.clock.return_value)

    def used(self):
        with store.transaction() as db:
            return worker.stats(db, self.clock.return_value)

    def test_high_verified_fresh_story_and_reason_without_account_data(self):
        self.feed["items"] += [story(2, when=self.w["since"]), story(3, when=NOW+1),
                               dict(story(4, title="大盘走势"), summary="周报")]
        item, = self.tick()
        self.assertEqual(item["title"], story(1)["title"])
        self.assertEqual(item["reason"], "量产延期")
        self.assertEqual(item["key"], worker.leads._article_key(SYMBOL, "longbridge:1", item["title"]))
        self.assertEqual(self.used(), 1)
        with store.transaction() as db:
            self.assertEqual(worker.latest(db, self.w), {k: item[k] for k in ("title", "reason", "stamp")})
            self.assertEqual(worker.pending(db, self.w, NOW+worker.leads.NEWS_TTL), [])
            self.assertEqual(worker.pending(db, dict(self.w, version=2), NOW), [])
        self.assertFalse(news_events.DATABASE.exists())
        wire = json.loads(self.ai.call_args.args[1])
        self.assertEqual(wire["article"]["body"], BODY)
        self.assertNotIn("private-", str(wire))
        self.assertNotIn(BODY.encode(), self.path.read_bytes())
        self.assertNotIn(b"private-", self.path.read_bytes())
        self.assertNotIn(b"https://example", self.path.read_bytes())

    def test_disabled_expired_stopped_and_model_unavailable(self):
        self.settings(news=False)
        self.tick()
        self.settings(news=True)
        self.set_market(False)
        self.tick()
        self.set_market(True)
        self.stop.set()
        self.tick()
        self.available.assert_not_called()
        self.stop.clear()
        self.available.return_value = False
        self.tick(ok=False)
        self.available.return_value = True
        self.tick(self.w["until"]-NOW)
        self.fetch.assert_not_called()
        self.search.assert_not_called()
        self.assertEqual(self.used(), 0)

    def test_one_verified_article_can_queue_only_one_review_across_sources(self):
        item, = self.tick()
        research_conditions.poll(self.stop)
        research_conditions.poll(self.stop)
        with store.transaction(True) as db:
            row, = db.execute("SELECT * FROM jobs")
            self.assertEqual((row["kind"], row["status"], row["priority"]), ("watch", "queued", "P1"))
            lead, = store.evidence(db, row["id"])
            self.assertEqual((lead["trigger"], lead["key"]), ("news", item["key"]))
            # The same story independently found in a personal event has the
            # same public key. Its arrival cannot start another job.
            self.assertEqual(store.enqueue(db, dict(lead, kind="news"), "P1", NOW), 0)
        self.settings(news=False)
        with store.transaction() as db:
            self.assertFalse(watch.allowed(db, lead, NOW))

    def test_cadence_dedup_and_keyword_provider_intervals(self):
        self.tick()
        self.tick(599)
        self.fetch.assert_called_once_with(SYMBOL)
        self.assertEqual(self.search.call_count, 2)
        self.feed["items"] = [dict(story(2, provider="futu"), title=story(1)["title"]),
                              dict(story(3), url=story(1)["url"]+"#fragment")]
        self.tick(1)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.search.call_count, 2)
        self.tick(1200)
        self.assertEqual(self.search.call_count, 3)
        self.tick(1800)
        self.assertEqual(self.search.call_count, 5)
        self.ai.assert_called_once()
        self.read.assert_called_once()

    def test_stale_and_unreadable_editions_never_charge_other_editions_can_work(self):
        self.feed["sources"][0]["state"] = "expired"
        self.tick()
        self.read.assert_not_called()
        self.feed["sources"][0]["state"] = "ok"
        self.read.side_effect = worker.news_article.ArticleError("incomplete")
        self.tick(600)
        self.tick(600)
        self.read.assert_called_once()
        self.assertEqual(self.used(), 0)
        self.feed["items"][0]["related"] = [dict(story(2, provider="futu"), title=story(1)["title"])]
        self.read.side_effect = None
        self.assertEqual(len(self.tick(600)), 1)
        self.assertEqual(self.used(), 1)

    def test_search_hits_require_full_body_issuer_match(self):
        self.feed["items"] = []
        self.search.return_value = "ok", [story(1)]
        self.read.return_value = "另一家公司更新新工厂量产进度。", "example.org"
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.used(), 1)
        self.search.return_value = "ok", [story(2)]
        self.read.return_value = BODY, "example.org"
        item, = self.tick(1800)
        self.assertEqual(item["title"], story(2)["title"])
        self.assertTrue(all(call.args[1] == "新工厂 量产" for call in self.search.call_args_list))

    def test_independent_topics_rotate_excess_queries_and_bound_bursts(self):
        topics = self.w["conditions"] + [
            dict(kind="news", text="新车型进度", keywords=["新车型", "轿车", "量产"]),
            dict(kind="risk", text="项目融资变化", keywords=["增发", "融资", "配股"])]
        with store.transaction(True) as db:
            db.execute("UPDATE watches SET conditions=?", (json.dumps(topics),))
        self.feed["items"] = [story(i) for i in range(3)]
        self.tick()
        self.assertEqual(self.ai.call_count, 2)
        self.assertEqual(self.search.call_count, 12)
        self.tick(3600)
        self.assertEqual(self.ai.call_count, 3)
        self.assertEqual({call.args[1] for call in self.search.call_args_list},
                         {term for topic in topics for term in topic["keywords"]})
        for call in self.ai.call_args_list:
            self.assertEqual(json.loads(call.args[1])["event"]["title"], "工厂延期")

    def test_throttle_midnight_and_moderate_results_never_trigger(self):
        self.settings(newsLimit=1)
        self.ai.return_value = dict(relevance="medium", reason="仅为预测")
        self.assertEqual(self.tick(), [])
        self.tick(601)
        self.fetch.assert_called_once()
        self.assertEqual(self.used(), 1)
        midnight = store.day_start(NOW)+86400
        self.feed["items"] = [story(2, when=midnight-1)]
        self.ai.return_value = dict(relevance="low", reason="仅提及")
        self.assertEqual(self.tick(midnight-self.clock.return_value), [])
        self.assertEqual(self.used(), 1)
        self.assertEqual(self.ai.call_count, 2)

    def test_concurrent_reservations_cannot_overspend_and_calls_survive_removal(self):
        self.settings(newsLimit=1)
        event = worker._event(self.w, NOW)
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(lambda i: worker._reserve(event, story(i)), range(8)))
        self.assertEqual(sum(bool(value) for value in values), 1)
        with store.transaction(True) as db:
            db.execute("DELETE FROM watches")
        self.assertEqual(self.used(), 1)

    def test_paused_during_read_or_changed_during_model_discards_work(self):
        def pause(article):
            self.set_market(False)
            return BODY, "example.org"
        self.read.side_effect = pause
        self.assertEqual(self.tick(), [])
        self.ai.assert_not_called()
        self.set_market(True)
        self.feed["items"] = [story(2, when=NOW+5)]
        self.read.side_effect = None
        def replace(*args, **kwargs):
            with store.transaction(True) as db:
                watch.change(db, dict(op="watchAction", action="pause", id=self.w["id"],
                                      version=self.w["version"]), self.clock.return_value)
            return dict(relevance="high", reason="量产延期")
        self.ai.side_effect = replace
        self.assertEqual(self.tick(600), [])
        self.assertEqual(self.used(), 1)
        with store.transaction() as db:
            self.assertIsNone(worker.latest(db, self.w))
            self.assertEqual(db.execute("SELECT level FROM watch_news_checks").fetchone()[0], "cancelled")

    def test_network_and_billed_failure_no_replay_or_leaked_details(self):
        self.fetch.side_effect = OSError("private-token")
        self.assertEqual(self.tick(ok=False), [])
        self.fetch.side_effect = None
        self.ai.side_effect = worker.news_model.NewsModelError("timeout")
        self.assertEqual(self.tick(600, ok=False), [])
        self.assertEqual(self.tick(600), [])
        self.ai.assert_called_once()
        self.assertEqual(self.used(), 1)
        self.assertNotIn(b"private-", self.path.read_bytes())
