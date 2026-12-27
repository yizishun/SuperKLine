"""Event keyword searches against temporary SQLite and simulated provider/model responses."""

import json
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_event_worker as worker
import news_events as events
import news_finance_search
import news_model

NOW = 1798000000
SYMBOL = "600000.XSHG"
NAME = "演示股份"
TITLE = "芯片量产进展"
BODY = "公开报道确认芯片开始量产。仅用于测试完整正文，不应进入事件库。"
PROVIDERS = ["futu", "longbridge"]


def story(n, when=NOW+1, provider="futu", title=None):
    return dict(id=f"{provider}:{n}", provider=provider, time=when, title=title or f"芯片量产取得阶段进展第{n}期",
                summary="芯片量产简报", publisher="演示报刊", url=f"https://example.org/{provider}/{n}",
                _revision="private-test-edition", _futu_rows=[{"content": BODY}])


class EventSearchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(events, "DATABASE", root/"events.sqlite3"))
        self.clock = self.enterContext(patch.object(events.time, "time", return_value=NOW))
        self.enterContext(patch.object(news_model, "MODEL", "test-model"))
        self.enterContext(patch.object(news_model, "available", return_value=True))
        self.stop = threading.Event()
        self.feed = self.enterContext(patch.object(worker.news_feed, "fetch",
            return_value=dict(sources=[dict(provider=p, state="ok") for p in PROVIDERS], items=[])))
        self.hits = {p: ("ok", []) for p in PROVIDERS}
        self.search = self.enterContext(patch.object(news_finance_search, "search",
            side_effect=lambda provider, query, now: self.hits[provider]))
        self.read = self.enterContext(patch.object(worker.news_article, "read",
            return_value=(NAME + BODY, "example.org")))
        self.model = self.enterContext(patch.object(news_model, "complete",
            return_value=dict(relevance="high", reason="确认进展")))

    def call(self, op, **data):
        result = events.handle(dict(op=op, **data))
        self.assertTrue(result["ok"], result)
        return result

    def watch(self, **changes):
        fields = dict(symbol=SYMBOL, name=NAME, title=TITLE, keywords="芯片", searchSources=PROVIDERS)
        key = dict(symbol=SYMBOL, id=self.call("create", **dict(fields, **changes))["event"]["id"])
        self.call("auto", **key, enabled=True)
        return key

    def tick(self, key, seconds=600):
        self.clock.return_value += seconds
        worker.run_due(self.stop)
        return self.call("get", **key)

    def test_version_one_keywords_and_manual_events_never_opt_in_implicitly(self):
        legacy = self.call("create", symbol=SYMBOL, title="原有追踪", keywords="原有本地关键词")["event"]
        key = dict(symbol=SYMBOL, id=legacy["id"])
        self.call("auto", **key, enabled=True)
        with closing(sqlite3.connect(events.DATABASE)) as db:
            db.executescript("DROP TABLE event_searches; DROP TABLE event_matches; PRAGMA user_version=1;")
        self.assertEqual(self.tick(key)["event"]["searchSources"], [])
        self.feed.assert_not_called()
        self.call("settings", enabled=True, limit=20)
        self.call("create", symbol=SYMBOL, title="手动追踪", keywords="手动关键词", searchSources=PROVIDERS)
        self.assertTrue(self.tick(key)["event"]["auto"])
        self.feed.assert_called_once_with(SYMBOL)
        self.search.assert_not_called()
        self.model.assert_not_called()

    def test_generated_phrases_are_editable_and_invalid_edits_roll_back(self):
        self.model.return_value = dict(keywords=["芯片  量产", "HBM4", "hbm4"])
        args = dict(symbol=SYMBOL, name=NAME, title=TITLE, note="仅作本地草稿", generate=True,
                    searchSources=["longbridge"])
        created = self.call("create", **args)["event"]
        self.assertEqual(created["keywords"], "芯片 量产、HBM4")
        self.assertEqual(json.loads(self.model.call_args.args[1]), dict(symbol=SYMBOL, name=NAME, title=TITLE))
        self.assertEqual(events.handle(dict(op="create", **args))["error"], "duplicate")
        self.model.assert_called_once()
        edit = dict(id=created["id"], symbol=SYMBOL, title=TITLE, keywords="新一代芯片", searchSources=["futu"])
        saved = self.call("edit", **edit)["event"]
        for changes in (dict(keywords=""), dict(keywords="https://example.org"), dict(keywords="量产 12345678"),
                        dict(keywords="一月、二月、三月、四月、五月、六月、七月"),
                        dict(searchSources=["unknown"]), dict(searchSources="longbridge")):
            self.assertFalse(events.handle(dict(edit, op="edit", **changes))["ok"])
        self.assertEqual(self.call("get", id=created["id"])["event"], saved)
        self.search.assert_not_called()
        self.model.assert_called_once()

    def test_shared_phrases_are_polled_once_every_thirty_or_sixty_minutes(self):
        key = self.watch(keywords="芯片  量产，HBM4、hbm4", note="私有备注")
        self.watch(title="另一事件", keywords="芯片 量产")
        self.tick(key)
        self.search.assert_not_called()
        self.call("settings", enabled=True, limit=20)
        for i in range(7):
            self.search.reset_mock()
            result = self.tick(key)
            expected = [call(p, q, self.clock.return_value)
                        for p, interval in (("futu", 3), ("longbridge", 6)) if i % interval == 0
                        for q in ("芯片 量产", "HBM4")]
            self.assertCountEqual(self.search.call_args_list, expected)
            self.assertEqual(result["tracking"]["used"], 0)
        self.assertEqual(self.feed.call_count, 7)
        self.model.assert_not_called()

    def test_preview_is_read_only_bounded_and_keeps_body_and_links_off_the_bridge(self):
        args = dict(symbol=SYMBOL, keywords="芯片、芯片", searchSources=PROVIDERS)
        self.hits["futu"] = "ok", [story(i, NOW-i) for i in range(1, 8)] + [
            story(8, NOW-8*86400), story(9, NOW+1)]
        self.hits["longbridge"] = "ok", [story(1, NOW-1, "longbridge")]
        result = self.call("preview", **args)
        self.assertCountEqual(self.search.call_args_list, [call(p, "芯片", NOW) for p in PROVIDERS])
        self.assertEqual((result["count"], len(result["items"])), (7, 5))
        self.assertEqual([a["time"] for a in result["items"]], [NOW-i for i in range(1, 6)])
        for item in result["items"]:
            self.assertEqual(set(item), {"title", "time", "provider", "query"})
        self.assertFalse(events.DATABASE.exists())
        self.feed.assert_not_called()
        self.read.assert_not_called()
        self.model.assert_not_called()
        self.search.reset_mock()
        bad = events.handle(dict(args, op="preview", searchSources=["other"]))
        self.assertFalse(bad["ok"])
        self.search.assert_not_called()

    def test_mixed_sources_strict_cutoff_and_indirect_hit_needs_confirmation(self):
        self.call("settings", enabled=True, limit=20)
        key = self.watch()
        self.feed.return_value = dict(sources=[dict(provider="futu", state="expired")], items=[story(6)])
        self.hits["futu"] = "ok", [story(1, NOW-1), story(2, NOW), story(3), story(4, NOW+601)]
        self.hits["longbridge"] = "limited", []
        self.read.return_value = BODY, "example.org"
        data = self.tick(key)
        event = data["event"]
        self.assertEqual({s["provider"]: (s["state"], s["hits"]) for s in event["searches"]},
                         {"longbridge": ("limited", 0), "futu": ("ok", 1)})
        self.assertEqual((event["count"], event["pending"], data["tracking"]["used"]), (0, 1, 1))
        candidate, = event["candidates"]
        self.assertEqual((candidate["id"], candidate["matchedQuery"]), ("futu:3", "芯片"))
        self.assertNotIn("private-test-edition", self.model.call_args.args[1])
        self.assertEqual(json.loads(self.model.call_args.args[1])["article"]["body"], BODY)
        accepted = self.call("decide", **key, article=candidate["id"], accept=True)["event"]
        self.assertEqual(accepted["articles"][0]["matchedQuery"], "芯片")
        for secret in (BODY, "private-test-edition"):
            self.assertNotIn(secret, str(data))
            self.assertNotIn(secret.encode(), events.DATABASE.read_bytes())

    def test_quantity_containing_a_code_is_not_issuer_evidence(self):
        self.call("settings", enabled=True, limit=20)
        key = self.watch()
        self.hits["futu"] = "ok", [story(1)]
        self.read.return_value = "本周芯片产量为16000000件。" + BODY, "example.org"
        event = self.tick(key)["event"]
        self.assertEqual((event["count"], event["pending"]), (0, 1))

    def test_cross_provider_replay_cannot_displace_newer_unread_work(self):
        self.call("settings", enabled=True, limit=20)
        key = self.watch()
        self.hits["futu"] = "ok", [story(1)]
        first = self.tick(key)["event"]
        self.assertEqual((first["count"], first["articles"][0]["matchedQuery"]), (1, "芯片"))
        # A later repost has a different URL, provider and ID. Its matching
        # headline should not use the one remaining full-text slot.
        self.hits["futu"] = "ok", []
        self.hits["longbridge"] = "ok", [story(2, NOW+1200, "longbridge", story(1)["title"]),
                                        story(3, NOW+700, "longbridge")]
        with patch.object(worker, "MAX_READS", 1):
            result = self.tick(key, 3600)
        self.assertEqual([a["id"] for a in result["event"]["articles"]], ["futu:1", "longbridge:3"])
        self.assertEqual(result["tracking"]["used"], 2)
        self.tick(key, 3600)
        self.assertEqual(self.model.call_count, 2)

    def test_global_quota_and_inaccessible_text(self):
        self.call("settings", enabled=True, limit=1)
        key = self.watch()
        self.hits["futu"] = "ok", [story(1), story(2, NOW+2), story(3, NOW+3)]
        self.read.side_effect = [worker.news_article.ArticleError("incomplete"), (NAME+BODY, "example.org")]
        first = self.tick(key)
        self.assertEqual(first["tracking"]["status"], "quota")
        self.assertEqual(first["tracking"]["unavailable"], 1)
        self.assertEqual(first["event"]["articles"][0]["id"], "futu:2")
        self.search.reset_mock()
        self.tick(key, 3600)
        self.search.assert_not_called()
        self.model.assert_called_once()

    def test_edit_during_lookup_cancels_stale_plan_and_resets_cutoff(self):
        self.call("settings", enabled=True, limit=20)
        key = self.watch(keywords="原有芯片、另一词组")

        def change(*_):
            self.call("edit", **key, title=TITLE, keywords="新芯片", searchSources=["longbridge"])
            return "ok", [story(1)]

        self.search.side_effect = change
        edited = self.tick(key)["event"]
        self.assertEqual(edited["searchSources"], ["longbridge"])
        self.search.assert_called_once()
        self.read.assert_not_called()
        self.search.reset_mock()
        self.search.side_effect = None
        self.search.return_value = "ok", [story(2, NOW+600, "longbridge"), story(3, NOW+601, "longbridge")]
        updated = self.tick(key)["event"]
        self.search.assert_called_once_with("longbridge", "新芯片", NOW+1200)
        self.assertEqual([a["id"] for a in updated["articles"]], ["longbridge:3"])
        self.model.assert_called_once()

    def test_archive_in_flight_discards_reply_and_restore_stays_manual(self):
        self.call("settings", enabled=True, limit=20)
        key = self.watch()
        self.hits["futu"] = "ok", [story(1)]

        def archive(*args, **kwargs):
            self.call("archive", **key, archived=True)
            return dict(relevance="high", reason="最新进展")

        self.model.side_effect = archive
        data = self.tick(key)
        event = data["event"]
        self.assertTrue(event["archived"])
        self.assertEqual((event["count"], event["pending"], data["tracking"]["used"]), (0, 0, 1))
        self.call("archive", **key, archived=False)
        self.search.reset_mock()
        self.assertFalse(self.tick(key, 3600)["event"]["auto"])
        self.search.assert_not_called()
