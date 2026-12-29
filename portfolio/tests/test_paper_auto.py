"""From a registered job through CLI receipt verification, local risk and matching.

Only the CLI process and external quotes are faked. No real portfolios or APIs.
"""

import json
import sqlite3
from contextlib import closing
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]

import holdings
import paper_auto as auto
import paper_market
import paper_records as records
import paper_store as store
import research_codex as codex
import research_store as research
import research_worker as worker
import scan_store

CODE = "600000.XSHG"
PEER = "000001.XSHE"
BUY = dict(
    account="free",
    symbol=CODE,
    action="buy",
    sizePct=10,
    limit=10.01,
    days=7,
    reason="示例合同公布",
    invalidIf="合同取消",
)
HOLD = dict(BUY, action="hold", sizePct=0, limit=0)
SELL = dict(BUY, action="sell", sizePct=100, limit=9.99)


def stamp(clock="10:00", day="2026-06-01"):
    return int(datetime.fromisoformat(f"{day}T{clock}+08:00").timestamp())


class AutomaticPaper(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(holdings, HOME=home, DATABASE=home / "private.sqlite"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Unexpected network")))
        self.ts = stamp()
        self.stop = threading.Event()
        self.enterContext(patch.multiple(worker, now=lambda: self.ts, _ERRORS=set(), _CANCEL=threading.Event()))
        self.enterContext(
            patch.multiple(
                codex, _model=lambda: "test", _environment=lambda: {}, _command=lambda *args, **kwargs: []
            )
        )
        self.run = self.enterContext(patch.object(codex, "_execute", side_effect=self.cli))
        self.fetch = self.enterContext(patch.object(paper_market, "fetch", side_effect=self.book))
        self.web = self.sources = self.verified = True
        self.during = None
        self.proposals = [BUY]
        self.set_research(True)

    def set_research(self, enabled):
        with research.transaction(True) as db:
            state = research.config(db)
            research.change(
                db,
                dict(
                    op="settings", revision=state["revision"], settings=dict(state["settings"], enabled=enabled)
                ),
                self.ts,
            )

    def set_cn(self, enabled):
        with scan_store.transaction() as db:
            rev, settings, *_ = scan_store.config(db)
        settings["markets"] = dict(CN=enabled, HK=False, US=False)
        scan_store.update(dict(op="settings", revision=rev, settings=settings), self.ts)

    def view(self, account="free"):
        return store.handle(None, self.ts, account=account)

    def enable(self, **updates):
        state = self.view()["auto"]
        policy = dict(state["settings"], enabled=True)
        policy.update(updates)
        return store.handle(
            dict(op="autoSettings", account="free", revision=state["revision"], settings=policy), self.ts
        )

    def book(self, symbol, qty=5000, last=10000):
        return dict(
            symbol=symbol,
            name="样例",
            stamp=self.ts,
            last=last,
            halted=False,
            asks=[dict(price=last + 10, qty=qty)],
            bids=[dict(price=last - 10, qty=qty)],
        )

    def cli(self, args, directory, env, prompt, stop, on_started):
        self.prompt = prompt.decode()
        on_started()
        if self.during:
            self.during()
        report = dict(
            summary="测试摘要",
            conclusion="review",
            analysis="观察证据",
            risks="风险",
            followUp="待复核",
            decisions=self.proposals,
            management=[dict(account=r["account"],symbol=r["symbol"],thesis="订单",target="跟踪一周",
                             invalidIf="合同取消",profit="上涨后复核",change="等待确认",nextDays=1,nextTime="10:00",
                             conditions=[dict(kind="price_below",value=9.5,text="",keywords=[])])
                        for r in self.proposals if isinstance(r,dict) and "account" in r and "symbol" in r],
            plans=[],
            sources=[dict(title="原文", url="https://example.org/filing")] if self.sources else [],
        )
        (directory / "report.json").write_text(json.dumps(report))
        tools = [dict(type="web_search")] if self.web else []
        for symbol in (CODE, PEER, "00700.HK"):
            tools.append(
                dict(
                    type="mcp_tool_call",
                    server="superkline",
                    tool="quote_book",
                    status="completed",
                    arguments=dict(symbol=symbol),
                    result=dict(structured_content=dict(ok=True, symbol=symbol if self.verified else PEER)),
                )
            )
        return b"\n".join(json.dumps(dict(type="item.completed", item=item)).encode() for item in tools)

    def study(self, *decisions, symbol=CODE, drain=True):
        self.proposals = list(decisions) or [BUY]
        with research.transaction(True) as db:
            identity = research.change(db, dict(op="run", symbol=symbol), self.ts)
        self.assertTrue(worker.dispatch(self.stop))
        job = research.snapshot(self.ts, identity=identity)
        self.assertEqual(job["item"]["status"], "done", job["item"]["message"])
        self.assertNotIn("decisions", job["report"])
        if drain:
            auto.drain(lambda: self.ts)
        return identity

    def tick(self, **kwargs):
        self.ts += 1
        store.process(self.book(CODE, **kwargs), self.ts)

    def test_defaults_no_backfill_no_manual_api_injection(self):
        self.study()
        self.assertFalse(store.path().exists())
        self.assertNotIn('"paper"', self.prompt)
        data = self.enable()
        self.assertFalse(data["decisions"] or data["orders"])
        self.assertFalse(auto.drain(lambda: self.ts))
        for op in ("decision", "execute", "apply", "auto"):
            with self.assertRaises(ValueError):
                store.handle(dict(op=op, **BUY), self.ts)
        self.fetch.assert_not_called()

    def test_read_only_minimums_use_per_account_equity_without_changing_a_proposal(self):
        self.assertEqual(auto.minimums(CODE, 25.84), {})
        self.assertFalse(store.path().exists())
        self.assertEqual(self.view()["auto"]["settings"]["enabled"], False)
        self.assertEqual(auto.minimums(CODE, 25.84), {})
        self.enable(accounts={k:k in ("probe", "trend") for k in store.ACCOUNTS})
        with store.transaction(self.ts) as db:
            db.execute("UPDATE accounts SET cash=150000000 WHERE id='trend'")
        self.assertEqual(auto.minimums(CODE, 25.84, 25.89), {"probe": 3, "trend": 2})
        self.assertEqual(auto.minimums(CODE, 19.95), {"probe": 2, "trend": 2})
        self.assertEqual(auto.minimums(CODE, 19.95, 19.96), {"probe": 3, "trend": 2})
        self.assertEqual(auto.minimums(CODE, 19.95, 21), {})
        self.assertEqual(auto.minimums("AAPL.US", 25), {})
        self.assertEqual(auto.minimums(CODE, None), {})
        self.assertEqual(auto.minimums(CODE, 25.84, 25.841), {})
        self.assertFalse(holdings.DATABASE.exists())
        self.fetch.side_effect = lambda symbol: self.book(symbol, last=25840)
        self.study(dict(BUY, account="probe", sizePct=2, limit=25.89),
                   dict(BUY, account="trend", sizePct=2, limit=25.89))
        self.assertFalse(self.view("probe")["orders"])
        self.assertIn("不足一手", self.view("probe")["decisions"][0]["note"])
        self.assertEqual(self.view("trend")["orders"][0]["qty"], 100)

    def test_upgrade_adds_one_empty_probe_without_replaying_decisions_or_changing_policy(self):
        self.enable(maxBuyPct=7)
        self.study(dict(BUY, sizePct=6))
        self.tick()
        before = self.view()
        with closing(sqlite3.connect(store.path())) as db, db:
            # Recreate the four-account settings and journal of a v3 installation.
            policy = json.loads(db.execute("SELECT settings FROM auto_control").fetchone()[0])
            self.assertFalse(policy["accounts"].pop("probe"))
            db.execute("UPDATE auto_control SET settings=?", (json.dumps(policy),))
            db.execute("UPDATE decisions SET version=1, policy=?", (json.dumps(policy),))
            db.execute("DELETE FROM ledger WHERE account='probe'")
            db.execute("DELETE FROM accounts WHERE id='probe'")
            db.execute("PRAGMA user_version=3")
        after = self.view()
        for key in ("auto", "positions", "fills", "orders", "accounts", "ledger"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["decisions"][0]["strategyVersion"], 1)
        for _ in range(2):
            probe = self.view("probe")
            self.assertEqual([r["type"] for r in probe["ledger"]], ["initial"])
            self.assertFalse(probe["decisions"] or probe["orders"] or probe["positions"])
        self.ts += 1
        self.enable(accounts=dict.fromkeys(records.ACCOUNTS, True))
        self.assertFalse(self.view("probe")["decisions"])
        self.study(dict(HOLD, account="probe"))
        self.assertEqual(self.view("probe")["decisions"][0]["strategyVersion"], 2)
        self.assertEqual(self.view()["decisions"][-1]["strategyVersion"], 1)

    def test_probe_first_order_limit_rechecked_against_ledger_and_lower_global_limit(self):
        self.enable(accounts=dict.fromkeys(records.ACCOUNTS, True), maxBuyPct=3)
        self.study(dict(BUY, account="probe", sizePct=4))
        self.assertEqual(self.view("probe")["decisions"][0]["status"], "blocked")
        self.assertFalse(self.view("probe")["orders"])
        self.ts += 1
        job = self.study(dict(BUY, account="probe", sizePct=3), drain=False)
        with research.transaction(True) as db:
            payload = json.loads(db.execute("SELECT payload FROM paper_queue WHERE job=?", (job,)).fetchone()[0])
            payload["decisions"][0]["sizePct"] = 4
            db.execute("UPDATE paper_queue SET payload=? WHERE job=?", (json.dumps(payload), job))
        self.assertTrue(auto.drain(lambda: self.ts))
        self.assertFalse(self.view("probe")["orders"])
        self.assertIn("3%", self.view("probe")["decisions"][0]["note"])

    def test_migration_preserves_manual_positions_cash_and_resting_orders(self):
        manual = dict(
            op="place",
            side="buy",
            symbol=CODE,
            account="free",
            price="10.01",
            qty=200,
            requestId="manual-example-01",
        )
        store.handle(manual, self.ts)
        self.tick(qty=100)
        before = self.view()
        with closing(sqlite3.connect(store.path())) as db, db:
            db.executescript(
                """DROP TABLE managed; DROP TABLE decisions; DROP TABLE auto_control;
                                PRAGMA user_version=1;"""
            )
        after = self.view()
        self.assertEqual(before, after)
        self.assertFalse(after["auto"]["settings"]["enabled"])
        self.enable()
        self.tick()
        self.study()
        self.assertEqual(self.view()["positions"][0]["qty"], 200)
        self.assertEqual(self.view()["decisions"][0]["status"], "blocked")

    def test_failed_web_search_is_not_support_for_automatic_order(self):
        receipt = dict(
            type="mcp_tool_call",
            tool="quote_book",
            server="superkline",
            arguments=dict(symbol=CODE),
            result=dict(structured_content=dict(ok=True, symbol=CODE)),
        )
        events = [receipt, dict(type="web_search", status="failed"), dict(type="web_search", error="failed")]
        output = b"\n".join(json.dumps(dict(type="item.completed", item=x)).encode() for x in events)
        self.assertEqual(codex._statistics(output, CODE)["webSearches"], 0)

    def test_shared_report_four_independent_decisions_and_receipt(self):
        self.enable()
        identity = self.study(
            BUY,
            dict(HOLD, account="event"),
            dict(BUY, account="trend", limit=12),
            dict(BUY, account="value", sizePct=5),
            drain=False,
        )
        report = {}
        auto.annotate(report, identity)
        self.assertTrue(report["paperPending"])
        self.assertTrue(auto.drain(lambda: self.ts))
        self.assertFalse(auto.drain(lambda: self.ts))
        self.run.assert_called_once()
        self.fetch.assert_called_once_with(CODE)
        self.assertEqual(research.snapshot(self.ts)["stats"]["calls"], 1)
        auto.annotate(report, identity)
        self.assertFalse(report["paperPending"])
        self.assertEqual(len(report["decisions"]), 4)
        free = self.view()
        self.assertEqual(free["orders"][0]["source"], "codex")
        self.assertEqual(free["orders"][0]["jobId"], identity)
        self.assertEqual(free["orders"][0]["expires"], self.ts + 1800)
        self.assertEqual(free["orders"][0]["qty"], 900)
        self.assertEqual(free["auto"]["buysToday"], 1)
        self.assertEqual(self.view("event")["decisions"][0]["status"], "hold")
        self.assertIn("3%", self.view("trend")["decisions"][0]["note"])
        self.assertEqual(self.view("value")["orders"][0]["qty"], 400)
        self.tick()
        self.assertEqual(self.view()["fills"][0]["source"], "codex")
        auto.annotate(report, identity)
        self.assertEqual(
            sorted(r["status"] for r in report["decisions"]), ["blocked", "filled", "filled", "hold"]
        )
        self.assertNotIn("100000", self.prompt)
        self.assertFalse(holdings.DATABASE.exists())

    def test_recent_holds_do_not_hide_a_filled_sell_in_the_direction_filter(self):
        self.enable()
        self.study()
        self.tick()
        self.ts = stamp(day="2026-06-02")
        sale = self.study(SELL)
        self.tick()
        with store.transaction(self.ts) as db:
            db.executemany(
                """INSERT INTO decisions(job,account,symbol,action,operation,size_pct,days,stamp,note,version,policy)
                   VALUES(?,'free',?,'hold','观望',0,0,?,'',2,'{}')""",
                [(10000+i, CODE, self.ts+i) for i in range(110)],
            )
        decisions = self.view()["decisions"]
        self.assertEqual(len(decisions), 102)
        self.assertTrue(all(d["action"] == "hold" for d in decisions[:100]))
        sold, = [d for d in decisions if d["action"] == "sell"]
        self.assertEqual((sold["jobId"],sold["status"],sold["fillStamp"]), (sale,"filled",self.ts))
        other = self.view("trend")["decisions"]
        self.assertTrue(all(d["account"] == "trend" and d["jobId"] < 10000 for d in other))
        self.assertFalse(any(d["action"] == "sell" for d in other))

    def test_full_lifecycle_thesis_t_plus_one_and_reduction(self):
        self.enable()
        self.study()
        self.tick()
        self.study(SELL)
        self.assertIn("示例合同公布", self.prompt)
        self.assertIn("daysLeft", self.prompt)
        self.assertEqual(self.view()["decisions"][0]["status"], "blocked")
        self.ts += 1801
        self.study(dict(BUY, sizePct=5))
        self.assertEqual(self.view()["decisions"][0]["operation"], "加仓")
        self.tick()
        self.ts = stamp(day="2026-06-02")
        self.study(dict(SELL, sizePct=50))
        self.assertEqual(self.view()["decisions"][0]["operation"], "减仓")
        self.assertEqual(self.view()["decisions"][0]["fillStamp"], 0)
        self.assertIsNone(self.view()["decisions"][0]["average"])
        self.tick()
        self.assertEqual(self.view()["decisions"][0]["fillStamp"], self.ts)
        self.assertEqual(self.view()["decisions"][0]["average"], "9.9900")
        self.assertEqual(self.view()["positions"][0]["qty"], 700)
        self.study(SELL)
        self.tick()
        result = self.view()
        self.assertEqual(result["decisions"][0]["operation"], "卖出")
        self.assertFalse(result["positions"])
        self.assertEqual(result["accounts"][0]["realized"], result["accounts"][0]["pnl"])
        self.study(HOLD)
        self.assertNotIn('"thesis"', self.prompt)

    def test_block_if_source_or_model_verification_missing(self):
        self.enable()
        for attr in ("verified", "sources", "web"):
            setattr(self, attr, False)
            self.study()
            setattr(self, attr, True)
            self.assertEqual(self.view()["decisions"][0]["status"], "blocked")
        self.assertFalse(self.view()["orders"])
        self.fetch.assert_not_called()

    def test_never_reuse_after_restart_or_concurrent_consumers(self):
        self.enable()
        self.study(drain=False)
        with research.transaction() as db:
            staged = db.execute("SELECT * FROM paper_queue").fetchone()
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(lambda _: auto.drain(lambda: self.ts), range(4))), 1)
        # Simulate losing only the acknowledgement in the other database.
        with research.transaction(True) as db:
            db.execute("INSERT INTO paper_queue VALUES(?,?)", tuple(staged))
        auto.drain(lambda: self.ts)
        result = self.view()
        self.assertEqual((len(result["orders"]), len(result["decisions"]), len(result["ledger"])), (1, 1, 2))
        self.assertEqual(result["accounts"][0]["frozen"], "9014.00")

    def test_pause_per_account_and_after_partial_fill(self):
        self.enable()
        self.study(BUY, dict(BUY, account="event"))
        self.tick(qty=100)
        result = self.enable(accounts=dict.fromkeys(records.ACCOUNTS, True) | {"free": False})
        self.assertEqual(result["decisions"][0]["status"], "cancelled")
        self.assertEqual(result["accounts"][0]["frozen"], "0.00")
        self.assertEqual(result["positions"][0]["qty"], 100)
        self.assertEqual(self.view("event")["orders"][0]["status"], "partial")
        manual = dict(
            op="place",
            side="buy",
            symbol=PEER,
            account="free",
            price="10",
            qty=100,
            requestId="manual-example-01",
        )
        store.handle(manual, self.ts)
        self.enable(enabled=False)
        self.assertEqual(self.view("event")["decisions"][0]["status"], "cancelled")
        self.assertEqual(self.view()["orders"][0]["status"], "open")
        self.assertEqual(self.view()["orders"][0]["source"], "manual")

    def test_manual_position_exclusion_and_ledger_change_during_research(self):
        self.enable()
        manual = dict(
            op="place",
            side="buy",
            symbol=CODE,
            account="free",
            price="10.01",
            qty=100,
            requestId="manual-example-01",
        )
        self.during = lambda: store.handle(manual, self.ts)
        self.study()
        self.assertIn("研究期间", self.view()["decisions"][0]["note"])
        self.during = None
        self.tick()
        self.study()
        self.assertIn("手动买入", self.view()["decisions"][0]["note"])
        self.assertNotIn('"weightPct"', self.prompt)
        self.assertEqual(len(self.view()["orders"]), 1)

    def test_market_research_and_configuration_races(self):
        self.enable()
        self.study(symbol="00700.HK")
        self.assertNotIn('"paper"', self.prompt)
        self.study(drain=False)
        self.set_cn(False)
        auto.drain(lambda: self.ts)
        self.assertIn("A 股", self.view()["decisions"][0]["note"])
        self.study()
        self.assertNotIn('"paper"', self.prompt)
        self.ts += 1
        self.set_cn(True)
        self.during = lambda: self.enable(maxBuyPct=7)
        self.study()
        self.assertIn("设置", self.view()["decisions"][0]["note"])
        self.during = None
        self.study(dict(BUY, sizePct=5), drain=False)
        self.set_research(False)
        auto.drain(lambda: self.ts)
        self.assertIn("研究设置", self.view()["decisions"][0]["note"])
        self.assertFalse(self.view()["orders"])

    def test_count_tracks_uncapped_buys_and_is_preserved_across_toggles(self):
        self.enable(dailyBuys=1)
        self.assertFalse(self.view()["auto"]["settings"]["dailyLimitEnabled"])
        self.study()
        self.study(dict(BUY, symbol=PEER), symbol=PEER)
        self.assertNotIn("dailyBuys", self.prompt)
        self.assertEqual(self.view()["auto"]["buysToday"], 2)
        self.assertEqual(self.view("trend")["auto"]["buysToday"], 0)
        self.tick()
        self.ts += 1801
        self.enable(dailyLimitEnabled=True)
        self.study()
        self.assertIn("买入笔数", self.view()["decisions"][0]["note"])
        paper = json.loads(self.prompt.split("资料如下。\n")[-1])["paper"]
        by_account = {a["id"]:a for a in paper["accounts"]}
        self.assertEqual(by_account["free"]["buysRemaining"], 0)
        self.assertEqual(by_account["trend"]["buysRemaining"], 1)
        self.enable(dailyLimitEnabled=False)
        self.study()
        self.assertEqual(self.view()["auto"]["buysToday"], 3)
        self.assertEqual(self.view()["decisions"][0]["operation"], "加仓")
        self.ts = stamp(day="2026-06-02")
        self.assertEqual(self.view()["auto"]["buysToday"], 0)

    def test_seventh_order_on_default_policy_is_allowed_without_waiving_other_controls(self):
        self.enable()
        for clock in ("10:00", "10:31", "11:02", "13:00", "13:31", "14:02", "14:33"):
            self.ts = stamp(clock)
            self.study(dict(BUY, sizePct=2))
            self.tick()
        self.assertEqual(self.view()["auto"]["buysToday"], 7)
        self.assertEqual(len(self.view()["fills"]), 7)
        self.study(dict(BUY, sizePct=2))
        self.assertIn("30 分钟", self.view()["decisions"][0]["note"])
        self.assertEqual(self.view()["auto"]["buysToday"], 7)

    def test_sell_decision_uses_volume_weighted_fills_and_latest_quote_time(self):
        self.enable()
        self.study()
        self.tick()
        self.ts = stamp(day="2026-06-02")
        self.study(SELL)
        self.tick(qty=100)
        first = self.view()["decisions"][0]
        self.assertEqual((first["status"],first["average"],first["fillStamp"]), ("partial","9.9900",self.ts))
        self.tick(last=10020)
        final = self.view()["decisions"][0]
        self.assertEqual((final["status"],final["average"],final["fillStamp"]), ("filled","10.0078",self.ts))
        self.assertEqual(self.view()["auto"]["buysToday"], 0)

    def test_legacy_setting_keeps_saved_count_and_old_forms_cannot_flip_switch(self):
        self.enable(dailyLimitEnabled=True, dailyBuys=3)
        with store.transaction(self.ts) as db:
            db.execute("UPDATE auto_control SET settings=json_remove(settings,'$.dailyLimitEnabled')")
        state = self.view()["auto"]
        self.assertFalse(state["settings"]["dailyLimitEnabled"])
        self.assertEqual(state["settings"]["dailyBuys"], 3)
        for enabled in (False, True):
            state = self.enable(dailyLimitEnabled=enabled)["auto"]
            policy = dict(state["settings"], dailyBuys=state["settings"]["dailyBuys"]+1)
            policy.pop("dailyLimitEnabled")
            saved = store.handle(dict(op="autoSettings", account="free", revision=state["revision"],
                                      settings=policy), self.ts)["auto"]["settings"]
            self.assertIs(saved["dailyLimitEnabled"], enabled)
            self.assertEqual(saved["dailyBuys"], policy["dailyBuys"])

    def test_staged_pre_switch_decision_is_not_executed_under_relaxed_rules(self):
        self.enable()
        self.study(drain=False)
        with research.transaction(True) as db:
            db.execute("UPDATE paper_queue SET payload=json_remove(payload,'$.policy.dailyLimitEnabled')")
        self.assertTrue(auto.drain(lambda: self.ts))
        self.assertFalse(self.view()["orders"])
        self.assertIn("设置已变化",self.view()["decisions"][0]["note"])

    def test_price_gap_no_fill_and_daily_quota_not_replenished(self):
        self.enable(dailyLimitEnabled=True, dailyBuys=1)
        self.study()
        self.tick(last=9550)
        self.assertEqual(self.view()["orders"][0]["status"], "cancelled")
        self.assertFalse(self.view()["fills"])
        self.study(dict(BUY, symbol=PEER), symbol=PEER)
        self.assertIn("上限", self.view()["decisions"][0]["note"])

    def test_morning_verification_finishing_after_reopen_cannot_queue_a_lunch_book(self):
        self.ts = stamp("12:59:58")
        self.enable()

        def delayed(symbol):
            self.ts = stamp("13:00")
            return dict(symbol=symbol, stamp=stamp("11:30"), price=10000)

        with patch.object(paper_market, "fetch_morning_close", side_effect=delayed) as fetch:
            self.study()
            self.assertFalse(self.view()["orders"])
            self.assertIn("盘口", self.view()["decisions"][0]["note"])
            self.study()
            self.assertEqual(self.view()["orders"][0]["status"], "open")
            fetch.assert_called_once_with(CODE)

    def test_market_schedule_several_symbols_roll_to_next_session(self):
        self.ts = stamp("15:32")
        self.enable()
        self.set_cn(True)
        # Establish the enabled market before the slot, as for a fresh schedule.
        self.ts = stamp("15:32", day="2026-06-02")
        self.assertTrue(worker.schedule.poll(self.ts))
        self.proposals = [BUY, dict(BUY, symbol=PEER)]
        with patch.object(worker.research_brief, "context", return_value={}):
            self.assertTrue(worker.dispatch(self.stop))
        self.assertTrue(auto.drain(lambda: self.ts))
        data = self.view()
        self.assertEqual(len(data["orders"]), 2, data["decisions"])
        self.assertTrue(all(o["expires"] == stamp("10:00", "2026-06-03") for o in data["orders"]))
        self.ts = stamp("10:00", "2026-06-03")
        self.assertEqual(self.view()["accounts"][0]["frozen"], "0.00")

    def test_no_stale_or_replaced_policy_or_retrospective_order(self):
        self.enable()
        self.study(drain=False)
        self.ts += 121
        auto.drain(lambda: self.ts)
        self.assertIn("超时", self.view()["decisions"][0]["note"])
        self.fetch.assert_not_called()
        self.study()
        self.tick()
        self.study()
        self.assertIn("30 分钟", self.view()["decisions"][0]["note"])

    def test_settings_validation_and_concurrency(self):
        self.enable()
        for update in (
            dict(dailyBuys=True),
            dict(dailyLimitEnabled=1),
            dict(dailyLimitEnabled=None),
            dict(dailyBuys=0),
            dict(dailyBuys=51),
            dict(maxBuyPct=30, maxPositionPct=20),
            dict(accounts={"free": True}),
            dict(enabled=2),
            dict(unlimited=True),
        ):
            with self.assertRaises(ValueError):
                self.enable(**update)
        with self.assertRaises(store.Conflict):
            store.handle(dict(op="autoSettings", account="free", revision=0, settings=records.DEFAULTS), self.ts)
