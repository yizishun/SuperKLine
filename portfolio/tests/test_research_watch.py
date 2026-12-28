"""Exercise the private watch loop with a virtual clock and public, synthetic inputs."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import research_conditions as rules
import research_store as store
import research_watch as watch
import research_worker as worker
import scan_store

CN, OTHER, THIRD = "600000.XSHG", "000001.XSHE", "600001.XSHG"
NOW = int(datetime.fromisoformat("2026-06-01T10:00:00+08:00").timestamp())


def condition(kind, value=0, upper=0):
    return dict(kind=kind, value=value, upper=upper, text="", keywords=[])


def plan(code=CN, action="watch", *conditions, days=0):
    return dict(symbol=code, name="样例证券", action=action, reason="等待公开证据", days=days,
                conditions=list(conditions) or ([] if action=="stop" else [condition("time", 1)]))


class WatchLoop(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(holdings, "HOME", self.home))
        self.stop = threading.Event()
        self.ts = NOW
        self.clock = self.enterContext(patch.object(rules.time, "time", side_effect=lambda:self.ts))
        self.enterContext(patch.multiple(worker, _EVENTS={k:threading.Event() for k in worker._EVENTS},
                                         _CANCEL=threading.Event()))
        self.model = self.enterContext(patch.object(worker.codex, "run", side_effect=self.run_model))
        self.quotes = self.enterContext(patch.object(rules.scan_feeds, "quotes", return_value={}))
        self.volumes = self.enterContext(patch.object(rules, "_volume", return_value=None))
        self.output = []
        self.during = None
        with store.transaction(True) as db:
            store.change(db, dict(op="settings", revision=0, settings=dict(store.DEFAULTS, enabled=True)), self.ts)
        self.market()

    def run_model(self, task, *, stop, on_started):
        on_started()
        if self.during:
            self.during()
        return dict(summary="公开研究结论", conclusion="watch", analysis="研究内容", risks="待验证",
                    followUp="核实", sources=[], plans=self.output)

    def market(self, enabled=True, cn=True):
        with scan_store.transaction() as db:
            revision, settings, _, _ = scan_store.config(db)
        settings.update(enabled=enabled, markets=dict(CN=cn, HK=False, US=False))
        scan_store.update(dict(op="settings", revision=revision, settings=settings), self.ts)
        worker.markets_changed()

    def config(self, **params):
        with store.transaction(True) as db:
            state = watch.config(db)
            watch.change(db, dict(op="watchSettings", revision=state["revision"],
                                  settings=dict(state["settings"], **params)), self.ts)

    def action(self, op, row=None):
        row = row or watch.snapshot()["items"][0]
        with store.transaction(True) as db:
            watch.change(db, dict(op="watchAction", action=op, id=row["id"], version=row["version"]), self.ts)

    def submit(self, *plans, code=CN):
        with store.transaction(True) as db:
            identity = store.change(db, dict(op="run", symbol=code), self.ts)
        self.output = list(plans)
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(store.snapshot(identity=identity)["item"]["status"], "done")
        return store.snapshot(identity=identity)["outcomes"]

    def tick(self, price=None, advance=30):
        self.ts += advance
        if price:
            self.quotes.return_value = {CN:dict(symbol=CN,stamp=self.ts,price=price)}
        rules.poll(self.stop)

    def test_one_hop_and_independent_followup_in_same_budget(self):
        self.submit(plan(), plan(OTHER, "research"), plan("ABC.US", "research"))
        snapshot = watch.snapshot()
        self.assertEqual((snapshot["stats"]["active"], snapshot["stats"]["triggered"]), (2,1))
        self.assertEqual([r["symbol"] for r in store.snapshot(kind="watch")["items"]], [OTHER])
        self.ts += 16
        self.output = [plan(THIRD, "research"), dict(plan(OTHER, "stop"),reason="公司披露原项目已终止，观察依据失效")]
        with patch.object(self.model,"side_effect",lambda *a,**kw:dict(self.run_model(*a,**kw),
                          sources=[dict(title="样例公告",url="https://example.org/notice")],webSearches=1)):
            self.assertTrue(worker.dispatch(self.stop))
        task = self.model.call_args.args[0]
        self.assertEqual(task["observation"]["sourceSymbol"], CN)
        self.assertEqual(task["watchLimits"]["related"], 0)
        self.assertFalse(task["watchLimits"]["immediate"])
        self.assertEqual(store.snapshot()["stats"]["normalCalls"], 2)
        self.assertEqual(watch.snapshot()["stats"]["stopped"], 1)
        self.assertEqual({r["symbol"] for r in watch.snapshot()["items"]}, {CN,OTHER})

    def test_capacity_no_priority_inversion_and_no_notional_budget(self):
        self.config(capacity=1)
        self.submit(plan(), plan(OTHER,"research"))
        self.assertEqual(watch.snapshot()["stats"]["active"],1)
        self.assertEqual(store.snapshot()["stats"]["queued"],0)
        with self.assertRaises(ValueError):
            self.config(days=31)
        with self.assertRaises(ValueError):
            self.config(related=True)
        self.config(capacity=2)
        with store.transaction(True) as db:
            store.change(db,dict(op="settings",revision=1,settings=dict(store.DEFAULTS,enabled=True,
                         limit=3,reserve=1)),self.ts)
        out = self.submit(plan(OTHER,"research"))
        self.assertIn("额度不足", out[0]["message"])
        self.assertEqual(store.snapshot()["stats"]["queued"],0)
        self.assertEqual(store.snapshot()["stats"]["remaining"],1)

    def test_pause_revokes_pending_and_remove_blocks_auto_add(self):
        self.submit(plan(OTHER,"research"))
        row, = watch.snapshot()["items"]
        self.action("pause")
        self.ts += 40
        self.assertFalse(worker.dispatch(self.stop))
        self.assertEqual(store.snapshot(kind="watch")["items"][0]["status"], "dropped")
        with self.assertRaises(store.Conflict):
            self.action("remove",row)
        self.action("resume")
        self.action("remove")
        self.assertIn("保护期",self.submit(plan(OTHER))[0]["message"])
        self.assertEqual(watch.snapshot()["stats"]["active"],0)
        self.ts += 31*86400
        self.submit(plan(OTHER))
        self.assertEqual(watch.snapshot()["stats"]["active"],1)

    def test_pause_during_research_and_configuration_change(self):
        self.submit(plan())
        self.during = lambda:self.action("pause")
        self.submit(plan(CN,"stop"))
        self.assertEqual(watch.snapshot()["items"][0]["status"],"paused")
        self.during = lambda:self.config(enabled=False)
        out = self.submit(plan(THIRD))
        self.assertIn("设置已变化",out[0]["message"])
        self.assertEqual(watch.snapshot()["stats"]["active"],1)

    def test_quote_condition_threshold_recheck_and_cooldown(self):
        self.config(cooldown=2)
        self.submit(plan(CN,"watch",condition("rise",3),condition("price_range",103,104)))
        self.tick(100)
        self.tick(103)
        self.assertEqual(watch.snapshot()["stats"]["triggered"],1)
        self.tick(105)
        self.output = []
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(self.model.call_count,2)
        self.assertEqual(len(self.model.call_args.args[0]["leads"][0]["criteria"]),2)
        self.tick(100)
        self.tick(104)
        self.assertEqual(watch.snapshot()["stats"]["triggered"],1)
        self.tick(104, 60)
        self.assertEqual(watch.snapshot()["stats"]["triggered"],2)
        self.tick(101)
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(self.model.call_count,2)
        self.assertEqual(store.snapshot(kind="watch")["items"][0]["status"],"dropped")

    def test_off_switch_missing_and_stale_quote_do_not_fire(self):
        self.submit(plan(CN,"watch",condition("price_below",99)))
        self.market(enabled=False)
        self.tick(90)
        self.market(cn=False)
        self.tick(90)
        self.quotes.assert_not_called()
        self.market()
        self.tick(advance=200)
        self.assertEqual(watch.snapshot()["stats"]["triggered"],0)
        self.tick(95)
        self.market(cn=False)
        self.assertFalse(worker.dispatch(self.stop))
        self.assertEqual(self.model.call_count,1)

    def test_disable_between_price_request_and_commit(self):
        self.submit(plan(CN,"watch",condition("price_above",99)))
        def disable(*args):
            self.action("pause")
            return {CN:dict(symbol=CN, stamp=self.ts, price=102)}
        self.quotes.side_effect = disable
        self.tick()
        self.assertEqual(watch.snapshot()["stats"]["triggered"],0)

    def test_volume_requires_real_data_and_refresh(self):
        self.submit(plan(CN,"watch",condition("volume",1.5)))
        self.tick(10)
        self.volumes.return_value = 1.6
        self.tick(10, 301)
        self.assertEqual(watch.snapshot()["stats"]["triggered"],1)
        self.volumes.return_value = 1.3
        self.ts += 20
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(self.model.call_count,1)

    def test_days_pause_does_not_extend_expiration_or_replay(self):
        self.submit(plan(CN,"watch",condition("time",2),days=2))
        row, = watch.snapshot()["items"]
        self.action("pause")
        self.ts += 86400
        self.action("resume")
        self.tick(advance=86400)
        self.assertEqual(watch.snapshot()["stats"]["triggered"],1)
        self.output = []
        self.ts += 16
        self.assertTrue(worker.dispatch(self.stop))
        self.tick()
        self.assertEqual(watch.snapshot()["stats"]["triggered"],1)
        self.ts = row["until"]
        self.tick(advance=0)
        self.assertEqual(watch.snapshot()["stats"]["expired"],1)
        self.assertEqual(watch.snapshot()["stats"]["active"],0)
        self.quotes.assert_not_called()

    def test_max_days_caps_repeated_renewals_and_weekend(self):
        friday = int(datetime.fromisoformat("2026-06-05T14:00:00+08:00").timestamp())
        self.assertEqual(scan_store.day("CN", watch.deadline("CN",friday,1)), "2026-06-08")
        self.config(days=2,maxDays=2)
        self.submit(plan())
        until = watch.snapshot()["items"][0]["until"]
        self.ts += 86400
        self.submit(plan())
        self.assertEqual(watch.snapshot()["items"][0]["until"],until)

    def test_malformed_plan_does_not_lose_report_or_modify_settings(self):
        bad = dict(plan(),conditions=[condition("unknown",1)])
        result = self.submit(bad, plan("ABC.US"))
        self.assertEqual(len(result),2)
        self.assertEqual(watch.snapshot()["items"],[])
        self.assertEqual(store.snapshot()["stats"]["success"],1)
        with patch.object(watch,"_plan",side_effect=ValueError("synthetic")):
            self.submit(plan())
        row = store.snapshot()["items"][0]
        self.assertIn("已保存报告",row["message"])
        self.assertNotIn("synthetic",row["message"])


class MigrationAndVolume(unittest.TestCase):
    def test_previous_research_store_preserves_reports_without_backfill(self):
        with tempfile.TemporaryDirectory() as parent, patch.object(holdings,"HOME",Path(parent)):
            with closing(sqlite3.connect(Path(parent)/"research.sqlite3")) as db:
                db.executescript(store.SCHEMA)
                db.execute("INSERT INTO control(id,revision,settings) VALUES(1,8,?)",
                           (json.dumps(dict(store.DEFAULTS,limit=42)),))
                db.execute("INSERT INTO jobs(symbol,summary,conclusion,status) VALUES(?,?,?,?)",
                           (CN,"原始摘要","watch","done"))
                db.commit()
            self.assertEqual(watch.snapshot()["items"],[])
            data = store.snapshot()
            self.assertEqual(data["settings"]["limit"],42)
            self.assertEqual(data["revision"],8)
            self.assertEqual(data["items"][0]["summary"],"原始摘要")

    def test_volume_ratio_needs_six_distinct_local_dates_including_today(self):
        bars = [[day, 1, 1, 1, 1, 100] for day in
                ["2026-05-25","2026-05-26","2026-05-27","2026-05-28","2026-05-29","2026-06-01"]]
        bars[-1][-1] = 150
        with patch.object(rules.free_sources,"_http_get_json",return_value={"data":{"sh600000":{"day":bars}}}):
            self.assertEqual(rules._volume(CN,NOW),1.5)
            self.assertIsNone(rules._volume(CN,NOW+86400))
            bars[-2][0] = bars[-3][0]
            self.assertIsNone(rules._volume(CN,NOW))
