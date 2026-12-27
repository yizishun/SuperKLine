"""Local event timelines with synthetic news snapshots and no credentials."""

import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_events as events
import news_feed as feed


NOW = 1798000000
STOCK = "000001.XSHE"


def paper(key, title, age=60, **extra):
    return dict(dict(id=key, provider=key.split(":")[0], time=NOW - age, title=title,
                     publisher="示例报", summary="报道摘要", url="https://example.org/news"), **extra)


class EventTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name) / "private"
        self.enterContext(patch.object(events, "DATABASE", root / "events.sqlite3"))
        self.enterContext(patch.object(feed, "_CACHE", root / "cache.sqlite3"))
        self.clock = self.enterContext(patch.object(events.time, "time", return_value=NOW))
        self.enterContext(patch.object(feed, "fetch", side_effect=AssertionError("no requests")))
        self.enterContext(patch.object(feed.news_auth, "credential", side_effect=AssertionError("no keys")))

    def cache(self, symbol, *items):
        for provider in {i["provider"] for i in items}:
            feed._cache(provider, feed._listing(symbol), NOW, [i for i in items if i["provider"] == provider])

    def event(self, op, **args):
        result = events.handle(dict(op=op, **args))
        self.assertTrue(result["ok"], result)
        return result["event"]

    def error(self, expected, op, **args):
        self.assertEqual(events.handle(dict(op=op, **args)), dict(ok=False, error=expected))

    def test_snapshot_survives_cache_eviction_and_keeps_only_public_fields(self):
        first = paper("longbridge:1", "首次公告", 120)
        latest = paper("futu:2", "后续报道")
        self.cache(STOCK, dict(first, body="private-body", ai="private-answer", _revision="private-data"),
                   dict(latest, url="javascript:fake"))
        item = self.event("create", symbol=STOCK, name="示例公司", title="  新产品  ",
                          articles=["futu:2", "longbridge:1", "futu:2"])
        self.assertRegex(item["id"], r"^[0-9a-f]{32}$")
        first.update(auto=False, reason="", unread=False)
        self.assertEqual(item["articles"], [first, dict(latest, url="", auto=False, reason="", unread=False)])
        self.assertNotIn(b"private-", events.DATABASE.read_bytes())
        feed._CACHE.unlink()
        self.clock.return_value += 90000
        self.assertEqual(item, self.event("get", id=item["id"]))
        self.assertEqual(item, self.event("link", id=item["id"], symbol=STOCK, articles=["futu:2"]))
        summary = dict(id=item["id"], symbol=STOCK, name="示例公司", title="新产品", note="", keywords="",
                       count=2, first=NOW - 120, last=NOW - 60, latestTitle="后续报道", archived=False,
                       created=NOW, updated=NOW, auto=False, unread=0, pending=0)
        self.assertEqual(events.handle(dict(op="list"))["events"], [summary])
        result = self.event("unlink", id=item["id"], symbol=STOCK, articles=["futu:2"])
        self.assertEqual((result["articles"], result["latestTitle"], result["updated"]),
                         ([first], first["title"], NOW + 90000))
        self.assertEqual(events.DATABASE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(events.DATABASE.parent.stat().st_mode & 0o777, 0o700)

    def test_listing_isolation_and_atomic_batches(self):
        self.cache("700.HK", paper("longbridge:1", "港股"))
        self.cache("TEST.US", paper("longbridge:1", "美股"), paper("finnhub:2", "美股第二篇"))
        self.error("stale", "create", symbol="00700.HK", title="发布会", articles=["longbridge:1", "finnhub:2"])
        self.assertEqual(events.handle(dict(op="list"))["events"], [])
        hk = self.event("create", symbol="700.HK", title="发布会")
        self.assertEqual((hk["symbol"], hk["count"], hk["latestTitle"]), ("00700.HK", 0, ""))
        self.assertIsNone(hk["first"])
        self.assertIsNone(hk["last"])
        us = self.event("create", symbol="TEST.US", title="发布会", articles=["longbridge:1", "finnhub:2"])
        self.assertEqual(us["latestTitle"], us["articles"][-1]["title"])
        self.assertEqual(us["latestTitle"], "美股")
        self.error("stale", "link", id=hk["id"], symbol="700.HK", articles=["longbridge:1", "finnhub:2"])
        self.assertEqual(self.event("get", id=hk["id"]), hk)
        for op in ("link", "unlink"):
            self.error("invalid", op, id=us["id"], symbol="700.HK", articles=["longbridge:1"])
        hk = self.event("link", id=hk["id"], symbol="00700.HK", articles=["longbridge:1"])
        self.assertEqual(hk["articles"][0]["title"], "港股")
        self.assertEqual(self.event("get", id=us["id"]), us)
        self.assertEqual(len(events.handle(dict(op="list"))["events"]), 2)
        self.assertEqual([e["id"] for e in events.handle(dict(op="list", symbol="700.HK"))["events"]], [hk["id"]])

    def test_edit_archive_restore_and_conflicts(self):
        first = self.event("create", symbol="600000.SH", title="新品   Ａ")
        second = self.event("create", symbol="600000.XSHG", title="新品 B")
        self.assertEqual(first["symbol"], "600000.XSHG")
        self.error("duplicate", "edit", id=second["id"], title="新品 a")
        self.error("invalid", "archive", id=first["id"], archived=1)
        self.clock.return_value += 30
        item = self.event("archive", id=first["id"], archived=True)
        self.assertIs(item["archived"], True)
        self.assertEqual(events.handle(dict(op="list"))["events"][0]["id"], first["id"])
        self.error("duplicate", "create", symbol="600000.SH", title="新品 a")
        self.error("archived", "edit", id=first["id"], title="改名")
        for op in ("link", "unlink"):
            self.error("archived", op, id=first["id"], symbol="600000.SH", articles=["longbridge:1"])
        self.event("archive", id=first["id"], archived=False)
        item = self.event("edit", id=first["id"], title="改名", note="销量？", keywords="产品,销量")
        self.assertIs(item["archived"], False)
        self.assertEqual((item["title"], item["note"], item["keywords"]), ("改名", "销量？", "产品,销量"))

    def test_duplicate_creation_from_multiple_tabs(self):
        args = dict(op="create", symbol=STOCK, title="同名")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(events.handle, [args] * 4))
        self.assertCountEqual([r.get("error") for r in results], [None] + ["duplicate"] * 3)

    def test_untrusted_requests(self):
        for bad in (None, [], {}, dict(op="unsupported")):
            self.assertEqual(events.handle(bad), dict(ok=False, error="invalid"))
        for fields in (dict(symbol="000001"), dict(title="  "), dict(title=1), dict(note=False),
                       dict(articles="longbridge:1"), dict(articles=[dict(id="futu:1")]),
                       dict(articles=["bad:1"])):
            self.error("invalid", "create", **dict(dict(symbol=STOCK, title="示例"), **fields))
        for fields in (dict(title="a" * 121), dict(name="a" * 241), dict(note="a" * 2001),
                       dict(keywords="a" * 241), dict(articles=["futu:1"] * 1001)):
            self.error("limit", "create", **dict(dict(symbol=STOCK, title="示例"), **fields))
        self.error("invalid", "get", id="bad")
        self.error("not_found", "get", id="0" * 32)
        self.assertEqual(events.handle(dict(op="list"))["events"], [])

    def test_storage_failure_is_redacted(self):
        events.DATABASE.mkdir(parents=True)
        self.error("storage", "list")
