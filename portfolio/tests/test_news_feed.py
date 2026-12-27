"""News provider contracts, scoped caching and grouping. No real keys or network."""

import json
import sqlite3
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_feed as feed


NOW = int(datetime(2026, 12, 27, 3, tzinfo=timezone.utc).timestamp())
LB = "longbridge"
FIN = "finnhub"
TOKENS = {LB: "fixture-for-lb-only", FIN: "fixture-for-fin-only"}


def paper(**overrides):
    return dict(dict(id="101", title="一家公司发布季报", description="经营情况更新",
                     source="示例报", published_at=str(NOW - 100),
                     url="https://example.org/news/101"), **overrides)


def company(**overrides):
    return dict(dict(id=101, headline="Publication of quarterly results", summary="Operating results",
                     source="Example Press", datetime=NOW - 90,
                     url="https://example.org/news/102"), **overrides)


def lb(*items):
    return dict(code=0, data=dict(items=list(items)))


class FeedTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name) / "private" / "cache.sqlite3"
        self.enterContext(patch.object(feed, "_CACHE", self.cache))
        self.clock = self.enterContext(patch.object(feed.time, "time", return_value=NOW))
        self.auth = self.enterContext(patch.object(feed.news_auth, "credential", side_effect=TOKENS.get))
        self.invalidate = self.enterContext(patch.object(feed.news_auth, "invalidate"))
        self.futu = self.enterContext(patch.object(feed.news_futu, "fetch", return_value=[]))
        self.calls = []
        self.replies = {LB: (200, lb(paper())), FIN: (200, [company()])}
        self.enterContext(patch.object(feed, "HTTPSConnection", side_effect=self.connection))

    def connection(self, host, **options):
        provider = {"openapi.longbridge.com": LB, "finnhub.io": FIN}[host]
        status, body = self.replies[provider]
        conn = MagicMock()
        conn.request.side_effect = lambda *args, **kw: self.calls.append((provider, args, kw))
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = status
        response.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
        return conn

    def test_exchange_qualified_routing(self):
        for symbol, expected in (("09888.HK", "9888.HK"), ("00700.HK", "700.HK"),
                                 ("300308.XSHE", "300308.SZ"), ("510300.XSHG", "510300.SH")):
            result = feed.fetch(symbol)
            self.assertEqual(result["symbol"], symbol)
            self.assertEqual(self.calls[-1][1], ("GET", f"/v1/content/{expected}/news"))
            providers = [LB, "futu"] if expected == "300308.SZ" else [LB]
            self.assertEqual([s["provider"] for s in result["sources"]], providers)
        self.futu.assert_called_once_with("300308.SZ", NOW)
        self.assertEqual(len(self.calls), 4)

    def test_invalid_symbol_rejected_before_auth(self):
        for symbol in (None, 123, "600519", "00000.HK", "../A.US", "A.US?token=x", "123456.BJSE",
                       "X..US", "A\n.US", "60051.SZ", "A.US\n", "A" * 30 + ".US"):
            with self.assertRaises(ValueError):
                feed.fetch(symbol)
        self.auth.assert_not_called()
        self.assertFalse(self.calls)

    def test_us_headers_window_and_secret_isolation(self):
        result = feed.fetch("BRK.B.US")
        self.assertEqual([r["id"] for r in result["items"]], ["finnhub:101", "longbridge:101"])
        self.assertEqual(result["updated"], NOW)
        self.assertEqual(len(self.calls), 2)
        for provider, (method, path), kw in self.calls:
            self.assertEqual(method, "GET")
            headers = kw["headers"]
            if provider == LB:
                self.assertEqual(path, "/v1/content/BRK.B.US/news")
                self.assertEqual(headers["Authorization"], "Bearer " + TOKENS[LB])
                self.assertEqual(headers["Accept-Language"], "zh-CN")
                self.assertNotIn("X-Finnhub-Token", headers)
            else:
                self.assertEqual(headers["X-Finnhub-Token"], TOKENS[FIN])
                self.assertNotIn("Authorization", headers)
                self.assertEqual(parse_qs(urlsplit(path).query),
                                 {"symbol": ["BRK.B"], "from": ["2026-12-21"], "to": ["2026-12-27"]})
            self.assertNotIn(TOKENS[provider], path)
            self.assertNotIn(TOKENS[provider], str(result))
            self.assertNotIn(TOKENS[provider].encode(), self.cache.read_bytes())
        self.assertEqual(self.cache.stat().st_mode & 0o077, 0)

    def test_flash_html_and_untrusted_links(self):
        self.replies[LB] = 200, lb(
            paper(title=None, description="<b>数据</b> &amp; 快讯<br>新消息<script>bad()</script>",
                  url="javascript:alert(1)"),
            paper(id="102", title="另一则快讯", description=None, url="https://user@site.example/x"),
            paper(id="103", published_at=NOW + 900), paper(id="104", published_at=NOW * 1000),
            paper(id="105", title="<br>", description="  "), None)
        rows = feed.fetch("600519.SH")["items"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "数据 & 快讯 新消息")
        self.assertEqual(rows[0]["time"], NOW - 100)
        self.assertEqual(rows[1]["summary"], "")
        self.assertEqual([r["url"] for r in rows], ["", ""])

    def test_duplicate_id_url_and_headline_keep_distinct_links(self):
        self.replies[LB] = 200, lb(
            paper(title="Company Results"), paper(title="Company Results"),
            paper(id="103", title="Updated title"),
            paper(id="104", title="Company Results", published_at=NOW - 90000, url="https://example.org/old"))
        self.replies[FIN] = 200, [company(headline="COMPANY    RESULTS")]
        rows = feed.fetch("XYZ.US")["items"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], "finnhub:101")
        self.assertEqual(len(rows[0]["related"]), 1)
        self.assertEqual(rows[0]["related"][0]["url"], paper()["url"])
        self.assertNotIn("related", rows[0]["related"][0])
        self.assertEqual(rows[1]["id"], "longbridge:104")

    def test_ttl_manual_refresh_partial_failure_and_expiration(self):
        feed.fetch("XYZ.US")
        self.clock.return_value = NOW + 599
        feed.fetch("XYZ.US")
        self.assertEqual(len(self.calls), 2)
        self.replies[FIN] = 429, {}
        result = feed.fetch("XYZ.US", refresh=True)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(result["sources"][0]["updated"], NOW + 599)
        self.assertEqual(result["sources"][1],
                         dict(provider=FIN, state="limited", updated=NOW, stale=True, count=1))
        self.clock.return_value = NOW + 600
        feed.fetch("XYZ.US")
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.calls[-1][0], FIN)
        self.clock.return_value = NOW + 86400
        result = feed.fetch("XYZ.US")
        self.assertFalse(result["sources"][1]["stale"])
        self.assertIsNone(result["sources"][1]["updated"])
        self.assertEqual(len(result["items"]), 1)

    def test_bad_responses_never_erase_good_snapshot_or_leak_error(self):
        feed.fetch("00700.HK")
        for status, body, state in (
                (401, {"error": TOKENS[LB]}, "expired"), (403, {}, "forbidden"),
                (302, {}, "error"), (200, {"code": 99}, "error"), (200, b"<html>", "error"),
                (200, lb(paper(published_at="bad")), "error"), (200, lb(paper(title=TOKENS[LB])), "error")):
            self.replies[LB] = status, body
            result = feed.fetch("00700.HK", refresh=True)
            self.assertEqual(result["sources"][0]["state"], state)
            self.assertTrue(result["sources"][0]["stale"])
            self.assertEqual(result["items"][0]["title"], paper()["title"])
            self.assertNotIn(TOKENS[LB], str(result))
        self.invalidate.assert_called_once_with(LB, TOKENS[LB])
        self.replies[LB] = 200, lb()
        result = feed.fetch("00700.HK", refresh=True)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["sources"][0]["state"], "ok")

    def test_disconnect_does_not_mask_missing_credentials(self):
        feed.fetch("QQQ.US")
        self.auth.side_effect = lambda provider: "" if provider == LB else TOKENS[FIN]
        result = feed.fetch("QQQ.US")
        self.assertEqual(result["sources"][0]["state"], "missing")
        self.assertEqual([r["provider"] for r in result["items"]], [FIN])
        self.assertEqual(len(self.calls), 2)

    def test_auth_refresh_error_preserves_stale_cache_only(self):
        feed.fetch("09888.HK")
        self.clock.return_value = NOW + 20
        self.auth.side_effect = feed.news_auth.AuthError("Token refresh failed", "expired")
        result = feed.fetch("09888.HK")
        self.assertEqual(result["sources"], [
            dict(provider=LB, count=1, stale=True, state="expired", updated=NOW)
        ])
        self.assertNotIn("Token refresh failed", str(result))
        self.assertEqual(len(self.calls), 1)

    def test_unwritable_cache_does_not_disable_live_data(self):
        self.cache.mkdir(parents=True)
        rows = feed.fetch("XYZ.US")["items"]
        self.assertEqual([r["provider"] for r in rows], [FIN, LB])

    def test_snapshot_bound_and_offline_failure(self):
        with patch.object(feed, "_LIMIT", 2):
            for symbol in ("00001.HK", "00002.HK", "00003.HK"):
                feed.fetch(symbol)
        with closing(sqlite3.connect(self.cache)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 2)
        with patch.object(feed, "_read", side_effect=TimeoutError):
            self.assertFalse(feed.fetch("00001.HK")["items"])
            self.assertTrue(feed.fetch("00003.HK", refresh=True)["sources"][0]["stale"])

    def test_parallel_refresh_coalesced(self):
        both_waiting = threading.Barrier(2, timeout=3)
        def status():
            both_waiting.wait()
            return dict(provider=LB, count=0, updated=NOW, state="ok", stale=False), []

        with patch.object(feed._POOL, "submit") as submit, ThreadPoolExecutor(max_workers=2) as clients:
            submit.return_value.result.side_effect = status
            first = clients.submit(feed.fetch, "00700.HK", refresh=True)
            second = clients.submit(feed.fetch, "700.HK", refresh=True)
            self.assertEqual(first.result()["sources"], second.result()["sources"])
            submit.assert_called_once()
        self.assertFalse(feed._INFLIGHT)
