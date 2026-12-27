"""Market-wide jobs use a virtual clock and synthetic public reports, never API calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import research_calendar as cal
import research_schedule as schedule
import research_store as store
import research_watch as watch
import research_worker as worker
import scan_store


def stamp(text, market="CN"):
    return int(datetime.fromisoformat(text).replace(tzinfo=scan_store.ZONES[market]).timestamp())


def proposal(symbol, action="watch"):
    return dict(action=action, symbol=symbol, name="样例", reason="跟进公开的行业信息", days=3,
                conditions=[dict(kind="time", value=2, upper=0, text="", keywords=[])])


class MarketSchedule(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(holdings, "HOME", self.home))
        self.stop = threading.Event()
        self.ts = stamp("2026-12-28 08:45")
        self.enterContext(patch.object(worker.time, "time", side_effect=lambda:self.ts))
        self.enterContext(patch.multiple(worker, _EVENTS={k:threading.Event() for k in worker._EVENTS},
                                         _ERRORS=set(), _CANCEL=threading.Event()))
        self.model = self.enterContext(patch.object(worker.codex, "run", side_effect=self.run_model))
        self.during = None
        self.plans = []
        self.parent(enabled=True)
        self.markets("CN")

    def parent(self, **updates):
        with store.transaction(True) as db:
            state = store.config(db)
            store.change(db,dict(op="settings",revision=state["revision"],
                                 settings=dict(state["settings"],**updates)), self.ts-86400*100)

    def markets(self, *names):
        with scan_store.transaction() as db:
            revision, settings, _, _ = scan_store.config(db)
        settings.update(enabled=False,markets={m:m in names for m in scan_store.ZONES})
        scan_store.update(dict(op="settings",revision=revision,settings=settings), self.ts)
        worker.markets_changed()

    def edit(self, *, enabled=None, phase=None, market="CN", wall=None):
        with store.transaction(True) as db:
            state = schedule.config(db)
            s = state["settings"]
            if enabled is not None:
                s["enabled"] = enabled
            if wall is not None:
                s["times"][market][phase] = wall
            elif phase:
                s["phases"][phase] = not s["phases"][phase]
            schedule.change(db,dict(op="scheduleSettings",revision=state["revision"],settings=s),self.ts)

    def run_model(self, task, *, stop, on_started):
        on_started()
        if self.during:
            self.during()
        return dict(summary=task["name"]+"样例", conclusion="review", analysis="市场分析", risks="反证",
                    followUp="待核实", sources=[], plans=self.plans)

    def slot(self, market="CN", phase="pre"):
        return next(row for row in schedule.snapshot(self.ts)["slots"] if (row["market"],row["phase"])==(market,phase))

    def test_no_signals_required_context_and_history_do_not_use_fake_stock(self):
        self.ts -= 1
        self.assertFalse(schedule.poll(self.ts))
        self.assertEqual(self.slot()["next"], self.ts+1)
        tasks = []
        for clock, phase in [("08:45","pre"),("12:00","noon"),("15:30","post")]:
            self.ts = stamp("2026-12-28 "+clock)
            self.assertTrue(schedule.poll(self.ts))
            self.assertTrue(worker.dispatch(self.stop))
            self.assertFalse(schedule.poll(self.ts+20))
            task = self.model.call_args.args[0]
            self.assertEqual(task["symbol"], "")
            self.assertEqual(task["schedule"],dict(phase=phase,day="2026-12-28",at=self.ts,
                                                   observations=[],candidates=[],headlines=[]))
            self.assertEqual([h["summary"] for h in task["history"]], list(reversed(tasks)))
            tasks.append(task["name"]+"样例")
            self.assertEqual(self.slot(phase=phase)["status"],"done")
            self.assertEqual(task["watchLimits"]["markets"], ["CN"])
            self.assertTrue(worker.codex._prompt(task))
        stats = schedule.snapshot()["stats"]
        self.assertEqual((stats["calls"],stats["normalRemaining"],stats["success"]), (3,21,3))
        self.assertEqual(len(store.snapshot(kind="scheduled")["items"]),3)
        self.assertEqual(store.snapshot(code="600000.XSHG")["items"],[])
        self.assertEqual(store.overview()["recent"]["kind"],"scheduled")

    def test_duplicate_poll_and_service_restart_cannot_repeat_a_slot(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(schedule.poll,[self.ts]*10)),1)
        identity = self.slot()["job"]
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='running',started=? WHERE id=?", (self.ts,identity))
            store.recover(db,self.ts+30)
        self.assertFalse(schedule.poll(self.ts+30))
        self.assertEqual(self.slot()["status"],"failed")
        self.edit(phase="pre",wall="09:05")
        self.ts += 1200
        self.assertFalse(schedule.poll(self.ts))
        self.assertEqual(self.slot()["at"],stamp("2026-12-28 08:45"))
        self.assertEqual(self.slot()["next"],stamp("2026-12-29 09:05"))
        self.model.assert_not_called()

    def test_independent_exchanges_concurrent_windows_and_separate_history(self):
        self.ts -= 60
        self.markets("CN","HK")
        self.edit(phase="pre",market="HK",wall="08:45")
        self.ts += 60
        self.assertTrue(schedule.poll(self.ts))
        self.assertEqual(len(schedule.snapshot()["items"]),2)
        self.assertNotEqual(self.slot()["job"],self.slot("HK")["job"])
        self.assertTrue(worker.dispatch(self.stop))
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual([c.args[0]["history"] for c in self.model.call_args_list], [[],[]])
        self.assertEqual(self.slot("US")["next"],0)

    def test_ordinary_budget_exhausted_does_not_spend_urgent_reserve(self):
        self.parent(limit=2,reserve=1)
        self.assertTrue(schedule.poll(self.ts))
        self.assertTrue(worker.dispatch(self.stop))
        self.ts = stamp("2026-12-28 12:02")
        self.assertFalse(schedule.poll(self.ts))
        self.assertEqual(self.slot(phase="noon")["message"],store.BUDGET)
        self.assertFalse(worker.dispatch(self.stop))
        self.assertEqual(store.snapshot()["stats"]["remaining"],1)
        self.assertEqual(schedule.snapshot()["stats"]["dropped"],1)

    def test_window_expires_during_queue_or_sleep(self):
        self.assertTrue(schedule.poll(self.ts+1799))
        self.ts += 1800
        self.assertFalse(worker.dispatch(self.stop))
        self.assertEqual(self.slot()["status"],"dropped")
        self.ts=stamp("2026-12-28 12:31")
        self.assertFalse(schedule.poll(self.ts))
        self.assertEqual(self.slot(phase="noon")["status"],"missed")
        self.assertEqual(self.slot(phase="noon")["job"],0)
        self.model.assert_not_called()

    def test_off_then_on_skips_earlier_window_and_invalidates_queued_slot(self):
        self.assertTrue(schedule.poll(self.ts))
        self.ts += 60
        self.edit(phase="pre")
        self.assertEqual(self.slot()["status"],"dropped")
        self.assertFalse(worker.dispatch(self.stop))
        self.edit(enabled=False)
        self.ts=stamp("2026-12-28 12:05")
        self.edit(enabled=True)
        self.assertFalse(schedule.poll(self.ts))
        self.assertEqual(self.slot(phase="noon")["status"],"missed")
        self.assertFalse(self.slot()["next"])
        self.model.assert_not_called()

    def test_pause_market_before_launch_and_unrelated_edit(self):
        schedule.poll(self.ts)
        self.edit(phase="post",market="HK",wall="17:00")
        self.assertEqual(self.slot()["status"], "queued")
        with patch.object(worker.research_brief, "context", side_effect=lambda *a:self.markets()):
            self.assertFalse(worker.dispatch(self.stop))
        self.model.assert_not_called()
        self.assertEqual(self.slot()["status"],"dropped")
        self.ts=stamp("2026-12-28 12:02")
        self.markets("CN")
        self.assertFalse(schedule.poll(self.ts))

    def test_disable_during_model_keeps_report_without_followups(self):
        self.plans = [proposal("600000.XSHG","research")]
        self.during = lambda:self.edit(enabled=False)
        schedule.poll(self.ts)
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(self.slot()["status"], "done")
        self.assertIn("仅供回顾", self.slot()["message"])
        self.assertEqual(watch.snapshot()["items"], [])
        self.assertEqual(store.snapshot()["stats"]["queued"],0)

    def test_watch_admission_only_in_target_market_and_no_recursive_expansion(self):
        self.markets("CN","HK")
        self.plans = [proposal("600000.XSHG","research"),proposal("00700.HK")]
        schedule.poll(self.ts)
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(self.model.call_args.args[0]["watchLimits"]["markets"],["CN"])
        item, = watch.snapshot()["items"]
        self.assertEqual(item["sourceId"],self.slot()["job"])
        self.assertEqual(item["symbol"],"600000.XSHG")
        self.ts += 16
        self.plans = []
        self.assertTrue(worker.dispatch(self.stop))
        self.assertEqual(self.model.call_args.args[0]["watchLimits"]["related"],0)
        self.assertEqual(schedule.snapshot()["stats"]["calls"],1)
        self.assertEqual(store.snapshot()["stats"]["calls"],2)

    def test_parent_disabled_and_watch_disabled_are_independent(self):
        self.parent(enabled=False)
        self.assertFalse(schedule.poll(self.ts))
        self.assertEqual(self.slot()["status"],"off")
        self.parent(enabled=True)
        with store.transaction(True) as db:
            watch.change(db,dict(op="watchSettings",revision=0,settings=dict(watch.DEFAULTS,enabled=False)),self.ts)
        self.plans = [proposal("600000.XSHG")]
        self.assertTrue(schedule.poll(self.ts))
        self.assertTrue(worker.dispatch(self.stop))
        self.assertNotIn("watchLimits",self.model.call_args.args[0])
        self.assertEqual(watch.snapshot()["items"],[])

    def test_weekends_china_lunar_new_year_half_sessions_and_dst(self):
        self.ts=stamp("2026-12-27 08:45")
        self.assertEqual(self.slot()["next"],stamp("2026-12-28 08:45"))
        self.assertFalse(schedule.poll(self.ts))
        self.ts=stamp("2027-02-05 08:45")
        self.assertEqual(self.slot()["next"],stamp("2027-02-15 08:45"))
        self.assertEqual(self.slot()["status"],"closed")
        self.markets("HK","US")
        self.assertEqual(self.slot("HK","noon")["status"],"closed")
        self.assertEqual(self.slot("HK","post")["at"],stamp("2027-02-05 12:30"))
        for moment,expected in [("2027-03-12 09:00","2027-03-12 22:00"),
                                ("2027-03-15 09:00","2027-03-15 21:00")]:
            self.ts=stamp(moment,"US")
            self.assertEqual(self.slot("US")["at"],stamp(expected))
        self.ts=stamp("2027-11-26 13:30","US")
        self.assertEqual(self.slot("US","post")["at"],stamp("2027-11-27 02:30"))
        self.assertTrue(schedule.poll(self.ts))

    def test_invalid_settings_and_no_run_on_unknown_year(self):
        for value in ("09:30", "7:30","07:60","07:2 ",12,None):
            with self.assertRaises(ValueError):
                with store.transaction(True) as db:
                    s = schedule.config(db)["settings"]
                    s["times"]["CN"]["pre"] = value
                    schedule.change(db,dict(op="scheduleSettings",settings=s,revision=0), self.ts)
        self.ts=stamp("2029-02-06 08:45")
        self.assertIn("日历",schedule.snapshot()["error"])
        self.assertFalse(schedule.poll(self.ts))

    def test_edit_midday_shortens_window_to_next_open(self):
        self.edit(phase="noon",wall="12:58")
        self.ts=stamp("2026-12-28 12:59")
        self.assertTrue(schedule.poll(self.ts))
        self.assertEqual(schedule.snapshot()["items"][0]["expires"],stamp("2026-12-28 13:00"))

    def test_previous_watch_store_upgrade_preserves_rows_and_revisions(self):
        with closing(sqlite3.connect(self.home / "research.sqlite3")) as db:
            db.executescript("""DROP TABLE schedule_control; PRAGMA user_version=3;
                              UPDATE watch_control SET revision=8;
                              INSERT INTO watch_log(symbol,action,stamp) VALUES('DEMO','added',1);""")
        with store.transaction() as db:
            self.assertEqual(watch.config(db)["revision"],8)
            self.assertEqual(db.execute("SELECT count(*) FROM watch_log").fetchone()[0], 1)
            self.assertEqual(schedule.config(db)["settings"],schedule.DEFAULTS)
