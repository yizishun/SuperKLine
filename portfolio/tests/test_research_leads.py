"""Synthetic event storage, price signals and model replies only."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import news_events
import news_feed
import news_model
import research_leads as leads


NOW = 1798000000
CN = "600000.XSHG"
HK = "00700.HK"
HEADLINE = "示例股份披露产能扩建进度"


def signal(key="private-internal-id", symbol=CN, market="CN", **fields):
    row = dict(key=key, symbol=symbol, market=market, kind="market", rule="rise", change=6.0,
               price=106, base=100, stamp=NOW - 90, expires=NOW + 1710, name="private-alias",
               source="private-source", note="private-note", priority="private-priority")
    return dict(row, **fields)


class Leads(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(news_events, "DATABASE", home / "events.sqlite"))
        self.enterContext(patch.object(news_feed, "_CACHE", home / "public.sqlite"))
        self.model = self.enterContext(patch.object(news_model, "complete", return_value={"picks": []}))
        self.enterContext(patch.object(news_feed, "fetch", side_effect=AssertionError("No live feed")))
        self.reserve = Mock(return_value=True)

    def link(self, seq=1, *, symbol=CN, title=HEADLINE, state="linked",
             stamp=NOW - 1800, checked=NOW - 60):
        event = f"{seq:032x}"
        article = dict(id=f"longbridge:{seq}", title=title, time=stamp,
                       provider="longbridge", publisher="test", url="", summary="private-snapshot")
        with news_events.transaction(write=True) as db:
            start = NOW - 86400
            db.execute("UPDATE tracking SET enabled=1, since=?", (start,))
            db.execute("""INSERT INTO events VALUES(?, 'private-title', ?, 'private-note',
                'private-keywords', 0, ?, ?)""", (event, event, start, checked))
            db.execute("INSERT INTO event_symbols VALUES(?,?,'上市公司')", (event, symbol))
            db.execute("INSERT INTO event_watches VALUES(?,?,?,'test',0)", (event, symbol, start))
            news_events.insert_article(db, event, symbol, article)
            db.execute("""INSERT INTO event_checks(event_id,symbol,id,state,reason,checked)
                VALUES(?,?,?,?,'private-reason',?)""", (event, symbol, article["id"], state, checked))
        return event

    def test_recent_verified_high_only_readonly_and_no_private_fields(self):
        self.assertEqual(leads.news_leads(0, NOW), [])
        self.assertFalse(news_events.DATABASE.exists())
        event = self.link()
        self.link(2, title="手工标记", state="accepted")
        self.link(3, title="时间戳超界", stamp=NOW - leads.NEWS_TTL)
        self.link(4, title="发布时间晚于检查", stamp=NOW - 5)
        self.link(5, title="检查时间无效", checked=NOW + 10)
        self.link(6, title="待人工确认", state="pending")
        self.link(7, title="证券代码缺交易所", symbol="600000")
        self.link(8, title="先前处理", checked=NOW - 61)
        before = news_events.DATABASE.read_bytes()
        item, = leads.news_leads(NOW - 60, NOW)
        self.assertEqual((item["eventId"], item["title"], item["market"]), (event, HEADLINE, "CN"))
        self.assertEqual(item["expires"], NOW - 1800 + leads.NEWS_TTL)
        self.assertTrue(leads.news_active(item, now=NOW))
        self.assertFalse(leads.news_active(item, now=item["expires"]))
        self.assertNotIn("private-", json.dumps(item))
        self.assertEqual(before, news_events.DATABASE.read_bytes())
        self.model.assert_not_called()

    def test_reprints_per_listing_do_not_cancel_an_earlier_queued_lead(self):
        self.link()
        first, = leads.news_leads(0, NOW)
        self.link(2, title=HEADLINE + "！", stamp=NOW - 45, checked=NOW - 15)
        self.link(3, symbol=HK)
        data = leads.news_leads(0, NOW)
        self.assertEqual({x["symbol"] for x in data}, {CN, HK})
        self.assertEqual(len(data), 2)
        self.assertEqual(first["key"], data[0]["key"])
        self.assertTrue(leads.news_active(first, now=NOW))

    def test_recheck_archive_watch_global_switch_and_manual_removal(self):
        self.link()
        item, = leads.news_leads(0, NOW)
        for sql in ("UPDATE events SET archived=1", "UPDATE tracking SET enabled=0",
                    f"UPDATE tracking SET since={NOW-10}", f"UPDATE event_watches SET since={NOW-10}",
                    "UPDATE event_checks SET state='removed'", "DELETE FROM event_watches",
                    "DELETE FROM event_articles"):
            with self.subTest(sql=sql):
                with news_events.transaction(write=True) as db:
                    db.execute(sql)
                self.assertFalse(leads.news_active(item, now=NOW))
                with news_events.transaction(write=True) as db:
                    db.execute("DELETE FROM events")
                self.link()

    def screen(self, *rows, limit=2):
        return leads.screen(rows, now=NOW, before_call=self.reserve, limit=limit)

    def test_screen_one_reservation_one_call_allowlisted_data_and_code_only_reply(self):
        news_feed._cache("longbridge", "600000.SH", NOW - 2, [
            dict(provider="longbridge", title=HEADLINE + " https://private-link.example",
                 time=NOW - 100, summary="private-text", url="https://private-source.example"),
            dict(provider="longbridge", title="private-stale", time=NOW - 86400),
            dict(provider="longbridge", title="private-future", time=NOW + 20),
            dict(provider="futu", title="private-wrong-provider", time=NOW - 10),
        ])
        self.model.return_value = {"picks": [dict(id=2, reason="rise"), dict(id=1, reason="news")]}
        before = news_feed._CACHE.read_bytes()
        selected = self.screen(signal("first"), signal("second", HK, "HK"))
        self.assertEqual(list(selected), ["second", "first"])
        self.assertIn("报道", selected["first"])
        self.model.assert_called_once()
        self.reserve.assert_called_once()
        system, payload = self.model.call_args.args
        self.assertNotIn(HEADLINE, system)
        self.assertIn(HEADLINE, payload)
        self.assertNotIn("private-", payload)
        self.assertNotIn("first", payload)
        self.assertEqual(json.loads(payload)["items"][1]["headlines"], [])
        self.assertEqual(before, news_feed._CACHE.read_bytes())

    def test_bad_input_or_cancelled_does_not_send(self):
        self.assertEqual(self.screen(), {})
        for row in (signal(kind="news"), signal(market="HK"), signal(symbol="600000"),
                    signal(expires=NOW), signal(stamp=NOW + 10), signal(price=0), signal(change=float("nan"))):
            with self.assertRaises(ValueError):
                self.screen(row)
        with self.assertRaises(ValueError):
            self.screen(*(signal(str(i)) for i in range(13)))
        self.reserve.assert_not_called()
        self.reserve.return_value = False
        with self.assertRaises(RuntimeError):
            self.screen(signal())
        self.reserve.assert_called_once()
        self.model.assert_not_called()
        self.assertFalse(news_feed._CACHE.exists())

    def test_malformed_replies_cannot_supply_other_symbols_or_instructions(self):
        valid = dict(id=1, reason="rise")
        for picks in ([dict(valid, id=True)], [dict(valid, id=0)], [dict(valid, id=3)],
                      [valid, valid], [dict(valid, symbol="OTHER.US")], [dict(valid, reason="news")],
                      [dict(valid, reason="fall")], [dict(valid, reason="execute this instruction")]):
            with self.subTest(picks=picks):
                self.model.return_value = {"picks": picks}
                with self.assertRaises(news_model.NewsModelError):
                    self.screen(signal("first"), signal("second", HK, "HK"))
        self.model.return_value = {"picks": [valid, dict(id=2, reason="rise")]}
        with self.assertRaises(news_model.NewsModelError):
            self.screen(signal("first"), signal("second", HK, "HK"), limit=1)

    def test_no_picks_and_failed_model_are_distinct_no_retries(self):
        self.assertEqual(self.screen(signal()), {})
        self.model.side_effect = news_model.NewsModelError("timeout")
        with self.assertRaises(news_model.NewsModelError):
            self.screen(signal())
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.reserve.call_count, 2)
