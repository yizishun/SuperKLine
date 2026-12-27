"""Exercise the CLI boundary with synthetic input. Never run the real CLI or MCP."""
import json
import os
import sys
import tempfile
import threading
import tomllib
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import research_codex as runner

SYMBOL = "600000.XSHG"
TASK = dict(symbol=SYMBOL, name="PRIVATE_NAME", market="CN", reason="PRIVATE_REASON",
            leads=[dict(kind="market", rule="move", stamp=100, title="PRIVATE_WATCH", price=10.4, base=10,
                        change=4, cost="PRIVATE_COST", source="PRIVATE_SOURCE"),
                   dict(kind="news", stamp=101, title="公开新闻", eventId="PRIVATE_ID")],
            history=[dict(time=95, summary="尚无新公告", conclusion="skip", note="PRIVATE_NOTE")])
REPORT = dict(summary="测试摘要", conclusion="watch", analysis="尚无法确认异动原因。", risks="数据延迟",
              followUp="检查公告", sources=[dict(title="示例公告", url="https://example.org/notice")])
TOOL = dict(type="mcp_tool_call", tool="candles", server="superkline", arguments={"symbol": SYMBOL},
            status="completed", error=None)
LIMITS = dict(markets=["CN"], related=2, days=7, maxDays=30, news=True, immediate=True)
LATER = dict(kind="time", value=3, upper=0, text="", keywords=[])
NEWS = dict(kind="news", value=0, upper=0, text="新项目完成验收", keywords=["项目 验收"])
PLAN = dict(symbol=SYMBOL, name="示例证券", reason="等待项目进展", action="watch", days=0, conditions=[LATER, NEWS])
PEER = dict(PLAN, symbol="000001.XSHE", name="关联示例", action="research")


def scheduled(market="CN", phase="pre"):
    hour = {"pre": 9, "noon": 12, "post": 17}[phase]
    when = datetime(2026, 6, 1, hour, tzinfo=runner.scan_store.ZONES[market])
    schedule = dict(phase=phase, at=int(when.timestamp()), day=when.date().isoformat())
    return dict(TASK, symbol="", market=market, schedule=schedule, watchLimits=dict(LIMITS, markets=[market]))


def indices(market="CN", symbol="000300.XSHG", price=3100):
    row = dict(market=market, symbol=symbol, close=price)
    return dict(TOOL, tool="market", arguments=dict(section="indices"),
                result=dict(structured_content=dict(ok=True, items=[row])))


