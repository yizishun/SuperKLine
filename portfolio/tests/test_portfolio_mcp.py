"""No personal account, native credentials, external service or AI required."""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
try:
    import mcp
except ModuleNotFoundError:
    raise unittest.SkipTest("Use the panel's Python runtime to test the MCP transport.")

import httpx
import holdings
import portfolio_mcp as bridge
import readonly_api as api
from readonly_schema import QUERIES


class LocalQueries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = self.home / "synthetic.sqlite"
        for name, value in (("DATABASE", self.db), ("HOME", self.home)):
            mock = patch.object(holdings, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.origin = "http://127.0.0.1:50003"
        # Importing panel selects a memory-only credential store. Isolate that
        # selection from other clients' tests and do not start its lifespan.
        with patch.dict(os.environ):
            import panel
        self.app = panel.application("127.0.0.1:50003", "/fake/")
        self.headers = {"Origin": self.origin, "X-Portfolio-Client": "readonly-mcp"}

    def query(self, tool, **args):
        async def post():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=self.origin) as client:
                return await client.post("/fake/read/" + tool, json=args, headers=self.headers)
        return asyncio.run(post())

    def seed(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE statements(broker TEXT, end TEXT);
                CREATE TABLE holdings(broker TEXT, as_of TEXT, symbol TEXT, name TEXT, currency TEXT,
                    qty INTEGER, cost TEXT, price TEXT, market_value TEXT, pnl TEXT);
                INSERT INTO statements VALUES('huatai','2025-09-05');
                INSERT INTO holdings VALUES('huatai','2025-09-05','600000.XSHG','样例','CNY',
                    12345,'2.5','3','37035','6172.5');
            """)

    def test_portfolio_mask_and_opt_in(self):
        self.assertFalse(self.query("portfolio").json()["ok"])
        self.assertFalse(self.db.exists())
        self.seed()
        before = self.db.read_bytes()
        a = self.query("portfolio").json()
        self.assertEqual(a["as_of"], "2025-09-05")
        self.assertEqual(a["items"], [dict(name="样例", symbol="600000.XSHG", weight=100)])
        self.assertEqual(a["valuation"], "statement")
        self.assertEqual(self.query("position_details").status_code, 403)
        (self.home / "mcp-position-details.enabled").touch()
        detail = self.query("position_details").json()["items"][0]
        self.assertEqual((detail["qty"], detail["cost"]), (12345, "2.5"))
        self.assertEqual(self.db.read_bytes(), before)

    def test_exposure_does_not_leak_amounts(self):
        self.seed()
        with patch.object(api.exposure, "_public_data", AsyncMock(return_value={})):
            data = self.query("portfolio", section="exposure").json()
        self.assertEqual(data["stocks"][0]["weight"], 100)
        for word in ("value", "qty", "total", "37035", "pnl", "12345"):
            self.assertNotIn(word, json.dumps(data["stocks"]))

    def test_rejects_side_effects_and_ambiguous_symbols(self):
        for name in ("import", "action", "news_analyze", "news_events", "read_page"):
            self.assertEqual(self.query(name).status_code, 404)
        self.assertEqual(self.query("events", op="read").status_code, 400)
        self.assertEqual(self.query("portfolio", details=True).status_code, 400)
        self.assertEqual(self.query("news_article", symbol="BIDU.US", ref="https://example.org").status_code, 400)
        self.assertEqual(self.query("quote_book", symbol="000001").status_code, 400)
        self.assertEqual(self.query("candles", symbol="000001.SH", limit=True).status_code, 400)
        self.headers.clear()
        self.assertEqual(self.query("events").status_code, 403)

    def test_book_time_and_price_basis(self):
        quote = dict(symbol="09888.HK", last=99, previous=100, as_of="2026-04-03 11:00:00",
                     source="富途", status="延迟", bids=[], asks=[], currency="HKD")
        with patch.object(api.foreign_book, "fetch_book", return_value=quote) as get:
            result = self.query("quote_book", symbol="9888.HK").json()
        get.assert_called_once_with("09888.HK")
        self.assertAlmostEqual(result["change_pct"], -1)
        self.assertEqual(result["meta"]["exchange_timezone"], "Asia/Hong_Kong")
        self.assertEqual(result["meta"]["data_time"], quote["as_of"])

    def test_candles_use_panel_mode_and_exclude_diagnostics(self):
        def fake(symbol, **opts):
            self.assertEqual(api.cn_quotes.policy.get(), "eastmoney")
            self.assertEqual((opts["interval"], opts["session_count"], opts["interval_value"]), ("minute", 5, 5))
            return dict(ok=True, symbol=symbol, rows=[], api_key="private", source_url="internal")
        view = dict(ok=True, symbol="600000.XSHG", source_mode="eastmoney")
        with patch.object(api.chart_presence, "current", return_value=view), patch.object(api.fetch, "fetch_candles", fake):
            result = self.query("candles", symbol="600000.SH", interval="5d").json()
        self.assertTrue(result["ok"])
        self.assertNotIn("api_key", result)
        self.assertNotIn("source_url", result)

    def test_research_query_contracts(self):
        for tool, expected in api.readonly_research.SECTIONS.items():
            self.assertEqual(QUERIES[tool].model_json_schema()["properties"]["section"]["enum"], list(expected))
        body = dict(ok=True, stocks=[dict(industry="行业甲"), dict(industry="行业乙")])
        with patch.object(api.readonly_research, "query", AsyncMock(return_value=body)):
            data = self.query("market", section="map", industry="行业甲").json()
        self.assertEqual(data["stocks"], [dict(industry="行业甲")])

    def test_index_summary_keeps_ranges_without_mutating_the_chart(self):
        price = dict(base=10, change=1, pct=10, points=[10, 11], labels=["a", "b"])
        body = dict(ok=True, items=[dict(symbol="100.HSI", ranges={"1d": price})])
        with patch.object(api.readonly_research, "query", AsyncMock(return_value=body)):
            short = self.query("market").json()
            full = self.query("market", index_symbol="100.HSI").json()
        self.assertNotIn("points", short["items"][0]["ranges"]["1d"])
        self.assertEqual(full["items"][0]["ranges"]["1d"], price)

    def test_provider_exceptions_are_not_exposed(self):
        with patch.object(api.cn_quotes, "fetch_book", side_effect=ValueError("secret")):
            data = self.query("quote_book", symbol="600000.XSHG").json()
        self.assertFalse(data["ok"])
        self.assertNotIn("secret", str(data))


    def test_refreshing_the_public_directory_leaves_local_research_responsive(self):
        import threading
        import panel

        def directory(*,force_refresh):
            self.assertTrue(force_refresh)
            self.assertNotEqual(threading.get_ident(), main)
            return {"ok":True, "items":[]}

        main = threading.get_ident()
        args = {"context_ref":"fake","refresh":True}
        with patch.object(panel.kline,"_app_context",return_value="fake") as validate, \
                patch.object(panel.kline,"_credential_choice",return_value=("","none")), \
                patch.dict(panel._BACKGROUND_READS,{"symbol_directory":directory}):
            result = asyncio.run(panel.chart_action("symbol_directory",args,"test"))
            self.assertTrue(result.structuredContent["ok"])
            validate.assert_called_once_with(args,"test")
        with patch.object(panel.kline,"_app_context",return_value="fake"), \
                patch.object(panel.kline,"_credential_choice",return_value=("","session")), \
                patch.object(panel.kline,"ft_kline_app_action",AsyncMock()) as original:
            asyncio.run(panel.chart_action("symbol_directory",args,"test"))
            original.assert_awaited_once_with("symbol_directory",args,"test")

    def test_public_research_server_denies_personal_queries_and_panel_source(self):
        from mcp.shared.memory import create_connected_server_and_client_session

        async def test():
            async with create_connected_server_and_client_session(bridge.create_server(research=True)) as session:
                tools = {item.name for item in (await session.list_tools()).tools}
                self.assertEqual(tools, bridge.PUBLIC_TOOLS)
                for name in ("portfolio","events","current_chart","market_signals","research_records","position_details"):
                    self.assertNotIn(name,tools)
                    self.assertTrue((await session.call_tool(name,{})).isError)
                await session.call_tool("candles", {"symbol":"600000.XSHG"})

        with patch.object(bridge,"query_panel",return_value={"ok":True}) as call:
            asyncio.run(test())
            call.assert_called_once()
            self.assertEqual(call.call_args.args[1]["source"],"auto")

    def test_only_simulated_research_has_local_lot_hints_and_price_stays_local(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        import paper_auto

        code = "600000.XSHG"
        payload = dict(ok=True, symbol=code, last=19.95)

        async def test():
            for research, paper in ((False, False), (True, False), (True, True)):
                server = bridge.create_server(research=research, paper=paper)
                async with create_connected_server_and_client_session(server) as session:
                    schema = next(t for t in (await session.list_tools()).tools if t.name == "quote_book")
                    self.assertEqual("paperLimit" in schema.inputSchema["properties"], paper)
                    result = await session.call_tool("quote_book", {"symbol": code, "paperLimit": 19.96})
                    if not paper:
                        self.assertTrue(result.isError)
                        result = await session.call_tool("quote_book", {"symbol": code})
                        self.assertNotIn("paperMinBuyPct", result.structuredContent)
                        continue
                    self.assertEqual(result.structuredContent, dict(payload, paperMinBuyPct={"probe": 3}))
                    mismatch = await session.call_tool("quote_book", {"symbol":"000001.XSHE"})
                    self.assertNotIn("paperMinBuyPct", mismatch.structuredContent)

        with patch.object(bridge, "query_panel", return_value=payload) as call, \
                patch.object(paper_auto, "minimums", return_value={"probe":3}) as local:
            asyncio.run(test())
            local.assert_called_once_with(code, 19.95, 19.96)
            self.assertEqual(call.call_count, 4)
            self.assertTrue(all(set(c.args[1]) == {"symbol"} for c in call.call_args_list))

    def test_standalone_paper_bridge_from_empty_cli_working_directory(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import paper_store

        # The production CLI does not inherit the panel's Python import paths.
        # Only synthetic panel responses and a disposable virtual ledger are used.
        home = self.home / "Library" / "Application Support" / "StocksPortfolio"
        with patch.object(holdings, "HOME", home):
            with paper_store.transaction(1780279200) as db:
                settings = dict(paper_store.records.DEFAULTS, enabled=True)
                db.execute("UPDATE auto_control SET settings=?", (json.dumps(settings),))
        prefix = "/" + "a" * 32 + "/"
        received = []

        class Panel(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self):
                self.send_response(204)
                self.send_header("X-Portfolio-Instance", bridge.instance_id(prefix))
                self.end_headers()

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = b'{"ok":true,"symbol":"600000.XSHG","last":19.95}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        async def query():
            params = StdioServerParameters(
                command=sys.executable, args=[str(BASE / "portfolio_mcp.py"), "--research", "--paper"],
                env={"HOME": str(self.home), "USERPROFILE": str(self.home)}, cwd=self.home,
            )
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                return await client.call_tool("quote_book", {"symbol":"600000.XSHG", "paperLimit":19.96})

        with HTTPServer((bridge.LOOPBACK, 0), Panel) as server:
            (home / "panel-address.txt").write_text(f"http://127.0.0.1:{server.server_port}{prefix}")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                result = asyncio.run(asyncio.wait_for(query(), timeout=15))
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(received, [{"symbol": "600000.XSHG"}])
        self.assertEqual(result.structuredContent["paperMinBuyPct"], dict(free=3, trend=3, value=3, event=3))

    def test_research_controls_require_private_path_origin_and_fresh_revision(self):
        import research_store as research
        import research_worker

        async def test():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url=self.origin) as client:
                path = "/fake/research"
                task = {"op":"run","symbol":"600000.SH"}
                self.assertEqual((await client.get("/research")).status_code,404)
                self.assertEqual((await client.post(path,json=task)).status_code,403)
                client.headers.update({"Origin":self.origin})
                self.assertEqual((await client.post(path,json=task)).status_code,400)
                body = dict(op="settings", revision=0, settings=dict(research.DEFAULTS,enabled=True))
                self.assertEqual((await client.post(path,json=body)).status_code,200)
                self.assertEqual((await client.post(path,json=body)).status_code,409)
                for payload in ({"op":"run","symbol":"600000"},{"op":"run","symbol":"DEMO.US","prompt":"arbitrary"}):
                    self.assertEqual((await client.post(path,json=payload)).status_code,400)
                saved = (await client.post(path,json=task)).json()
                self.assertEqual(saved["stats"]["calls"],0)
                self.assertEqual(saved["stats"]["queued"],1)
                number = saved["selectedId"]
                self.assertTrue(number)
                detail = (await client.get(path+"?id="+str(number))).json()
                self.assertEqual(detail["item"]["symbol"],"600000.XSHG")
                self.assertNotIn("key",detail["leads"][0])
                self.assertEqual((await client.get(path+"?kind=market")).json()["items"],[])
                self.assertEqual(len((await client.get(path+"?status=queued&kind=manual")).json()["items"]),1)
                self.assertEqual((await client.get(path+"?status=invalid")).status_code,400)
                watch = (await client.get(path+"?watch=1")).json()
                self.assertEqual(watch["items"], [])
                self.assertTrue(watch["researchEnabled"])
                body = dict(op="watchSettings", revision=watch["revision"], settings=dict(watch["settings"], news=False))
                self.assertFalse((await client.post(path,json=body)).json()["settings"]["news"])
                self.assertEqual((await client.post(path,json=body)).status_code,409)
                self.assertEqual((await client.post(path,json={"op":"watchAction","action":"create"})).status_code,400)
                daily = (await client.get(path+"?schedule=1")).json()
                self.assertEqual(len(daily["slots"]),9)
                self.assertEqual(daily["stats"]["calls"],0)
                daily["settings"]["times"]["CN"]["pre"] = "08:55"
                edit = dict(op="scheduleSettings",revision=daily["revision"],settings=daily["settings"])
                self.assertEqual((await client.post(path,json=edit)).json()["settings"],daily["settings"])
                self.assertEqual((await client.post(path,json=edit)).status_code,409)
                self.assertEqual((await client.post(path,json=dict(edit,force=True))).status_code,400)
                return number

        with patch.object(research_worker,"wake"),patch.object(research_worker.codex,"run") as model:
            number = asyncio.run(test())
            self.assertEqual(self.query("research_records",op="run").status_code,400)
            self.assertEqual(self.query("research_records").json()["stats"]["queued"],1)
            self.assertFalse(self.query("research_records",symbol="ABC.US",job_id=number).json()["ok"])
            self.assertEqual(self.query("research_records",job_id=number).json()["item"]["id"],number)
            self.assertFalse(self.query("research_records",section="watch").json()["newsEnabled"])
            self.assertFalse(self.query("research_records",section="watch",job_id=number).json()["ok"])
            self.assertEqual(len(self.query("research_records",section="schedule").json()["slots"]),9)
            self.assertFalse(self.query("research_records",section="schedule",symbol="ABC.US").json()["ok"])
            model.assert_not_called()


class Pages(unittest.TestCase):
    def test_revoked_details_are_not_available_through_old_cursors(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, "HOME", Path(tmp)):
            opt_in = Path(tmp) / "mcp-position-details.enabled"
            opt_in.touch()
            store = bridge.Pages(300)
            msg = store.first(dict(ok=True, items=list(range(600)), meta=dict(query="position_details")))
            opt_in.unlink()
            self.assertEqual(store.read(msg["next_cursor"])["error"], "denied")
            self.assertFalse(store.cache)

    def test_lossless_pages(self):
        store = bridge.Pages(300)
        for key, value in [("body", "正文甲乙\\n" * 900), ("rows", [{"time": x} for x in range(90)]),
                           ("data", {"example": ["测试" * 200]})]:
            original = {"ok": True, "page": "financials", key: value}
            page = store.first(original)
            field = page["page_field"]
            acc = page[field]
            while page["next_cursor"]:
                page = store.read(page["next_cursor"])
                acc += page[field]
            if field == "json_fragment":
                self.assertEqual(json.loads(acc), original)
            else:
                self.assertEqual(page["page"], "financials")
                self.assertEqual(acc, value)
        with patch.object(bridge.time, "monotonic", return_value=10**13):
            store.expire()
            self.assertFalse(store.cache)

    def test_verify_the_listener_before_sending_the_private_path(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, "HOME", Path(tmp)), \
                patch.object(bridge, "HTTPConnection") as http:
            address = Path(tmp) / "panel-address.txt"
            address.write_text("http://example.org/" + "a" * 32 + "/")
            self.assertFalse(bridge.query_panel("events", {})["ok"])
            http.assert_not_called()
            address.write_text("http://127.0.0.1:50004/" + "a" * 32 + "/")
            self.assertEqual(bridge.query_panel("events", {})["error"], "wrong_panel")
            http.return_value.request.assert_called_once_with("HEAD", "/")
