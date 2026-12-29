"""Synthetic reports and CLI receipts only. No CLI, credentials or network."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import research_codex as runner

CODE, FUND, PEER = "600000.XSHG", "159919.XSHE", "000001.XSHE"
IDS = ["free", "event", "value", "trend"]
POSITION = dict(symbol=CODE, weightPct=12.4, sellable=True, pending=False)
THESIS = dict(thesis="订单增长", invalidIf="合同取消", daysLeft=0)
LIMITS = dict(maxBuyPct=10, maxPositionPct=25, dailyLimitEnabled=False, dailyBuys=6)
REPORT = dict(summary="示例", conclusion="watch", analysis="正在核实", risks="披露延迟", followUp="复查公告",
              sources=[dict(title="示例公告", url="https://example.org/notice")], plans=[])
BUY = dict(account="free", symbol=CODE, action="buy", sizePct=10, limit=10.23, days=7,
           reason="公开合同已中标", invalidIf="公司公告中标作废")
SELL = dict(BUY, action="sell", sizePct=100, days=1)
HOLD = dict(BUY, action="hold", sizePct=0, limit=0, days=365)


def stock(*ids, positions=None):
    accounts = [dict(id=key, positions=positions or [], buysToday=0) for key in ids]
    return dict(symbol=CODE, market="CN", paper=dict(accounts=accounts, **LIMITS))


def uncapped(task):
    return {k:v for k,v in task["paper"].items() if k != "dailyBuys"}


def scheduled(*ids):
    return dict(stock(*ids), symbol="", schedule=dict(phase="pre", at=1780275600, day="2026-06-01"))


def receipt(symbol=CODE, **changes):
    row = dict(type="mcp_tool_call", server="superkline", tool="quote_book", arguments=dict(symbol=symbol),
               status="completed", result=dict(structured_content=dict(ok=True, symbol=symbol)))
    return dict(row, **changes)


class PaperResearch(unittest.TestCase):
    def setUp(self):
        self.report_path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "report.json"

    def parse(self, task, rows, verified=(CODE,)):
        self.report_path.write_text(json.dumps(dict(REPORT, decisions=rows)))
        report = runner._report(self.report_path, task, verified)
        for key, value in REPORT.items():
            self.assertEqual(report[key], value)
        return report

    def job(self, task, rows, *calls):
        started = Mock()

        def offline(args, directory, env, prompt, stop, on_started):
            on_started()
            self.schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
            self.prompt = prompt.decode()
            self.assertIn('model_reasoning_effort="medium"', args)
            self.assertIn("--search", args)
            self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
            self.assertNotIn(CODE, str(args))
            self.assertNotIn("PRIVATE", str(args))
            config = next(arg for arg in args if arg.startswith("mcp_servers."))
            self.assertEqual("--paper" in config, "decisions" in self.schema["properties"])
            if "--paper" in config:
                self.assertIn("paperMinBuyPct", self.prompt)
                self.assertIn("paperLimit", self.prompt)
                self.assertIn("不要机械加仓", self.prompt)
            (directory / "report.json").write_text(json.dumps(dict(REPORT, decisions=rows)))
            events = [dict(type="item.completed", item=item) for item in (*calls, dict(type="web_search"))]
            return b"\n".join(json.dumps(event).encode() for event in events)

        with (patch.object(runner, "_execute", side_effect=offline) as execute,
              patch.object(runner, "_environment", return_value={"PATH": ""}),
              patch.object(runner, "_model", return_value="offline"),
              patch.object(runner.shutil, "which", return_value="/offline")):
            report = runner.run(task, stop=threading.Event(), on_started=started)
        started.assert_called_once_with()
        execute.assert_called_once()
        self.assertEqual(report["webSearches"], 1)
        self.assertEqual(report["reasoningEffort"], "medium")
        return report

    def test_one_job_for_enabled_strategies_and_unchanged_regular_schema(self):
        rows = [BUY, dict(SELL, account="event"), dict(HOLD, account="value"), dict(BUY, account="trend")]
        report = self.job(stock(*IDS, positions=[POSITION]), rows, receipt())
        self.assertEqual(report["decisions"], rows)
        self.assertEqual(report["paperRejected"], [])
        self.assertIn("decisions", self.schema["required"])
        item = self.schema["properties"]["decisions"]["items"]
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(set(item["required"]), BUY.keys())
        self.assertEqual(item["properties"]["symbol"]["enum"], [CODE])
        self.assertEqual(item["properties"]["account"]["enum"], IDS)
        for strategy in ("自由投资", "事件驱动", "中长期投资", "趋势投资"):
            self.assertIn(strategy, self.prompt)
        for task in (dict(market="CN", symbol=CODE), stock(), dict(stock("free"), symbol="000300.XSHG"),
                     dict(stock("free"), symbol="00700.HK", market="HK"),
                     dict(stock("free"), symbol="AAPL.US", market="US")):
            report = self.job(task, rows, receipt(task["symbol"]))
            self.assertEqual(self.schema, runner._SCHEMA)
            self.assertNotIn("decisions", self.schema["properties"])
            self.assertNotIn("decisions", report)
            self.assertNotIn("paperRejected", report)
            self.assertNotIn("paper", self.prompt)

    def test_report_and_virtual_decisions_have_distinct_instructions_for_both_scopes(self):
        for task in (stock(*IDS), scheduled(*IDS)):
            with self.subTest(symbol=task["symbol"]):
                text = runner._prompt(task).decode()
                shared, simulation = text.split("【独立模拟决策】")
                roles, payload = simulation.split("资料如下。\n")
                self.assertIn("禁止调用交易接口或执行真实交易", shared)
                self.assertIn("仅在 plans 内", shared)
                self.assertNotIn("不交易", shared)
                self.assertNotIn("模拟买入", shared)
                self.assertIn("模拟买入 buy", roles)
                self.assertIn("出现什么可核实信号", roles)
                self.assertIn("同一标的可被多个策略选中", roles)
                self.assertIn("相同时段", roles)
                self.assertIn("无需等待新公告", roles)
                self.assertIn("利润兑现前", roles)
                self.assertIn("安全边际", roles)
                self.assertEqual(json.loads(payload)["paper"], uncapped(task))
                self.assertIn("不限制每日模拟买入笔数", roles)
                self.assertNotIn("dailyBuys", text)
                self.assertEqual(text.count("资料如下。"), 1)
                normal = runner._prompt({k:v for k,v in task.items() if k != "paper"}).decode()
                self.assertNotIn("模拟决策", normal)
                self.assertNotIn("decisions", normal)

    def test_limit_context_recomputes_each_account_allowance_without_negative_counts(self):
        task = scheduled("free", "probe")
        paper = task["paper"]
        paper["dailyLimitEnabled"] = True
        paper["accounts"][0].update(buysToday=2, buysRemaining="PRIVATE")
        paper["accounts"][1].update(buysToday=8)
        text = runner._prompt(task).decode()
        self.assertNotIn("PRIVATE", text)
        self.assertIn("买入提议不得超过各自的 buysRemaining", text)
        data = json.loads(text.split("资料如下。\n")[-1])["paper"]
        self.assertTrue(data["dailyLimitEnabled"])
        self.assertEqual(data["dailyBuys"], 6)
        self.assertEqual([(a["buysToday"], a["buysRemaining"]) for a in data["accounts"]], [(2,4),(8,0)])
        paper["dailyLimitEnabled"] = False
        text = runner._prompt(task).decode()
        self.assertNotIn("dailyBuys", text)
        self.assertNotIn("buysRemaining", text)
        self.assertEqual([a["buysToday"] for a in runner._paper_context(task)["accounts"]], [2,8])

    def test_probe_role_is_opt_in_and_cannot_bypass_initial_or_global_limits(self):
        first = dict(BUY, account="probe", sizePct=5)
        self.assertNotIn("进攻试仓", runner._prompt(stock(*IDS)).decode())
        self.assertEqual(set(IDS + ["probe"]), runner.paper_records.ACCOUNTS.keys())
        self.assertEqual(runner._STRATEGIES.keys(), runner.paper_records.ACCOUNTS.keys())
        for task in (stock(*IDS, "probe"), scheduled(*IDS, "probe")):
            self.assertIn("进攻试仓", runner._prompt(task).decode())
            self.assertEqual(self.parse(task, [first])["decisions"], [first])
            self.assertFalse(self.parse(task, [dict(first, sizePct=6)])["decisions"])
            task["paper"]["maxBuyPct"] = 2
            self.assertFalse(self.parse(task, [first])["decisions"])
        held = stock("probe", positions=[POSITION])
        add = dict(first, sizePct=8)
        self.assertEqual(self.parse(held, [add])["decisions"], [add])
        self.assertFalse(self.parse(held, [dict(first, sizePct=11)])["decisions"])

    def test_payload_only_contains_simulation_allowlist_and_matching_inventory(self):
        position = dict(POSITION, **THESIS, cost="PRIVATE_COST", qty="PRIVATE_SIZE", label="PRIVATE_TAG")
        task = stock("event", "PRIVATE_ACCOUNT", positions=[position, dict(position, symbol=FUND),
                     dict(position, symbol="AAPL.US"), dict(position, symbol="PRIVATE_CODE"), None])
        task["paper"].update(name="PRIVATE_NAME", token="PRIVATE_KEY", cash="PRIVATE_CASH")
        task["paper"]["accounts"][0].update(address="PRIVATE_ADDRESS")
        text = runner._prompt(task).decode()
        self.assertNotIn("PRIVATE", text)
        self.assertNotIn("自由投资", text)
        data = json.loads(text.split("资料如下。\n")[-1])
        self.assertEqual(data["paper"], uncapped(stock("event", positions=[dict(POSITION, **THESIS)])))
        for change in (dict(thesis="https://example.org"), dict(invalidIf="<bad>"), dict(daysLeft=-1),
                       dict(thesis="算" * 301), dict(daysLeft=True)):
            task = stock("event", positions=[dict(position, **change)])
            self.assertEqual(runner._paper_context(task), uncapped(stock("event", positions=[POSITION])))

    def test_invalid_context_cannot_enable_simulation_or_break_core_research(self):
        for value in (None, {}, [], dict(LIMITS, accounts="PRIVATE"), stock("unknown")["paper"],
                      stock(["free"])["paper"], dict(stock("free")["paper"], maxBuyPct=True),
                      dict(stock("free")["paper"], maxPositionPct=9), dict(stock("free")["paper"], dailyBuys=51),
                      dict(stock("free")["paper"], dailyLimitEnabled=1),
                      dict(LIMITS, accounts=[dict(id="free", positions=[], buysToday="PRIVATE")])):
            task = dict(market="CN", symbol=CODE, paper=value)
            self.assertNotIn("paper", runner._prompt(task).decode())
            self.assertEqual(self.parse(task, [BUY]), REPORT)
        task = stock("free")
        task["paper"].update(maxBuyPct=30, maxPositionPct=100, dailyBuys=50)
        self.assertEqual(runner._paper_context(task), uncapped(task))
        self.assertEqual(self.parse(task, [dict(BUY, sizePct=30)])["paperRejected"], [])

    def test_exact_successful_public_quote_required_even_for_primary_stock(self):
        # A matching argument already suffices for the legacy research report.
        # It must not authorize a simulated order without a matching receipt.
        for item in (receipt(result={}), receipt(result=dict(structuredContent=dict(ok=True, symbol=PEER))),
                     receipt(result=dict(isError=True)), receipt(server="other"), receipt(status="failed"),
                     receipt(tool="news"), receipt(result=dict(structuredContent=dict(ok=False, symbol=CODE)))):
            report = self.job(stock("free"), [BUY], receipt(result={}), item)
            self.assertEqual(report["summary"], REPORT["summary"])
            self.assertEqual(report["decisions"], [])
            self.assertIn("回执", report["paperRejected"][0]["reason"])
        report = self.job(stock("free"), [BUY], receipt(tool="candles", arguments=dict(symbol="600000.SH")))
        self.assertEqual(report["decisions"], [BUY])

    def test_market_independent_caps_and_quote_scope(self):
        fund = dict(BUY, symbol=FUND, limit=3.127)
        third = dict(BUY, symbol=PEER)
        other = dict(third, account="trend")
        disabled = dict(fund, account="event")
        unverified = dict(BUY, account="trend", symbol="688001.XSHG")
        index = receipt(tool="market", arguments=dict(section="indices"), result=dict(structured_content=dict(
            ok=True, items=[dict(market="CN", symbol="000300.XSHG", close=3100)])))
        task = scheduled("free", "trend")
        report = self.job(task, [BUY, fund, third, other, unverified, disabled, dict(BUY, symbol="AAPL.US")],
                          index, receipt(), receipt(FUND), receipt(PEER), receipt("AAPL.US"))
        item = self.schema["properties"]["decisions"]["items"]
        self.assertEqual(item["properties"]["account"]["enum"], ["free", "trend"])
        self.assertNotIn("enum", item["properties"]["symbol"])
        self.assertEqual(report["decisions"], [BUY, fund, other])
        self.assertEqual([r["symbol"] for r in report["paperRejected"]], [PEER, unverified["symbol"]])
        self.assertEqual(self.job(task, [], index)["paperRejected"], [])

    def test_duplicate_invalidates_entire_pair_and_never_echoes_rejected_text(self):
        other = dict(HOLD, account="trend")
        for conflict in (SELL, HOLD, dict(BUY, sizePct="PRIVATE"), dict(BUY, symbol="600000.SH")):
            report = self.parse(stock("free", "trend"), [BUY, other, conflict])
            self.assertEqual(report["decisions"], [other])
            self.assertEqual(len(report["paperRejected"]), 1)
            self.assertIn("重复", report["paperRejected"][0]["reason"])
            self.assertNotIn("PRIVATE", str(report))

    def test_invalid_decisions_isolated_and_no_made_up_hold(self):
        for fields in (dict(action="transfer"), dict(action=[]), dict(sizePct=0), dict(sizePct=11),
                       dict(sizePct=True), dict(limit=10.231), dict(limit=0), dict(limit="10.23"),
                       dict(limit=float("nan")), dict(limit=float("inf")), dict(days=0), dict(days=366),
                       dict(days=True), dict(reason="x"), dict(reason="测" * 301), dict(invalidIf=""),
                       dict(invalidIf="http://PRIVATE"), dict(extra="PRIVATE"), dict(action="hold")):
            report = self.parse(stock("free"), [dict(BUY, **fields)])
            self.assertEqual(report["decisions"], [])
            self.assertEqual(len(report["paperRejected"]), 1)
            self.assertNotIn("PRIVATE", str(report))
        for rows in (None, "PRIVATE", [], [None, {}, dict(BUY, account=[]), dict(BUY, symbol=[])]):
            report = self.parse(stock("free"), rows)
            self.assertEqual(report["decisions"], [])
            self.assertEqual(len(report["paperRejected"]), 1)
        report = self.parse(stock("free"), [dict(BUY, symbol=PEER)], (CODE, PEER))
        self.assertEqual(report["decisions"], [])
        self.assertEqual({r["symbol"] for r in report["paperRejected"]}, {CODE, PEER})

    def test_position_and_price_constraints(self):
        for row, pos in ((SELL, []), (SELL, [dict(POSITION, sellable=False)]),
                         (dict(SELL, sizePct=101), [POSITION]), (BUY, [dict(POSITION, weightPct=15.1)]),
                         (BUY, [dict(POSITION, pending=True)]), (SELL, [dict(POSITION, pending=True)]),
                         (dict(HOLD, limit=1), [POSITION]), (dict(HOLD, sizePct=1), [POSITION])):
            self.assertEqual(self.parse(stock("free", positions=pos), [row])["decisions"], [])
        task = stock("free", positions=[dict(POSITION, pending=True)])
        self.assertEqual(self.parse(task, [HOLD])["decisions"], [HOLD])
        fund = dict(BUY, symbol=FUND, limit=3.1234)
        self.assertEqual(self.parse(scheduled("free"), [fund], (FUND,))["decisions"], [])
