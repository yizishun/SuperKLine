"""Read-only portfolio news queries with synthetic providers and temporary databases."""

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_article
import news_events
import news_feed
import news_model
import readonly_news as query


NOW = 1798000000
SYMBOL = "600000.XSHG"


def card(key, delta=30, **attrs):
    return dict(dict(id=key, provider=key.split(":")[0], time=NOW-delta, title="示例企业公布新产品",
                     publisher="测试报", summary="示例摘要", url="https://example.org/report"), **attrs)


class NewsQueries(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(news_events, "DATABASE", root / "events.sqlite3"))
        self.enterContext(patch.object(news_feed, "_CACHE", root / "news.sqlite3"))
        self.enterContext(patch.object(query.time, "time", return_value=NOW))
        for module, method in ((news_feed.news_auth, "credential"), (news_feed.news_futu, "fetch"),
                               (news_model, "complete"), (news_article.news_http, "download")):
            self.enterContext(patch.object(module, method, side_effect=AssertionError("unexpected access")))

    def fixtures(self):
        row1 = card("longbridge:88", ai="private", note="private")
        row2 = card("futu:13", 50, _issuer="private", _revision="private")
        row3 = card("futu:15", 60, title="独立报道", url="https://example.org/a", _revision="private")
        self.sources = {"longbridge": [row1], "futu": [row2, row3]}
        for provider, rows in self.sources.items():
            news_feed._cache(provider, "600000.SH", NOW - 20, rows)

        def source(provider, listing, refresh):
            self.assertEqual(listing, "600000.SH")
            self.assertFalse(refresh)
            rows = self.sources[provider]
            return dict(provider=provider, state="ok", count=len(rows), updated=NOW-20, stale=False,
                        settings="private"), rows

        self.enterContext(patch.object(news_feed, "_source", side_effect=source))

    def test_reading_feed_and_body_without_model_or_private_fields(self):
        self.fixtures()
        with patch.object(news_model, "MODEL", ""):
            result = query.feed("600000.SH", limit=1)
            self.assertTrue(result["ok"])
            self.assertEqual((result["total"], len(result["items"])), (2, 1))
            self.assertNotIn("private", json.dumps(result))
            self.assertEqual(result["sources"][0]["ageSeconds"], 20)
            main = result["items"][0]
            self.assertRegex(main["ref"], r"^[0-9a-f]{64}$")
            ref = main["related"][0]["ref"]
            self.assertNotEqual(ref, main["ref"])
            body = "原始正文" * 1200
            with patch.object(news_article, "read", return_value=(body, "example.org")) as reader:
                item = query.article(SYMBOL, ref)
                reader.assert_called_once_with(self.sources["futu"][0])
            self.assertEqual((item["body"], item["host"], item["verifiedAt"]), (body, "example.org", NOW))
            self.assertEqual((item["id"], item["ref"]), ("futu:13", ref))
            self.assertNotIn("private", json.dumps(item))
            self.assertNotIn(body.encode(), news_feed._CACHE.read_bytes())

    def test_bad_link_stale_edition_and_other_listing_are_not_read(self):
        self.fixtures()
        ref = query.feed(SYMBOL)["items"][0]["related"][0]["ref"]
        news_feed._cache("futu", "600001.SH", NOW, self.sources["futu"])
        with patch.object(news_article, "read", side_effect=AssertionError("must not read")):
            for invalid in (None, "https://example.org/", "longbridge:1", [], "0"*65):
                self.assertEqual(query.article(SYMBOL, invalid)["error"], "invalid_ref")
            self.assertEqual(query.article("600001.SH", ref)["error"], "stale")
            news_feed._cache("futu", "600000.SH", NOW, [dict(self.sources["futu"][0], _revision="changed")])
            self.assertEqual(query.article(SYMBOL, ref)["error"], "stale")

    def test_failure_does_not_return_summary_as_body_or_leak_exception(self):
        self.fixtures()
        ref = query.feed(SYMBOL)["items"][0]["ref"]
        for reason in ("incomplete", "mismatch", "restricted", "private"):
            with patch.object(news_article, "read", side_effect=news_article.ArticleError(reason)):
                response = query.article(SYMBOL, ref)
                self.assertFalse(response["ok"])
                self.assertNotIn("body", response)
                self.assertNotIn("private", json.dumps(response))

    def test_unavailable_sources_do_not_imply_no_news(self):
        source = dict(provider="longbridge", state="expired", count=0, updated=None, stale=False)
        data = dict(sources=[source], updated=None, items=[])
        with patch.object(news_feed, "fetch", return_value=data):
            self.assertEqual(query.feed(SYMBOL)["error"], "news_unavailable")
            source["state"] = "ok"
            self.assertTrue(query.feed(SYMBOL)["ok"])

    def test_empty_or_invalid_event_request_does_not_create_storage(self):
        self.assertEqual(query.events(), dict(ok=True, events=[], total=0))
        self.assertEqual(query.events(event_id="0"*32)["error"], "not_found")
        self.assertEqual(query.events(event_id="bad")["error"], "invalid_event")
        self.assertFalse(query.events(symbol="ANY")["ok"])
        for invalid in (True, 0, -1, 101, "5", None):
            self.assertFalse(query.events(limit=invalid)["ok"])
            self.assertFalse(query.feed(SYMBOL, limit=invalid)["ok"])
        self.assertFalse(news_events.DATABASE.exists())

    def test_list_and_timeline_only_include_public_snapshots_and_never_mark_as_read(self):
        with news_events.transaction(write=True) as db:
            event_id = "a"*32
            db.execute("INSERT INTO events VALUES(?, '产品进展', 'test', 'private', 'private', 0, ?, ?)",
                       (event_id, NOW-60, NOW))
            db.execute("INSERT INTO event_symbols VALUES(?, ?, '测试股')", (event_id, SYMBOL))
            for i in range(3):
                news_events.insert_article(db, event_id, SYMBOL, card(f"longbridge:{i}", delta=i+1))
            db.execute("INSERT INTO event_checks VALUES(?, ?, 'longbridge:0', 'linked', 'private', NULL, 1, ?)",
                       (event_id, SYMBOL, NOW))
            db.execute("INSERT INTO event_checks VALUES(?, ?, 'longbridge:9', 'pending', 'private', 'private', 0, ?)",
                       (event_id, SYMBOL, NOW))
        before = news_events.DATABASE.read_bytes()
        with patch.object(news_events, "transaction", side_effect=AssertionError("no migrations")):
            listing = query.events(symbol="600000.SH")
            self.assertEqual((listing["total"], listing["events"][0]["id"]), (1, event_id))
            self.assertEqual(query.events("600001.SH")["total"], 0)
            self.assertEqual(query.events("600001.SH", event_id)["error"], "not_found")
            detail = query.events(event_id=event_id, limit=2)
            self.assertEqual(detail["event"]["count"], 3)
            self.assertEqual([a["id"] for a in detail["event"]["articles"]], ["longbridge:1", "longbridge:0"])
            self.assertNotIn("private", json.dumps([listing, detail]))
        self.assertEqual(before, news_events.DATABASE.read_bytes())
        with closing(sqlite3.connect(news_events.DATABASE)) as db:
            self.assertEqual(db.execute("SELECT sum(unread) FROM event_checks").fetchone()[0], 1)
