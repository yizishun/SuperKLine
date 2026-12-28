"""Offline roster, queue, execution and receipt checks. No real model or broker."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]
import test_research_watch as fixture
from test_research_watch import CN, OTHER, THIRD, NOW, plan
from test_research_codex import TOOL, events
import paper_store
import research_codex as codex
import research_rotation as rotation
import research_store as store
import research_watch as watch
import research_worker as worker
import scan_store

_RUN = codex.run
URL = "https://example.org/notice"
MOVE = dict(incoming=OTHER, outgoing=CN, reason="样例项目进展已有披露",
            counterEvidence="最新终止公告确认原项目已经取消", sourceUrl=URL)


def result(*moves):
    return dict(summary="公开资料比较", analysis="仅核对研究价值", risks="有待复核", followUp="关注后续公告",
                changes=list(moves), sources=[dict(title="公开披露", url=URL)])


class Rotation(unittest.TestCase):
    def setUp(self):
        self.f = f = fixture.WatchLoop()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.config(capacity=1)
        self.enterContext(patch.object(rotation.research_leads, "_headlines", return_value={}))

    def rows(self):
        return {r["symbol"]:r for r in watch.snapshot()["items"] if r["status"] in ("active","paused","candidate")}

    def poll(self, advance=0):
        self.f.ts += advance
        return rotation.poll(self.f.ts)

    def dispatch(self, *moves, during=None, receipts=(CN, OTHER)):
        """Exercise the full worker and CLI result validation with a fake process."""
        f = self.f
        def fake(args, directory, env, prompt, stop, on_started):
            self.assertNotIn("--paper", str(args))
            self.assertNotIn("PRIVATE",prompt.decode())
            self.assertNotIn("模拟持仓",prompt.decode())
            on_started()
            if during:
                during()
            (directory/"report.json").write_text(json.dumps(result(*moves)))
            return events(dict(type="web_search"), *[
                dict(TOOL, arguments=dict(symbol=code),result=dict(structuredContent=dict(ok=True,symbol=code)))
                for code in receipts])
        with (patch.object(codex,"run",side_effect=_RUN), patch.object(codex,"_execute",side_effect=fake) as run,
              patch.object(codex,"_environment",return_value={"PATH":""}), patch.object(codex,"_model",return_value="test"),
              patch.object(codex.shutil,"which",return_value="codex"),
              patch.object(worker.paper_auto,"stage") as stage, patch.object(worker.paper_auto,"prepare") as prepare):
            self.assertTrue(worker.dispatch(f.stop))
            run.assert_called_once()
            stage.assert_not_called()
            prepare.assert_not_called()
        return watch.snapshot()["reviews"][0]

    def quote(self, code, price):
        with scan_store.transaction(True) as db:
            db.execute("INSERT OR REPLACE INTO observations VALUES(?,?,?,'[]',0)", (code,self.f.ts,price))

    def hold(self, *pairs):
        with paper_store.transaction(self.f.ts) as db:
            db.execute("DELETE FROM positions")
            accounts = [a[0] for a in db.execute("SELECT id FROM accounts")]
            for i, code in pairs:
                db.execute("INSERT INTO positions VALUES(?,?,'PRIVATE',100,125000)", (accounts[i],code))

    def test_bench_dedup_no_polling_overflow_and_manual_controls(self):
        f = self.f
        with patch.object(watch,"BENCH",2):
            f.submit(plan(),plan(OTHER),plan(THIRD))
            f.ts += 10
            f.submit(plan(OTHER))
            f.submit(plan("600020.XSHG"))
            rows = self.rows()
            self.assertEqual(set(rows), {CN,OTHER,"600020.XSHG"})
            self.assertEqual(rows[OTHER]["status"],"candidate")
            with store.transaction() as db:
                self.assertEqual([w["symbol"] for w in watch.active(db,f.ts)], [CN])
            f.action("lock", rows[CN])
            self.assertFalse(self.poll())
            self.assertIn("锁定",f.submit(plan(CN,"stop"))[0]["message"])
            f.action("remove", rows[OTHER])
            f.ts += 20*86400
            with store.transaction(True) as db:
                watch.expire(db,f.ts)
            self.assertEqual(list(self.rows()),[CN])
            f.action("unlock",self.rows()[CN])
            self.poll()
            self.assertFalse(self.rows())

    def test_paper_unique_partial_close_restoration_and_dedicated_close(self):
        f = self.f
        f.submit(plan(),plan(OTHER))
        self.hold((0,CN),(1,CN),(0,THIRD))
        f.config(rotation=False)
        self.assertFalse(self.poll())
        snapshot = watch.snapshot()
        self.assertEqual([snapshot["stats"][k] for k in ("active","candidate","paper")], [0,1,2])
        self.assertIn("模拟持仓",f.submit(plan(CN,"stop"))[0]["message"])
        self.hold((1,CN),(0,THIRD))
        self.poll()
        self.assertEqual(self.rows()[CN]["paper"],1)
        f.submit(plan(OTHER))
        self.hold()
        self.poll()
        self.assertEqual(self.rows()[CN]["status"],"candidate")
        self.assertEqual(self.rows()[OTHER]["status"],"active")
        self.assertNotIn(THIRD,self.rows())
        self.assertEqual(next(r for r in watch.snapshot()["items"] if r["symbol"]==THIRD)["status"],"closed")
        self.hold((1,CN))
        self.poll()
        self.assertEqual(self.rows()[CN]["paper"],1)
        self.assertEqual(self.rows()[CN]["status"],"active")
        f.action("pause",self.rows()[CN])
        self.poll()
        self.assertEqual(self.rows()[CN]["status"],"paused")

    def test_single_charged_batch_atomic_swap_cooldown_and_relative_quotes(self):
        f = self.f
        f.submit(plan(),plan(OTHER))
        self.hold((0,THIRD))
        self.quote(CN,10)
        self.quote(OTHER,20)
        self.assertTrue(self.poll())
        self.assertFalse(self.poll())
        review = self.dispatch(MOVE)
        self.assertEqual(review["status"],"done")
        self.assertEqual(review["changes"][0]["incoming"]["symbol"],OTHER)
        self.assertEqual(self.rows()[OTHER]["status"],"active")
        self.assertEqual(watch.snapshot()["stats"]["comparisons"],1)
        self.assertEqual(store.snapshot()["stats"]["calls"],2)
        f.ts += 40
        self.quote(CN,11)
        self.quote(OTHER,19)
        self.assertFalse(self.poll())
        move = watch.snapshot()["reviews"][0]["changes"][0]
        self.assertEqual((move["outgoing"]["change"],move["incoming"]["change"]), (10,-5))
        self.assertIn("冷却", f.submit(plan())[0]["message"])
        self.assertNotIn(CN,self.rows())
        self.hold((0,CN))
        self.poll()
        self.assertTrue(self.rows()[CN]["paper"])

    def test_user_locks_during_comparison(self):
        self.f.submit(plan(),plan(OTHER))
        self.assertTrue(self.poll())
        r = self.dispatch(MOVE,during=lambda:self.f.action("lock",self.rows()[CN]))
        self.assertIn("未调整",r["message"])
        self.assertEqual(self.rows()[OTHER]["status"],"candidate")
        self.assertFalse(r["changes"])

    def test_paper_fill_during_comparison(self):
        self.f.submit(plan(),plan(OTHER))
        self.assertTrue(self.poll())
        r = self.dispatch(MOVE,during=lambda:self.hold((0,OTHER)))
        self.assertFalse(r["changes"])
        self.assertTrue(self.rows()[OTHER]["paper"])
        self.assertEqual(self.rows()[CN]["status"],"active")

    def test_hourly_only_new_suggestions_and_close_once(self):
        f = self.f
        f.submit(plan(),plan(OTHER))
        self.assertTrue(self.poll())
        self.assertFalse(self.dispatch()["changes"])
        f.ts += 12
        f.submit(plan(THIRD))
        self.assertFalse(self.poll(3500))
        self.assertTrue(self.poll(88))
        self.dispatch()
        self.assertFalse(self.poll(3600))  # lunch
        self.assertFalse(self.poll(3600))  # no new proposals
        self.assertTrue(self.poll(7800))  # 15:10
        self.assertIn("盘后",self.dispatch()["name"])
        self.assertFalse(self.poll(900))
        self.assertEqual(watch.snapshot()["stats"]["comparisons"],3)

    def test_urgent_time_and_independent_limit(self):
        f = self.f
        f.config(rotationLimit=2)
        f.submit(plan(),plan(OTHER))
        self.assertTrue(self.poll())
        self.dispatch()
        f.ts += 4
        with patch.object(f.model,"side_effect",lambda *a,**kw:dict(f.run_model(*a,**kw),
                   sources=[{"title":"样例","url":URL}],webSearches=1)):
            f.submit(plan(THIRD,"urgent"))
        self.assertFalse(self.poll(895))
        self.assertTrue(self.poll(1))
        self.assertIn("提前",self.dispatch()["name"])
        f.ts += 10
        f.submit(plan(OTHER))
        self.assertFalse(self.poll(3600))
        self.assertFalse(self.poll(14400))
        self.assertTrue(watch.snapshot()["stats"]["normalRemaining"])

    def test_disabled_or_reconfigured_drops_queued_without_billing(self):
        f = self.f
        f.submit(plan(),plan(OTHER))
        f.market(cn=False)
        self.assertFalse(self.poll())
        f.market(cn=True)
        self.assertTrue(self.poll())
        f.config(rotation=False)
        self.assertTrue(worker.dispatch(f.stop))
        self.assertEqual(f.model.call_count,1)
        self.assertEqual(watch.snapshot()["stats"]["comparisons"],0)
        self.assertFalse(self.poll(3600))

    def test_vacancy_and_missing_quote(self):
        f = self.f
        f.submit(plan(),plan(OTHER))
        f.action("remove",self.rows()[CN])
        self.assertTrue(self.poll())
        r = self.dispatch(dict(MOVE,outgoing="",counterEvidence=""))
        self.assertEqual(r["changes"][0]["incoming"]["base"],0)
        self.assertIsNone(r["changes"][0]["incoming"]["change"])
        self.assertEqual(self.rows()[OTHER]["status"],"active")

    def test_first_day_protection_and_unverified_receipts(self):
        self.f.submit(plan(),plan(OTHER))
        self.assertTrue(self.poll())
        review = self.dispatch(dict(MOVE,counterEvidence=""))
        self.assertFalse(review["changes"])
        self.assertIn("校验",review["message"])
        self.f.ts += 86400
        self.f.submit(plan(OTHER))
        self.assertTrue(self.poll())
        r = self.dispatch(dict(MOVE,counterEvidence=""),receipts=(CN,))
        self.assertFalse(r["changes"])
        self.assertEqual(self.rows()[CN]["status"],"active")

    def test_after_hours_protection_survives_weekend_and_direct_stop(self):
        f = self.f
        f.ts = NOW + 4*86400 + 6*3600  # Friday 16:00
        f.submit(plan())
        f.ts = NOW + 7*86400
        self.assertTrue(self.rows()[CN]["protected"])
        self.assertIn("首日保护",f.submit(plan(CN,"stop"))[0]["message"])
        f.ts += 86400
        self.assertFalse(self.rows()[CN]["protected"])
        f.submit(plan(CN,"stop"))
        self.assertIn("冷却",f.submit(plan())[0]["message"])

    def test_zero_focus_budget_blocks_even_urgent_comparison(self):
        f = self.f
        f.submit(plan(),plan(OTHER))
        with store.transaction(True) as db:
            store.change(db,dict(op="settings",revision=1,settings=dict(store.DEFAULTS,enabled=True,
                       limit=3,reserve=2)),f.ts)
            db.execute("UPDATE watches SET urgent=1 WHERE status='candidate'")
        self.assertFalse(self.poll())
        self.assertEqual(watch.snapshot()["stats"]["comparisons"],0)
        self.assertEqual(store.snapshot()["stats"]["remaining"],2)

    def test_unsafe_or_inconsistent_batch_rejected(self):
        pool = dict(active=[dict(symbol=CN,protected=False)],candidate=[dict(symbol=OTHER)],vacancies=0,
                    market="CN",mode="regular")
        for changes in ([MOVE]*4, [MOVE,MOVE], [dict(MOVE,sourceUrl="")], [dict(MOVE,incoming="")],
                        [dict(MOVE,outgoing=OTHER)], [dict(MOVE,incoming=THIRD)]):
            with self.subTest(changes=changes):
                self.assertTrue(rotation.result(result(*changes),pool,{CN,OTHER,THIRD},1)["ignored"])
        self.assertTrue(rotation.result(result(MOVE),pool,{CN,OTHER},0)["ignored"])
        self.assertEqual(rotation.result(result(dict(MOVE,counterEvidence="")),pool,{CN,OTHER},1)["changes"][0]["incoming"],OTHER)
        with self.assertRaises(codex.ResearchError):
            rotation.result(result(MOVE),pool,{THIRD},1)
