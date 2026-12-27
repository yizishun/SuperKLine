"""Offline end-to-end tests of scheduled checks, persistence and opt-in boundaries."""

import json
import sqlite3
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_event_worker as worker
import news_events as events
import news_model

SYMBOL = "600000.XSHG"
NOW = 1798000000
BODY = "仅在内存中核验的完整报道" * 12


def story(i, when=NOW+1, title="新工厂量产进度", provider="longbridge"):
    return dict(id=provider+":"+str(i), title=title+str(i), provider=provider, time=when,
                publisher="测试媒体", summary="公开摘要", url="https://example.org/"+str(i),
                _revision="private-revision", _issuer="private-issuer")


class WorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(events, "DATABASE", root/"events.sqlite3"))
        self.clock = self.enterContext(patch.object(events.time, "time", return_value=NOW))
        self.enterContext(patch.object(news_model, "MODEL", "test-model"))
        self.available = self.enterContext(patch.object(news_model, "available", return_value=True))
        self.sources = [dict(provider=p, state="ok") for p in ("longbridge","futu")]
        self.items = [story(1)]
        self.fetch = self.enterContext(patch.object(worker.news_feed, "fetch",
            side_effect=lambda symbol: dict(items=self.items, sources=self.sources, symbol=symbol)))
        self.read = self.enterContext(patch.object(worker.news_article, "read", return_value=(BODY, "example.org")))
        self.ai = self.enterContext(patch.object(news_model, "complete",
            return_value=dict(relevance="high", reason="确认投产")))
        self.stop = threading.Event()
        self.event = self.call("create", symbol=SYMBOL, name="示例股份", title="新工厂进度", keywords="量产")["event"]
        self.key = dict(symbol=SYMBOL, id=self.event["id"])

    def call(self, op, **kw):
        result = events.handle(dict(op=op, **kw))
        self.assertTrue(result["ok"], result)
        return result

    def activate(self, limit=20):
        self.call("settings", enabled=True, limit=limit)
        self.call("auto", **self.key, enabled=True)

    def tick(self, advance=601):
        self.clock.return_value += advance
        worker.run_due(self.stop)
        return self.call("get", id=self.event["id"])

    def test_disabled_by_default_and_only_new_reports_after_both_opt_ins(self):
        self.assertFalse(self.event["auto"])
        info = self.tick()["tracking"]
        self.assertEqual((info["enabled"], info["limit"], info["used"]), (False,20,0))
        self.call("auto", **self.key, enabled=True)
        self.tick()
        self.fetch.assert_not_called()
        self.call("settings", enabled=True, limit=3)
        start = self.clock.return_value
        self.items += [story(2, start), story(3, start+1, "大盘午评"), story(4, start+2)]
        self.assertEqual(self.tick()["event"]["count"], 1)
        self.assertEqual(self.read.call_args.args[0]["id"], "longbridge:4")
        self.assertEqual(self.tick(20)["tracking"]["used"], 1)
        self.fetch.assert_called_once_with(SYMBOL)
        self.tick()
        self.ai.assert_called_once()
        self.call("settings", enabled=False, limit=3)
        self.items.append(story(5, self.clock.return_value+1))
        self.tick()
        self.call("settings", enabled=True, limit=3)
        self.tick()
        self.ai.assert_called_once()

    def test_verified_high_pending_low_unread_and_decisions_without_feed(self):
        self.activate()
        self.items = [story(i, NOW+5-i) for i in range(1,5)]
        self.ai.side_effect = [dict(relevance=level,reason="正文依据") for level in ("high","medium","medium","low")]
        data = self.tick()
        e = data["event"]
        self.assertEqual((e["count"],e["unread"],e["pending"],data["tracking"]["used"]), (1,1,2,4))
        self.assertTrue(e["articles"][0]["auto"])
        self.assertEqual(e["articles"][0]["reason"], "正文依据")
        badges = self.call("badges", symbol=SYMBOL)
        self.assertEqual((badges["unread"],badges["pending"]), (1,2))
        self.assertEqual(self.call("badges", symbol="TEST.US")["events"], [])
        for req in self.ai.call_args_list:
            payload = json.loads(req.args[1])
            self.assertEqual(payload["article"]["body"], BODY)
            self.assertNotIn("private-", req.args[1])
        self.items = []
        first, other = e["candidates"]
        wrong = dict(op="decide", id=e["id"], symbol="TEST.US", article=first["id"], accept=True)
        self.assertEqual(events.handle(wrong)["error"],"invalid")
        self.call("decide", **self.key, article=first["id"], accept=True)
        self.call("decide", **self.key, article=other["id"], accept=False)
        self.assertEqual(events.handle(dict(op="decide", **self.key, article=other["id"], accept=True))["error"],"stale")
        last = self.call("read", **self.key, articles=[e["articles"][0]["id"]])["event"]
        self.assertEqual((last["count"],last["unread"],last["pending"]), (2,0,0))
        self.assertFalse(next(a for a in last["articles"] if a["id"]==first["id"])["auto"])
        self.call("unlink", **self.key, articles=[e["articles"][0]["id"]])
        self.items = [story(i) for i in range(1,5)]
        self.assertEqual(self.tick()["event"]["count"], 1)
        self.assertEqual(self.ai.call_count, 4)
        self.assertNotIn(BODY.encode(), events.DATABASE.read_bytes())
        self.assertNotIn(b"private-", events.DATABASE.read_bytes())

    def test_daily_reservation_survives_restarts_cap_changes_and_midnight(self):
        self.activate(limit=1)
        self.items.append(story(2))
        data = self.tick()
        cutoff = (events.day(NOW)+1)*86400-28800
        self.assertEqual((data["tracking"]["status"],data["tracking"]["nextRun"]), ("quota",cutoff))
        self.tick()
        self.fetch.assert_called_once()
        self.call("settings", enabled=True, limit=2)
        self.assertEqual(self.tick()["tracking"]["used"],2)
        self.call("settings", enabled=True, limit=1)
        self.items.append(story(3))
        self.assertEqual(self.tick()["tracking"]["used"],2)
        self.clock.return_value=cutoff-1
        self.assertEqual(self.call("list")["tracking"]["used"],2)
        self.assertEqual(self.tick(1)["tracking"]["used"],1)
        self.assertEqual(self.ai.call_count,3)

    def test_same_symbol_shares_feed_and_quota_across_events(self):
        self.activate(limit=1)
        e=self.call("create",symbol=SYMBOL,title="量产")["event"]
        self.call("auto",id=e["id"],symbol=SYMBOL,enabled=True)
        self.tick()
        self.fetch.assert_called_once()
        self.ai.assert_called_once()
        self.assertEqual(sum(e["count"] for e in self.call("list")["events"]),1)

    def test_concurrent_writers_cannot_overspend_the_last_call(self):
        self.activate(limit=1)
        with events.transaction() as db:
            row = dict(db.execute("SELECT revision,generation FROM event_watches,tracking").fetchone(),**self.key)
        with ThreadPoolExecutor(max_workers=5) as pool:
            outcomes = list(pool.map(lambda i: worker._reserve(row,story(i)), range(8)))
        self.assertEqual(outcomes.count(True),1)
        self.assertEqual(self.call("list")["tracking"]["used"],1)

    def test_archive_during_read_and_restore_require_fresh_opt_in(self):
        self.activate()
        def archive(article):
            self.call("archive", **self.key, archived=True)
            return BODY,"example.org"
        self.read.side_effect=archive
        data = self.tick()
        self.ai.assert_not_called()
        self.assertTrue(data["event"]["archived"])
        self.assertEqual(data["tracking"]["active"],0)
        restored = self.call("archive", **self.key, archived=False)
        self.assertFalse(restored["event"]["auto"])

    def test_pause_and_reenable_during_model_call_discards_reply(self):
        self.activate()
        def pause(*args,**kwargs):
            self.call("settings", enabled=False, limit=20)
            self.call("settings", enabled=True, limit=20)
            return dict(relevance="high",reason="已确认")
        self.ai.side_effect=pause
        data = self.tick()
        self.assertEqual(data["tracking"]["used"],1)
        self.assertEqual(data["event"]["count"],0)

    def test_stale_source_missing_full_text_and_duplicate_editions(self):
        self.activate()
        self.sources[0]["state"]="expired"
        self.items=[story(1), story(2,provider="futu")]
        self.read.side_effect=worker.news_article.ArticleError("incomplete")
        data=self.tick()
        self.assertEqual(data["tracking"]["unavailable"],1)
        self.assertEqual(data["tracking"]["used"],0)
        self.ai.assert_not_called()
        self.sources[0]["state"]="ok"
        self.items=[dict(story(3),related=[story(4,provider="futu")])]
        self.read.side_effect=[worker.news_article.ArticleError("restricted"),(BODY,"example.org")]
        data=self.tick()
        self.assertEqual(data["event"]["articles"][0]["id"],"futu:4")
        self.assertNotIn("related", self.read.call_args.args[0])
        self.tick()
        self.ai.assert_called_once()

    def test_model_failure_consumes_only_one_attempt_and_does_not_replay(self):
        self.activate()
        self.ai.side_effect=news_model.NewsModelError("timeout")
        data=self.tick()
        self.assertEqual((data["tracking"]["status"],data["tracking"]["used"]),("model",1))
        self.tick()
        self.ai.assert_called_once()
        self.assertFalse(data["event"]["articles"])

    def test_invalid_settings_and_absent_model_do_not_trigger_reads(self):
        for enabled,limit in [(True,0),(True,201),(True,False),(True,2.0),(1,20)]:
            self.assertEqual(events.handle(dict(op="settings",enabled=enabled,limit=limit))["error"],"invalid")
        self.activate()
        self.available.return_value=False
        self.assertEqual(self.tick()["tracking"]["status"],"model")
        self.fetch.assert_not_called()

    def test_upgrade_keeps_existing_manual_events_and_opt_out(self):
        with sqlite3.connect(events.DATABASE) as db:
            for table in ("event_watches","event_checks","tracking_usage","tracking"):
                db.execute("DROP TABLE "+table)
            db.execute("PRAGMA user_version=0")
        data=self.tick()
        self.assertEqual(data["event"],self.event)
        self.assertFalse(data["tracking"]["enabled"])
        self.fetch.assert_not_called()

    def test_unavailable_report_backs_off_without_starving_a_new_edition(self):
        self.activate()
        self.read.side_effect = worker.news_article.ArticleError("restricted")
        self.tick()
        self.tick()
        self.read.assert_called_once()
        self.ai.assert_not_called()
        self.read.side_effect = None
        self.items = [dict(story(1), related=[story(2,provider="futu")])]
        data = self.tick()
        self.assertEqual(data["event"]["articles"][0]["id"],"futu:2")
        self.tick(worker.RETRY_AFTER)
        self.ai.assert_called_once()

    def test_manual_link_wins_while_waiting_for_ai(self):
        self.activate()
        def manual_link(*args, **kw):
            with patch.object(worker.news_feed, "cached_articles", return_value=self.items):
                self.call("link", **self.key, articles=["longbridge:1"])
            return dict(relevance="medium",reason="需要核对")
        self.ai.side_effect = manual_link
        data = self.tick()["event"]
        self.assertEqual((data["count"],data["pending"],data["unread"]), (1,0,0))
        self.assertFalse(data["articles"][0]["auto"])
