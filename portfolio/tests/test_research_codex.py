"""Exercise the CLI boundary with synthetic input. Never run the real CLI or MCP."""
import json
import os
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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

    def launch(self, code):
        def mock(directory, model, env):
            self.cwd = directory
            return [sys.executable, "-I", "-c", code]
        with patch.object(runner, "_command", side_effect=mock):
            return runner.run(TASK, stop=self.stop, on_started=self.started)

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
