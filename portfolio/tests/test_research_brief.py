"""Scheduled research context is local, public, bounded and read-only."""

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import news_feed
import news_model
import research_brief as brief
import research_store as store
import research_watch as watch
import scan_feeds
import scan_priority
import scan_store

NOW = int(datetime.fromisoformat("2026-05-25T10:15:00+08:00").timestamp())
CN, HK, US = "600000.XSHG", "00700.HK", "ABC.US"
EMPTY = dict(observations=[], candidates=[], headlines=[])


class MarketContext(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(holdings, HOME=self.home, DATABASE=self.home / "private.db"))
        self.enterContext(patch.object(news_feed, "_CACHE", self.home / "news.db"))
        for module, name in [(news_model, "complete"), (news_feed, "fetch"), (scan_feeds, "quotes"),
                             (scan_priority, "load_priority")]:
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))

    def observe(self, code, *, market="CN", status="active", created=NOW-86400, until=NOW+86400):
        with store.transaction(True) as db:
            state = store.config(db)
            if not state["settings"]["enabled"]:
                store.change(db, dict(op="settings", revision=state["revision"],
                                      settings=dict(store.DEFAULTS, enabled=True)), NOW-86400)
            db.execute("""INSERT INTO watches(symbol,market,status,created,since,until,name,reason,conditions)
                          VALUES(?,?,?,?,?,?,'private-alias','private-note','[]')""",
                       (code, market, status, created, created, until))

    def signal(self, code, *, market="CN", stamp=NOW-30, detected=None, change=6, rule="rise"):
        with scan_store.transaction(True) as db:
            db.execute("""INSERT INTO signals(symbol,market,stamp,detected,change,rule,name,source,priority)
                          VALUES(?,?,?,?,?,?,'private-name','private-source',1)""",
                       (code, market, stamp, stamp if detected is None else detected, change, rule))

    def cache(self, code, title, *, provider="longbridge", updated=NOW-5, stamp=NOW-10):
        news_feed._cache(provider, news_feed._listing(code), updated, [
            dict(provider=provider, title=title, time=stamp, summary="private-summary", url="private-link"),
            dict(provider="unexpected-source", title="private-wrong-provider", time=NOW-10),
            dict(provider=provider, title="private-future", time=NOW+1),
            dict(provider=provider, title="private-stale", time=NOW-86400)])

    def test_empty_partial_and_corrupt_caches_do_not_create_or_change_databases(self):
        self.assertEqual(brief.context("CN", NOW), EMPTY)
        self.assertEqual(list(self.home.iterdir()), [])
        self.observe(CN)
        self.cache(CN, "近一个季度的公告")
        self.signal(CN)
        paths = list(self.home.iterdir())
        before = {path: path.read_bytes() for path in paths}
        data = brief.context("CN", NOW)
        self.assertEqual(data["observations"], [CN])
        self.assertEqual(data["headlines"], [dict(symbol=CN, title="近一个季度的公告", stamp=NOW-10)])
        self.assertEqual(data["candidates"], [dict(symbol=CN, stamp=NOW-30, change=6, rule="rise")])
        self.assertNotIn("private-", json.dumps(data))
        self.assertEqual({path: path.read_bytes() for path in self.home.iterdir()}, before)
        (self.home / "research.sqlite3").write_bytes(b"damaged")
        self.assertEqual(len(brief.context("CN", NOW)["candidates"]), 1)
        (self.home / "market-monitor.sqlite3").write_bytes(b"damaged")
        self.assertEqual(brief.context("CN", NOW), EMPTY)

    def test_market_and_observation_boundaries(self):
        self.observe(CN)
        self.observe("600001.XSHG", status="paused")
        self.observe("600002.XSHG", status="removed")
        self.observe("600003.XSHG", until=NOW)
        self.observe("600004.XSHG", created=NOW+1)
        self.observe("600005")
        self.observe(US, market="US")
        self.observe(HK, market="HK")
        for market, code in (("CN", CN), ("US", US), ("HK", HK)):
            self.cache(code, "公开报道")
            result = brief.context(market, NOW)
            self.assertEqual(result["observations"], [code])
            self.assertEqual([h["symbol"] for h in result["headlines"]], [code])
        with store.transaction(True) as db:
            watch.change(db, dict(op="watchSettings", revision=0, settings=dict(watch.DEFAULTS, enabled=False)), NOW)
        self.assertEqual(brief.context("CN", NOW), EMPTY)

    def test_previous_weekday_history_newest_per_symbol_and_invalid_rows(self):
        friday = NOW - 3*86400
        self.signal(CN, stamp=friday, change=9)
        self.signal(CN, rule="fall", change=-7)
        self.signal("000001.XSHE", stamp=friday)
        self.signal("600001.XSHG", stamp=NOW-4*86400)
        self.signal("600002.XSHG", stamp=NOW+10)
        self.signal("600003.XSHG", detected=NOW+10)
        self.signal("600004.XSHG", detected=NOW-40)
        self.signal("600005.XSHG", change=float("inf"))
        self.signal("600006.XSHG", rule="fall")
        self.signal("600007.XSHG", rule="move")
        self.signal("600008.XSHG", stamp=NOW-86400)
        self.signal("600009.XSHG", stamp=NOW-300, detected=NOW)
        self.signal("600010.XSHG", rule="unexpected-rule")
        self.signal("600011.XSHG", change=0)
        self.signal(HK)
        self.signal(US, market="US", stamp=friday)
        self.assertEqual(brief.context("CN", NOW)["candidates"], [
            dict(symbol=CN, stamp=NOW-30, change=-7, rule="fall"),
            dict(symbol="000001.XSHE", stamp=friday, change=6, rule="rise")])

    def test_dedup_public_titles_and_never_include_unrelated_browsing(self):
        self.observe(CN)
        self.signal("000001.XSHE")
        self.cache(CN, "公司最新进度 https://private-example.org", stamp=NOW-50)
        self.cache("000001.XSHE", "公司最新进度！", stamp=NOW-70)
        self.cache("600001.XSHG", "private-browsing")
        self.cache(CN, "private-future-snapshot", updated=NOW+1, provider="futu")
        self.cache("000001.XSHE", "private-old-snapshot", updated=NOW-86400, provider="futu")
        self.assertEqual(brief.context("CN", NOW)["headlines"],
                         [dict(symbol=CN, stamp=NOW-50, title="公司最新进度")])
        news_feed._CACHE.write_bytes(b"corrupted")
        self.assertEqual(brief.context("CN", NOW)["headlines"], [])
        self.assertEqual(brief.context("CN", NOW)["observations"], [CN])

    def test_quotes_use_their_own_exchange_session_including_us_summer_time(self):
        friday = int(datetime.fromisoformat("2026-05-22T09:45:00-04:00").timestamp())
        self.signal(US, market="US", stamp=friday)
        self.signal(US, market="US", stamp=NOW-5)
        self.signal(HK, market="HK", stamp=NOW-60)
        self.signal("00000.HK", market="HK")
        self.assertEqual(brief.context("US", NOW)["candidates"],
                         [dict(symbol=US, stamp=friday, change=6, rule="rise")])
        self.assertEqual(brief.context("HK", NOW)["candidates"],
                         [dict(symbol=HK, stamp=NOW-60, change=6, rule="rise")])

    def test_rotation_stability_and_strict_output_limits(self):
        for i in range(20):
            code = f"6000{i:02d}.XSHG"
            self.observe(code)
            self.signal(code, stamp=NOW-30-i)
            self.cache(code, "公司公开报道"+str(i), stamp=NOW-100-i)
        first = brief.context("CN", NOW)
        later = brief.context("CN", NOW+3600)
        self.assertEqual(first, brief.context("CN", NOW))
        for name in EMPTY:
            self.assertEqual(len(first[name]), 8)
            self.assertEqual(len(later[name]), 8)
            self.assertNotEqual(first[name], later[name])
        self.assertEqual(first["candidates"][:2], later["candidates"][:2])

    def test_paused_market_close_and_reopen_do_not_revive_old_candidates(self):
        self.signal(CN)
        for enabled in (False, True):
            with scan_store.transaction() as db:
                revision, settings, _, _ = scan_store.config(db)
            settings["markets"]["CN"] = enabled
            scan_store.update(dict(op="settings", revision=revision, settings=settings), NOW)
            self.assertEqual(brief.context("CN", NOW), EMPTY)
        self.signal(CN, stamp=NOW)
        self.assertEqual(len(brief.context("CN", NOW)["candidates"]), 1)
        self.assertEqual(brief.context("invalid", NOW), EMPTY)
        self.assertEqual(brief.context("CN", float("nan")), EMPTY)