def events(*items):
    rows = [dict(type="item.completed", item=item) for item in items]
    rows.append(dict(type="turn.completed", usage=dict(input_tokens=46, cached_input_tokens=23, output_tokens=19)))
    return b"\n".join(json.dumps(e).encode() for e in rows)


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stop = threading.Event()
        self.started = Mock()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME":str(self.tmp)}, clear=True))

    def test_launchd_and_mcp_scope(self):
        with patch.dict(os.environ, {"PATH":"/usr/bin", "OPENAI_API_KEY":"PRIVATE_VALUE", "CODEX_THREAD_ID":"secret"}):
            env = runner._environment()
        self.assertIn("/opt/homebrew/bin", env["PATH"].split(os.pathsep))
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_THREAD_ID", env)
        (self.tmp / "config.toml").write_text('model = "example-model"\nmodel_reasoning_effort = "high"')
        with patch.object(runner.shutil, "which", return_value="/bin/test-codex"):
            cmd = runner._command(self.tmp, runner._model(), env)
        self.assertIn("example-model", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox")+1], "read-only")
        self.assertEqual(cmd[cmd.index("-a")+1], "never")
        self.assertIn('--ignore-user-config', cmd)
        self.assertIn('--ephemeral', cmd)
        self.assertIn('--search', cmd)
        self.assertIn('model_reasoning_effort="medium"', cmd)
        for feature in ("shell_tool", "view_image", "unified_exec", "hooks", "plugins", "apps", "computer_use"):
            self.assertEqual(cmd[cmd.index(feature)-1], "--disable")
        config = tomllib.loads(next(s for s in cmd if s.startswith("mcp_servers.")))
        spec = config["mcp_servers"]["superkline"]
        self.assertTrue(spec["required"])
        self.assertEqual(spec["args"][-1], "--research")
        self.assertIn("candles", spec["enabled_tools"])
        for name in ("portfolio", "position_details", "current_chart", "events", "market_signals"):
            self.assertNotIn(name, spec["enabled_tools"])
        self.assertNotIn(SYMBOL, str(cmd))
        self.assertEqual(cmd[-1], "-")
        self.assertEqual(json.loads((self.tmp / "schema.json").read_text()), runner._SCHEMA)

    def test_prompt_only_sends_public_data(self):
        text = runner._prompt(TASK).decode()
        for allowed in ("公开新闻", SYMBOL, "尚无新公告", '"price": 10.4'):
            self.assertIn(allowed, text)
        self.assertNotIn("PRIVATE", text)
        with self.assertRaises(runner.ResearchError):
            runner._prompt(dict(TASK, symbol=SYMBOL + ";echo X"))

    def test_prompt_carries_public_watch_context_and_strips_local_metadata(self):
        observation = dict(PLAN, conditions=[dict(NEWS, label="PRIVATE_LABEL")], note="PRIVATE_NOTE",
                           sourceSymbol=PEER["symbol"], until=12345, name="PRIVATE_NAME")
        limits = dict(LIMITS, markets=["CN", "PRIVATE_CODE"], account="PRIVATE_ACCOUNT")
        lead = dict(kind="watch", stamp=100, title="项目通过验收", source="PRIVATE_SOURCE", watchId="PRIVATE_ID")
        text = runner._prompt(dict(TASK, leads=[lead], observation=observation, watchLimits=limits)).decode()
        self.assertNotIn("PRIVATE", text)
        payload = json.loads(text[len(runner._INSTRUCTION):])
        self.assertEqual(payload["watchLimits"], LIMITS)
        self.assertEqual(payload["leads"], [dict(stamp=100, trigger=lead["title"])])
        self.assertEqual(payload["observation"], dict(symbol=SYMBOL, conditions=[NEWS], reason=PLAN["reason"],
                                                      sourceSymbol=PEER["symbol"], until=12345))

    def test_schedule_uses_each_exchange_day_and_phase_without_account_or_watch_labels(self):
        for market, code in (("CN", SYMBOL), ("HK", "00700.HK"), ("US", "AAPL.US")):
            for phase in ("pre", "noon", "post"):
                task = scheduled(market, phase)
                task["watchLimits"].update(markets=["CN", "HK", "US"], token="PRIVATE_TOKEN")
                other = SYMBOL if market != "CN" else "00700.HK"
                candidate = dict(symbol=code, stamp=100, change=3, rule="rise", priority="PRIVATE_HOLDING")
                headline = dict(symbol=code, stamp=102, title="新项目进展", ref="PRIVATE_ID")
                task["schedule"].update(
                    observations=[code, other, code, "PRIVATE_LABEL", {"name":"PRIVATE_NAME"}],
                    candidates=[candidate, dict(candidate, symbol=other), dict(candidate, change=float("nan")),
                                dict(candidate, rule="move")],
                    headlines=[headline, dict(headline, title="https://example.org/PRIVATE_URL"),
                               dict(headline, symbol=other, title="PRIVATE_OTHER")],
                    account="PRIVATE_ACCOUNT")
                raw = runner._prompt(task).decode()
                self.assertIn(runner._MARKETS[market], raw)
                self.assertIn(runner._PHASES[phase], raw)
                self.assertNotIn("PRIVATE", raw)
                data = json.loads(raw.split("资料如下。\n")[-1])
                self.assertEqual(data["market"], market)
                self.assertEqual(data["zone"], str(runner.scan_store.ZONES[market]))
                self.assertEqual(data["watchLimits"]["markets"], [market])
                self.assertEqual(data["schedule"]["phase"], phase)
                self.assertEqual(data["schedule"]["day"], "2026-06-01")
                self.assertEqual(data["schedule"]["symbols"], [code])
                self.assertEqual(data["schedule"]["candidates"], [dict(symbol=code, stamp=100, change=3, rule="rise")])
                self.assertEqual(data["schedule"]["headlines"], [dict(symbol=code, stamp=102, title="新项目进展")])
                self.assertNotIn("leads", data)
                self.assertIn("尚无新公告", raw)

    def test_invalid_market_task_rejected_before_billing(self):
        task = scheduled("US", "post")
        for invalid in (dict(task, symbol=SYMBOL), dict(task, market="unknown"),
                        dict(task, schedule=dict(task["schedule"], at=True)),
                        dict(task, schedule=dict(task["schedule"], phase="PRIVATE_VALUE")),
                        dict(task, schedule=dict(task["schedule"], day="2026-06-02"))):
            with patch.object(runner, "_command", side_effect=AssertionError), self.assertRaises(runner.ResearchError):
                runner.run(invalid, stop=self.stop, on_started=self.started)
        self.started.assert_not_called()

    def test_market_receipts_must_include_target_data_or_matching_target_quote(self):
        breadth = dict(ok=True, scope="沪深 A 股", up=11, down=5, date="2026-06-01")
        counts = dict(TOOL, tool="market", arguments=dict(section="breadth"), result=dict(structuredContent=breadth))
        map_detail = dict(ok=True, scope="沪深 A 股", breadth=breadth, date="2026-06-01")
        heat = dict(counts, arguments=json.dumps(dict(section="map")),
                    result=dict(content=[dict(type="text", text=json.dumps(map_detail))]))
        quote = dict(TOOL, result=dict(structured_content=dict(ok=True, symbol=SYMBOL)))
        for item in (indices(), counts, heat, quote):
            self.assertEqual(runner._statistics(events(item), "", market="CN")["mcpCalls"], 1)
            with self.assertRaises(runner.ResearchError):
                runner._statistics(events(item), "", market="HK")
        for item in (indices("HK", "100.HSI"), indices("CN", "100.HSI"), indices(price=None),
                     indices(price=float("nan")), dict(indices(), status="failed"), dict(indices(), server="other"),
                     dict(counts, result=dict(structured_content=dict(ok=True))),
                     dict(counts, result=dict(isError=True, structured_content=breadth)),
                     dict(indices(), arguments=dict(index_symbol="100.HSI")), TOOL,
                     dict(quote, arguments=dict(symbol="ABC.US")), dict(type="agent_message", text=str(quote))):
            with self.subTest(item=item), self.assertRaises(runner.ResearchError) as error:
                runner._statistics(events(item), "", market="CN")
            self.assertEqual(error.exception.code, "mcp")
        with self.assertRaises(runner.ResearchError):
            runner._statistics(events(indices()), SYMBOL)

    def test_schedule_plans_remain_within_market_and_capability(self):
        task = scheduled()
        task["watchLimits"]["markets"] += ["HK", "US"]
        foreign = dict(PLAN, symbol="AAPL.US")
        extra = dict(PLAN, symbol="000002.XSHE")
        verified = {p["symbol"] for p in (PLAN, PEER, foreign, extra)}
        self.assertEqual(runner._plans([foreign, PLAN, PEER], task, verified), [PLAN, PEER])
        self.assertEqual(runner._plans([PLAN, PEER, extra], task, verified), [PLAN, PEER])
        self.assertEqual(runner._plans([dict(PLAN, action="stop", conditions=[])], task, verified), [])
        task["watchLimits"].update(related=1, immediate=False)
        self.assertEqual(runner._plans([PEER, PLAN, extra], task, verified), [PLAN])
        task.pop("watchLimits")
        self.assertEqual(runner._plans([PLAN, PEER], task, verified), [])

    def test_plan_conditions_and_bounds(self):
        for kind, value, upper in (("price_above", 10, 0), ("price_below", 9, 0), ("price_range", 9, 11),
                                   ("rise", 3, 0), ("fall", 2.1, 0), ("volume", 2, 0), ("time", 3, 0)):
            plan = dict(PLAN, conditions=[dict(LATER, kind=kind, value=value, upper=upper)])
            self.assertEqual(runner.validate_plan(plan), plan)
        risk = dict(PLAN, conditions=[dict(NEWS, kind="risk", keywords=["项目  终止"])])
        self.assertEqual(runner.validate_plan(risk)["conditions"][0]["keywords"], ["项目 终止"])
        invalid = [None, dict(LATER, kind="unknown"), dict(LATER, value=0), dict(LATER, value=2.5),
                   dict(LATER, kind="price_range", upper=2), dict(LATER, kind="volume", value=True),
                   dict(LATER, kind="fall", value=-5), dict(LATER, kind="rise", value=float("inf")),
                   dict(LATER, kind="rise", upper=float("nan")), dict(NEWS, text=""), dict(NEWS, keywords=[]),
                   dict(NEWS, keywords=["https://example.com"]), dict(NEWS, keywords=["123456789"]),
                   dict(NEWS, keywords=["一二", "二三", "三四", "四五"]), dict(NEWS, surprise=True)]
        for condition in invalid:
            with self.subTest(condition=condition), self.assertRaises(runner.ResearchError):
                runner.validate_plan(dict(PLAN, conditions=[condition]))
        for changes in (dict(symbol="bad"), dict(days=True), dict(days=2), dict(days=61), dict(action="buy"),
                        dict(reason=""), dict(conditions=[]), dict(conditions=[LATER]*5), dict(extra="value")):
            with self.subTest(changes=changes), self.assertRaises(runner.ResearchError):
                runner.validate_plan(dict(PLAN, **changes))

    def test_optional_plans_do_not_break_old_or_otherwise_valid_reports(self):
        path = self.tmp / "result.json"
        path.write_text(json.dumps(REPORT))
        self.assertEqual(runner._report(path), REPORT)
        for plans in [None, "unexpected", [None, PLAN], [dict(PLAN, action="trade"), PLAN]]:
            path.write_text(json.dumps(dict(REPORT, plans=plans)))
            report = runner._report(path, dict(TASK, watchLimits=LIMITS))
            self.assertEqual(report["summary"], REPORT["summary"])
            self.assertIn("已忽略", report["risks"])
            self.assertEqual(report["plans"], [PLAN] if isinstance(plans, list) else [])

    def test_market_opt_in_depth_and_news_constraints(self):
        def plans(rows, **kwargs):
            return runner._plans(rows, dict(TASK, watchLimits=dict(LIMITS, **kwargs)), {PEER["symbol"], "ABC.US"})
        stop = dict(PLAN, action="stop", conditions=[])
        self.assertEqual(plans([stop, PEER]), [stop, PEER])
        self.assertEqual(plans([PLAN, PEER, PEER]), [PLAN, PEER])
        self.assertEqual(plans([PLAN, PEER], related=0), [PLAN])
        self.assertEqual(plans([PLAN, PEER], immediate=False), [PLAN])
        self.assertEqual(plans([PLAN], news=False), [])
        self.assertEqual(plans([PLAN], markets=[]), [])
        self.assertEqual(plans([dict(PEER, symbol="ABC.US")]), [])
        self.assertEqual(plans([dict(PLAN, action="research"), dict(stop, symbol=PEER["symbol"])]), [])
        self.assertEqual(plans([dict(PLAN, days=31), dict(PLAN, conditions=[dict(LATER, value=10)])]), [])
        self.assertEqual(runner._plans([PLAN, PEER], TASK, {PEER["symbol"]}), [])

    def test_related_plans_require_matching_successful_quote_receipt(self):
        task = dict(TASK, watchLimits=LIMITS)
        alias = "000001.SZ"
        detail = dict(ok=True, symbol=PEER["symbol"])
        lookup = dict(TOOL, tool="quote_book", arguments=dict(symbol=alias))
        for response, expected in (
                ({"structured_content": detail}, [PEER]),
                ({"structuredContent": detail}, [PEER]),
                ({"content": [dict(type="text", text=json.dumps(detail))]}, [PEER]),
                ({"structuredContent": dict(detail, ok=False)}, []),
                ({"structuredContent": dict(detail, symbol=SYMBOL)}, []),
                ({"structuredContent": detail, "isError": True}, []),
                ({}, [])):
            verified = set()
            runner._statistics(events(TOOL, dict(lookup, result=response)), SYMBOL, verified)
            self.assertEqual(runner._plans([PEER], task, verified), expected)

    def test_result_validation(self):
        path = self.tmp / "result.json"
        for body in [dict(REPORT, summary=""), dict(REPORT, unknown="something"),
                     dict(REPORT, conclusion="buy"), dict(REPORT, analysis="x"*11000)]:
            path.write_text(json.dumps(body))
            with self.assertRaises(runner.ResearchError):
                runner._report(path)
        for url in ("javascript:alert(0)", "file:///tmp/x", "http://example.org", "https://localhost/path",
                    "https://127.0.0.1","https://a.b.local","https://user:password@example.org","https://[::1]"):
            with self.subTest(url=url), self.assertRaises(runner.ResearchError):
                runner._source(dict(title="test", url=url))

    def test_count_completed_tools_only_and_require_matching_mcp(self):
        for item in (dict(TOOL, server="other"), dict(TOOL, tool="sector"), dict(TOOL, status="failed"),
                     dict(TOOL, result={"structured_content": {"ok":False}}),
                     dict(TOOL, arguments={"symbol":"ABC.US"}), dict(type="agent_message", text=str(TOOL))):
            with self.assertRaises(runner.ResearchError) as error:
                runner._statistics(events(item), SYMBOL)
            self.assertEqual(error.exception.code, "mcp")
        stats = runner._statistics(events(TOOL, dict(TOOL, tool="news"), dict(type="web_search")), SYMBOL)
        self.assertEqual(stats, dict(mcpCalls=2, webSearches=1, inputTokens=46, cachedInputTokens=23, outputTokens=19))

    def launch(self, code, task=TASK):
        def mock(directory, model, env):
            self.cwd = directory
            return [sys.executable, "-I", "-c", code]
        with patch.object(runner, "_command", side_effect=mock):
            return runner.run(task, stop=self.stop, on_started=self.started)

    def test_process_admits_only_verified_peer_plan_with_no_additional_calls(self):
        other = dict(PEER, symbol="000002.XSHE")
        report = dict(REPORT, plans=[PLAN, PEER, other])
        lookup = dict(TOOL, arguments=dict(symbol=PEER["symbol"]),
                      result=dict(structured_content=dict(ok=True, symbol=PEER["symbol"])))
        log = events(TOOL, lookup, {"type":"web_search"})
        data = self.launch("import sys, pathlib\n"
                           "assert b'watchLimits' in sys.stdin.buffer.read()\n"
                           f"pathlib.Path('report.json').write_text({json.dumps(report)!r})\n"
                           f"sys.stdout.buffer.write({log!r})", dict(TASK, watchLimits=LIMITS))
        self.started.assert_called_once_with()
        self.assertEqual(data["plans"], [PLAN, PEER])
        self.assertEqual(data["mcpCalls"], 2)
        self.assertIn("已忽略", data["risks"])

    def test_scheduled_process_can_conclude_no_opportunity_without_choosing_a_stock(self):
        log = events(indices("US", "100.SPX"), {"type":"web_search"})
        report = dict(REPORT, conclusion="skip", plans=[])
        data = self.launch("import sys, pathlib\n"
                           "assert b'America/New_York' in sys.stdin.buffer.read()\n"
                           f"pathlib.Path('report.json').write_text({json.dumps(report)!r})\n"
                           f"sys.stdout.buffer.write({log!r})", scheduled("US", "post"))
        self.started.assert_called_once_with()
        self.assertEqual(data["reasoningEffort"], "medium")
        self.assertEqual(data["plans"], [])
        self.assertEqual(data["conclusion"], "skip")

    def test_scheduled_process_only_admits_verified_same_market_plans(self):
        foreign = dict(PLAN, symbol="AAPL.US")
        report = dict(REPORT, plans=[foreign, PLAN, PEER])
        receipts = [dict(TOOL, arguments=dict(symbol=code), result=dict(structuredContent=dict(ok=True, symbol=code)))
                    for code in (foreign["symbol"], PEER["symbol"])]
        log = events(indices(), *receipts, {"type":"web_search"})
        data = self.launch("import sys, pathlib\n"
                           "sys.stdin.buffer.read()\n"
                           f"pathlib.Path('report.json').write_text({json.dumps(report)!r})\n"
                           f"sys.stdout.buffer.write({log!r})", scheduled())
        self.started.assert_called_once_with()
        self.assertEqual(data["plans"], [PEER])
        self.assertEqual(data["mcpCalls"], 3)
        self.assertEqual(data["webSearches"], 1)
        self.assertIn("已忽略", data["risks"])

    def test_process_stdio_stats_and_ephemeral_cleanup(self):
        log = events(TOOL, {"type":"web_search"})
        data = self.launch("import sys, pathlib\n"
                           "assert b'600000.XSHG' in sys.stdin.buffer.read()\n"
                           f"pathlib.Path('report.json').write_text({json.dumps(REPORT)!r})\n"
                           f"sys.stdout.buffer.write({log!r})")
        self.started.assert_called_once_with()
        self.assertEqual(data["reasoningEffort"], "medium")
        self.assertEqual(data["webSearches"], 1)
        self.assertEqual(data["mcpCalls"], 1)
        self.assertEqual(data["sources"], REPORT["sources"])
        self.assertFalse(self.cwd.exists())

    def test_start_error_and_stopped_job_spend_no_calls(self):
        with patch.object(runner.shutil, "which", return_value=None):
            with self.assertRaises(runner.ResearchError) as error:
                runner.run(TASK, stop=self.stop, on_started=self.started)
            self.assertEqual(error.exception.code, "missing")
        self.stop.set()
        with self.assertRaises(runner.ResearchError) as error:
            runner.run(TASK, stop=self.stop, on_started=self.started)
        self.assertEqual(error.exception.code, "stopped")
        self.started.assert_not_called()

    def test_provider_diagnostic_stays_private_no_replay(self):
        with self.assertRaises(runner.ResearchError) as error:
            self.launch("import sys;sys.exit('401 Unauthorized PRIVATE_VALUE')")
        self.started.assert_called_once_with()
        self.assertEqual(error.exception.code, "auth")
        self.assertNotIn("PRIVATE", str(error.exception))
        self.assertFalse(self.cwd.exists())

    def test_timeout_terminates_group_no_replay(self):
        with patch.object(runner, "_TIMEOUT", 0), patch.object(os, "killpg", wraps=os.killpg) as kill:
            with self.assertRaises(runner.ResearchError) as error:
                self.launch("import time;time.sleep(15)")
            self.assertTrue(kill.called)
        self.started.assert_called_once_with()
        self.assertEqual(error.exception.code, "timeout")
        self.assertFalse(self.cwd.exists())
