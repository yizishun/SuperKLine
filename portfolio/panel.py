"""Run the local Super K-Line renderer on loopback, with a portfolio-scoped store."""

import asyncio
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import webbrowser
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from endpoint import bind_panel, instance_id
from holdings import BROKERS, DEFAULT_BROKER, HOME, annotations, connect, portfolio

BASE = Path(__file__).resolve().parent
os.environ.update(FT_KLINE_CLIENT="desktop", FT_KLINE_CODEX_MEMORY_ONLY="1")
sys.path.insert(0, str(BASE.parent))
import codex_server as kline
from codex_runtime.mcp_app import mcp_app_html
from tools import cn_quotes
from tools.fetch import foreign_market, foreign_provider
from futu_client import CALLBACK, FutuError, login
import foreign_bars
import foreign_book
import foreign_company
import foreign_funds
import foreign_sector
import company
import etf
import exposure
import industry_chain
import market
import market_breadth
import market_indices
import news_analysis
import news_auth
import news_benchmark
import news_events
import news_event_worker
import news_review
import overview
import paper_auto
import paper_messages
import paper_store
import paper_worker
import performance
import sector
import sector_tags
import sector_trend
import chart_presence
import readonly_api
import research_store
import research_schedule
import research_watch
import research_hub
import research_recap
import paper_performance
import paper_validation
import research_memory
import research_worker
import scan_priority
import scan_store
import scan_worker

opening_broker = ContextVar("opening_broker", default=DEFAULT_BROKER)


class PortfolioStore(scan_priority.WatchlistMixin, kline.CodexChartStore):
    def create(self, payload, *, inherit_context_ref=None):
        # Initial charts and restored tabs read their zone from data_meta.
        # A US 16:00 close falls on the following calendar day in Shanghai.
        if payload.get("data_meta", {}).get("source") == "futu":
            market = foreign_market(payload["symbol"])
            if market:
                payload["data_meta"]["exchange_timezone"] = (
                    "America/New_York" if market == "US" else "Asia/Hong_Kong"
                )
        broker = (
            self._state(inherit_context_ref).portfolio_broker if inherit_context_ref else opening_broker.get()
        )
        with closing(connect()) as db:
            data = portfolio(db, broker)
            for item in data["items"]:
                if item["symbol"] == payload["symbol"]:
                    payload["name"] = item["name"]
                    break
            payload["chartCommands"].extend(annotations(db, payload, broker))
        state = super().create(payload, inherit_context_ref=inherit_context_ref)
        state.portfolio_broker = broker
        if not inherit_context_ref:
            state.watchlist.update(
                revision=1,
                updated_at=int(time.time() * 1000),
                groups=[dict(id=broker, name=BROKERS[broker].name + "持仓与自选")],
                activeGroupId=broker,
                items=[dict(symbol=p["symbol"], name=p["name"], groupId=broker) for p in data["items"][:240]],
            )
            scan_priority.restore(state.watchlist, broker)
        return state


kline.STORE = PortfolioStore()


def snapshot(broker=DEFAULT_BROKER):
    with closing(connect()) as db:
        return portfolio(db, broker)


def accounts(request):
    with closing(connect()) as db:
        return JSONResponse(
            [
                dict(
                    id=key,
                    name=spec.name,
                    accept=spec.accept,
                    description=spec.description,
                    enabled=bool(spec.parser),
                    **portfolio(db, key),
                )
                for key, spec in BROKERS.items()
            ]
        )


def error(message, code=400):
    return JSONResponse({"error": message}, status_code=code)


async def analysis(request):
    part = request.path_params["part"]
    broker = request.query_params.get("broker")
    refresh = request.query_params.get("refresh") == "1"
    if broker not in BROKERS or not BROKERS[broker].parser:
        return error("请选择已接入的券商。")
    try:
        with closing(connect()) as db:
            day, rows = overview.positions(db, broker)
            if not day or day != request.query_params.get("as_of"):
                return error("账单日期已变化，请重新加载页面。", 409)
            if part == "performance" and request.method == "GET":
                result = await performance.analyze(db, broker, refresh=refresh)
                if result.get("as_of") != day:
                    return error("账单日期已变化，请重新加载页面。", 409)
                return JSONResponse(result)
        if part in {"overview", "market"} and request.method == "GET":
            summary = overview.summarize(day, rows, await overview.quotes(rows))
            if part == "overview":
                return JSONResponse(summary)
            items = [dict(symbol=r["symbol"], name=r["name"], value=r["value"]) for r in summary["items"]]
            data = await exposure.analyze(items, refresh=refresh)
            # The chart only needs percentages. Do not pass amounts, costs or brokerage details.
            total = data["total"]
            dates = sorted({f["date"] for f in data["funds"] if f["coverage"] and f["date"]})
            return JSONResponse(dict(
                ok=True, as_of=day, quoteTime=summary["quoteTime"], quoteFrom=summary["quoteFrom"],
                fundDates=dates, stocks=[
                    dict(symbol=r["symbol"], weight=r["weight"],
                         direct=r["direct"] * 100 / total if total else 0)
                    for r in data["stocks"]
                ],
            ))
        if part == "exposure" and request.method == "POST":
            body = await request.json()
            if not isinstance(body, dict) or "prices" not in body:
                return error("缺少估值参数。")
            items = overview.exposure_items(rows, body["prices"])
            return JSONResponse(await exposure.analyze(items, refresh=refresh))
    except (ValueError, OverflowError):
        return error("持仓或行情数据无法核对，请刷新。", 422)
    return error("不支持的分析请求。")


def foreign_candles(symbol, **options):
    try:
        result = foreign_bars.fetch(symbol, **options)
    except FutuError as exc:
        return dict(ok=False, error="futu_login" if exc.status == 401 else "futu_unavailable",
                    message=str(exc))
    if not result.get("ok"):
        result["error"] = "futu_unavailable"
    return result


async def start_futu(request):
    browser = secrets.token_urlsafe(32)
    try:
        url = await asyncio.to_thread(login.start, request.headers["host"], browser)
    except FutuError as exc:
        return error(str(exc), exc.status)
    response = JSONResponse({"url": url})
    response.set_cookie("futu_login", browser, max_age=900, httponly=True, samesite="lax", path=CALLBACK)
    return response


async def connect_futu(request):
    page = (BASE / "futu_login.html").read_text()
    if request.url.path != CALLBACK:
        return HTMLResponse(page)
    try:
        persisted = await asyncio.to_thread(
            login.finish, request.query_params.get("state", ""), request.query_params.get("code", ""),
            request.cookies.get("futu_login", ""),
        )
        result = dict(ok=True, message="已连接富途行情与资讯。可以关闭此页，回到持仓面板。" if persisted else
                      "已连接富途行情与资讯。钥匙串不可用，本次仅在内存中保存，重启面板后需重新连接。")
    except FutuError as exc:
        result = dict(ok=False, message=str(exc))
    # No token, private panel path or callback parameters in the response.
    page = page.replace("/* login-result */ null", json.dumps(result).replace("<", "\\u003c"))
    response = HTMLResponse(page)
    if result["ok"]:
        response.delete_cookie("futu_login", path=CALLBACK)
    return response


async def news_settings(request):
    page = (BASE / "news_settings.html").read_text()
    if request.url.path != news_auth.CALLBACK:
        return HTMLResponse(page)
    try:
        saved = await asyncio.to_thread(
            news_auth.login.finish, request.query_params.get("state", ""),
            request.cookies.get("news_login", ""), request.query_params.get("code", ""),
        )
        result = {"ok": True, "saved": saved}
    except news_auth.AuthError as exc:
        result = {"ok": False, "error": str(exc)}
    page = page.replace("/* news-result */ null", json.dumps(result).replace("<", "\\u003c"))
    response = HTMLResponse(page)
    if result["ok"]:
        response.delete_cookie("news_login", path=news_auth.CALLBACK)
    return response


async def configure_news(request):
    # Only reachable through the enrolled browser's private path, never through
    # the chart action bridge. The browser receives statuses, not credentials.
    op = request.path_params["op"]
    login = news_auth.login
    if request.method == "GET":
        if op != "status":
            return error("无效操作。", 405)
        return JSONResponse(await asyncio.to_thread(login.status))
    if int(request.headers.get("content-length", "0")) > 1024:
        return error("请检查输入内容。", 413)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return error("请检查输入内容。")
        if op == "longbridge":
            browser = secrets.token_urlsafe(32)
            url = await asyncio.to_thread(login.start, request.headers["host"], browser)
            response = JSONResponse({"url": url})
            response.set_cookie("news_login", browser, max_age=900, httponly=True,
                                samesite="lax", path=news_auth.CALLBACK)
            return response
        if op == "finnhub":
            saved = await asyncio.to_thread(login.save_finnhub, body.get("key"))
            return JSONResponse({"ok": True, "saved": saved})
        if op == "disconnect" and body.get("provider") in news_auth.PROVIDERS:
            await asyncio.to_thread(login.disconnect, body["provider"])
            return JSONResponse({"ok": True})
    except news_auth.AuthError as exc:
        return error(str(exc))
    except ValueError:
        return error("请检查输入内容。")
    return error("无效操作。")


async def order_book(request):
    symbol = request.query_params.get("symbol", "")
    if foreign_market(symbol):
        try:
            data = await asyncio.to_thread(foreign_book.fetch_book, symbol,
                                           quote_only=request.query_params.get("quote_only") == "1")
        except FutuError as exc:
            return error(str(exc), 422 if exc.status == 404 else exc.status)
        except (ValueError, OSError, OverflowError, TypeError):
            return error("富途报价暂不可用，请稍后重试。", 502)
        return JSONResponse(data)
    if not cn_quotes.supports_symbol(symbol):
        return error("五档盘口仅支持沪深股票和常见场内基金。", 400)
    try:
        snapshot = await asyncio.to_thread(cn_quotes.fetch_book, symbol)
    except (OSError, ValueError, OverflowError):
        return error("暂时无法获取五档盘口", 502)
    return JSONResponse(snapshot)


async def initial(request):
    broker = request.query_params.get("broker", DEFAULT_BROKER)
    symbol = request.query_params.get("symbol")
    if broker not in BROKERS:
        return error("请选择当前持仓。")
    if symbol not in {p["symbol"] for p in snapshot(broker)["items"]}:
        # An empty workspace can reopen a local event or a recorded candidate
        # only when the record belongs to that exact listing.
        event_id = request.query_params.get("event")
        record = await asyncio.to_thread(news_events.handle, dict(op="get", id=event_id)) if event_id else {}
        signal_id = request.query_params.get("signal")
        job_id = request.query_params.get("research")
        if not symbol or not (record.get("event", {}).get("symbol") == symbol
                              or (signal_id and await asyncio.to_thread(scan_store.has_candidate, signal_id, symbol))
                              or (job_id and await asyncio.to_thread(research_store.has_job, job_id, symbol))):
            return error("请选择持仓、追踪事件、盯盘候选或研究记录。")
    token = opening_broker.set(broker)
    try:
        result = await kline.analyze_kline_tool(
            symbol=symbol, interval="day", limit=60, adjust="none", ma_periods=[5, 20]
        )
    finally:
        opening_broker.reset(token)
    if result.isError or not result.structuredContent.get("chart_ready"):
        reason = (result.structuredContent or {}).get("error")
        if reason in {"public_source_unavailable", "unsupported_source_request", "futu_login", "futu_unavailable"}:
            return error(result.structuredContent["message"], 502)
        return error("行情加载失败，可重试或切换行情源。", 502)
    return JSONResponse(result.model_dump(mode="json", by_alias=True, exclude_none=True))


READ_AND_CHART = set(
    """
activate observe close sync_chart_view analyze_kline search_symbols fetch_candles
data_source_status symbol_directory watchlist_get watchlist_save fetch_market_ticker
fetch_market_pulse fetch_market_board_detail fetch_security_intelligence fetch_security_workspace
fetch_comparison_candles market_ticker calculate_chart_indicators calc_range analyze_key_levels
workbench_run_ta workbench_run_chart_function workbench_prepare_edit workbench_apply_edit
workbench_edit_status workbench_draw_many ack_render
""".split()
)


async def event_badges(request):
    data = await asyncio.to_thread(news_events.handle, dict(op="badges"))
    return JSONResponse({key: data[key] for key in ("ok", "unread", "pending") if key in data})


_BACKGROUND_READS = {
    "symbol_directory": kline.symbol_directory,
    "market_ticker": kline.fetch_market_ticker,
    "fetch_market_ticker": kline.fetch_market_ticker,
    "fetch_security_workspace": kline.fetch_security_workspace,
    "fetch_security_intelligence": kline.fetch_security_intelligence,
}


async def chart_action(name, args, instance):
    # Directory refreshes and workspace data can take many seconds. Keep
    # local reports responsive. Validate the app session on the event loop,
    # and never move a temporary process-wide credential swap to a thread.
    if name in _BACKGROUND_READS:
        try:
            ref = kline._app_context(args, instance)
            if kline._credential_choice(ref)[1] in ("none", "environment"):
                params = dict(args)
                params.pop("context_ref", None)
                if name == "symbol_directory":
                    params = {"force_refresh": bool(params.get("refresh"))}
                data = await asyncio.to_thread(_BACKGROUND_READS[name], **params)
                ok = bool(data.get("ok"))
                return kline.result(data, "app action ok" if ok else str(data.get("message") or data.get("error")),
                                    chart=True, error=not ok)
        except Exception as exc:
            return kline.failure(exc)
    return await kline.ft_kline_app_action(name, args, instance)


async def action(request):
    body = await request.json()
    name, args = body["action"], body["arguments"]
    if name == "news_events":
        data = await asyncio.to_thread(news_events.handle, args)
        if data.get("ok") and args.get("op") in ("auto", "archive", "settings", "edit"):
            news_event_worker.wake()
        return JSONResponse({"structuredContent": data})
    if name == "news_review":
        data = await asyncio.to_thread(news_review.review, args)
        return JSONResponse({"structuredContent": data})
    if name == "news_benchmark":
        data = await asyncio.to_thread(news_benchmark.fetch, args.get("symbol"), args.get("step"))
        return JSONResponse({"structuredContent": data})
    if name == "news_analyze":
        data = await asyncio.to_thread(news_analysis.analyze, args.get("symbol"),
                                       args.get("mode"), args.get("refs"))
        return JSONResponse({"structuredContent": data})
    if name == "news_feed":
        try:
            data = await asyncio.to_thread(news_analysis.feed, args.get("symbol"),
                                           refresh=args.get("refresh") is True)
        except ValueError:
            return JSONResponse({"structuredContent": {"ok": False, "error": "unsupported_news",
                                                       "message": "暂不支持此标的资讯。"}})
        return JSONResponse({"structuredContent": {"ok": True, **data}})
    if name == "fetch_security_workspace":
        args["include_news"] = False
    if name == "search_symbols" and isinstance(args.get("query"), str):
        value = args["query"].strip().upper()
        if re.fullmatch(r"HK\.[0-9]{1,5}", value):
            args["query"] = value[3:].zfill(5) + ".HK"
        elif value.startswith("US.") and foreign_market(value[3:] + ".US"):
            args["query"] = value[3:] + ".US"
    if name in {"market_map", "market_breadth", "market_indices"}:
        refresh = args.get("refresh") is True
        try:
            if name == "market_map":
                period = args.get("period")
                if period not in ("day", "5d", "1m", "3m"):
                    return error("不支持的市场周期。")
                data = await asyncio.to_thread(market.snapshot, period, refresh=refresh)
                result = {**data, "ok": True}
            else:
                provider = market_indices if name == "market_indices" else market_breadth
                result = await provider.snapshot(refresh=refresh)
        except etf.FEED_ERRORS:
            result = {"ok": False}
        return JSONResponse({"structuredContent": result})
    if name in {"sector_chain", "sector_products"}:
        if name == "sector_chain":
            result = await industry_chain.fetch(args.get("symbol"), refresh=args.get("refresh") is True)
        else:
            result = await industry_chain.related(args.get("symbol"), args.get("product"))
        return JSONResponse({"structuredContent": result})
    if name in {"sector_overview", "sector_peers", "sector_trend", "sector_tags"}:
        symbol = args.get("symbol")
        refresh = args.get("refresh") is True
        try:
            if name == "sector_trend":
                result = await sector_trend.snapshot(symbol, args.get("board"), refresh=refresh)
            elif name == "sector_tags":
                result = await sector_tags.fetch(symbol, refresh=refresh)
            else:
                result = await sector.fetch(symbol, refresh=refresh, page=name.removeprefix("sector_"))
        except etf.FEED_ERRORS:
            result = {"ok": False}
        return JSONResponse({"structuredContent": result})
    if name == "foreign_sector":
        result = await foreign_sector.fetch(args.get("symbol"), page=args.get("page"),
                                            board=args.get("board"), refresh=args.get("refresh") is True)
        return JSONResponse({"structuredContent": result})
    if name == "foreign_etf_search":
        try:
            funds = await asyncio.to_thread(foreign_funds.search, args.get("query"))
            result = dict(ok=True, items=funds)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            result = dict(ok=False, needsLogin=getattr(exc, "status", None) == 401)
        return JSONResponse({"structuredContent": result})
    if name == "foreign_company":
        result = await foreign_company.fetch(args.get("symbol"), page=args.get("page"),
                                             refresh=args.get("refresh") is True)
        return JSONResponse({"structuredContent": result})
    if name in {"company_overview", "company_financials", "company_valuation", "company_ownership", "company_related"}:
        result = await company.fetch(args.get("symbol"), refresh=args.get("refresh") is True,
                                     page=name.removeprefix("company_"))
        return JSONResponse({"structuredContent": result})
    if name in {"etf_profile", "etf_components", "etf_directory"}:
        try:
            if name == "etf_directory":
                result = await asyncio.to_thread(etf.directory)
            else:
                result = await asyncio.to_thread(etf.fetch, args.get("symbol"), profile=name == "etf_profile")
        except etf.FEED_ERRORS:
            return JSONResponse({"structuredContent": {"ok": False}})
        return JSONResponse({"structuredContent": {"ok": True, **result}})
    if name == "portfolio_marks":
        try:
            state = kline.STORE._state(args["context_ref"], app_instance=body["app_instance"])
        except kline.LineError:
            return error("图表已过期，请重新打开持仓。", 409)
        payload = dict(
            symbol=args["symbol"],
            interval=args["interval"],
            adjust=args["adjust"],
            chartCommands=[dict(type="SET_CANDLES", rows=[{"time": t} for t in args["times"]])],
        )
        with closing(connect()) as db:
            marks = annotations(db, payload, state.portfolio_broker)
        return JSONResponse({"structuredContent": {"ok": True, "marks": marks}})
    if name not in READ_AND_CHART:
        return JSONResponse(
            {"isError": True, "structuredContent": {"ok": False, "message": "持仓面板未启用该功能。"}}
        )
    result = await chart_action(name, args, body["app_instance"])
    return JSONResponse(result.model_dump(mode="json", by_alias=True, exclude_none=True))


async def upload(request):
    # Parse in the project Python. Keep the plugin's isolated environment unchanged.
    broker = request.query_params.get("broker")
    if broker not in BROKERS or not BROKERS[broker].parser:
        return error("请选择已支持的券商格式。")
    raw = await request.body()
    run = await asyncio.to_thread(
        subprocess.run,
        [sys.argv[1], str(BASE / "holdings.py"), "import", "-", "--broker", broker],
        input=raw,
        capture_output=True,
        timeout=45,
    )
    if run.returncode:
        msg = run.stderr.decode("utf8", errors="replace").strip()
        return error(msg if run.returncode == 1 and "\n" not in msg else "导入失败，请检查华泰账单。")
    return Response(run.stdout, media_type="application/json")


async def monitor(request):
    try:
        if request.method == "POST":
            if int(request.headers["content-length"]) > 2048:
                return error("盯盘请求过大。", 413)
            changed = await asyncio.to_thread(scan_store.update, await request.json(), int(time.time()))
            scan_worker.wake()
            if changed:
                await asyncio.to_thread(research_worker.markets_changed)
        data = await asyncio.to_thread(scan_worker.snapshot)
        try:
            data["research"] = await asyncio.to_thread(research_store.overview)
        except (OSError, sqlite3.Error):
            data["research"] = None
        return JSONResponse(data)
    except scan_store.Conflict:
        return error("设置已在其他窗口更新，请重载后再保存。", 409)
    except (ValueError, RecursionError):
        return error("请检查市场开关、涨跌幅和冷却时间。")
    except (OSError, sqlite3.Error):
        return error("本机盯盘记录暂不可用，请重试。", 503)


def research_action(body, code, identity, status, kind, watch=False, schedule=False):
    selected = 0
    if body is not None and body.get("op")=="memory":
        return memory_action(body)
    if body is not None and body.get("op")=="recap":
        with research_store.transaction(True) as db:
            selected=research_recap.enqueue(db,body,int(time.time()))
        research_worker.wake()
        return dict(research_schedule.snapshot(),selectedId=selected)
    if schedule or (body is not None and body.get("op") == "scheduleSettings"):
        if body is not None:
            with research_store.transaction(True) as db:
                research_schedule.change(db, body, int(time.time()))
            research_worker.wake()
        data = research_schedule.snapshot()
        data["error"] = data["error"] or research_worker.health()
        return data
    if watch or (body is not None and body.get("op") in ("watchSettings", "watchAction")):
        if body is not None:
            with research_store.transaction(True) as db:
                research_watch.change(db, body, int(time.time()))
            research_worker.wake()
        return dict(research_watch.snapshot(), error=research_worker.health())
    if body is not None:
        with research_store.transaction(True) as db:
            selected = research_store.change(db, body, int(time.time()))
        research_worker.wake(cancel=body["op"] == "settings" and not body["settings"]["enabled"])
        code, identity, status, kind = "", 0, "", ""
    data = research_store.snapshot(code=code,identity=identity,selected=selected,status=status,kind=kind)
    try:
        paper_auto.annotate(data,identity)
        if identity:
            with research_store.transaction() as db:
                data["recap"]=research_recap.detail(db,identity)
                data["memories"]=research_memory.usage(db,identity)
    except (sqlite3.Error, OSError, ValueError):
        data["paperError"] = "本机模拟记录暂不可用。"
    if not identity:
        data["error"] = research_worker.health()
    return data


def memory_action(body=None):
    now=int(time.time())
    with research_store.transaction(body is not None) as db:
        if body is not None:
            research_memory.change(db,body,now)
        result=research_memory.view(db,now)
        links=research_memory.links(db,[i["id"] for i in result["items"] if i["uses"]])
    try:
        paper_validation.associate(links,result["items"],now)
    except (OSError,sqlite3.Error):
        result["error"]="模拟样本暂不可用，记忆记录已保留。"
    return result


async def research(request):
    try:
        identity = request.query_params.get("id", "0")
        if not re.fullmatch(r"[0-9]{1,18}", identity):
            return error("研究编号无效。")
        body = None
        if request.method == "POST":
            if int(request.headers["content-length"]) > 2048:
                return error("研究请求过大。", 413)
            body = await request.json()
            if not isinstance(body,dict):
                return error("研究请求无效。")
        query = request.query_params
        if query.get("memory")=="1" and body is None:
            return JSONResponse(await asyncio.to_thread(memory_action))
        if query.get("validate")=="1" and body is None:
            return JSONResponse(await asyncio.to_thread(paper_validation.snapshot,int(time.time()),
                query.get("account",""),query.get("horizon","5"),query.get("benchmark","sh000300"),query.get("version","")))
        if query.get("compare")=="1" and body is None:
            return JSONResponse(await asyncio.to_thread(paper_performance.snapshot,int(time.time())))
        if query.get("hub")=="1" and body is None:
            data=await asyncio.to_thread(research_hub.snapshot,int(time.time()))
            return JSONResponse(dict(data,error=research_worker.health()))
        data = await asyncio.to_thread(research_action, body, query.get("symbol",""), int(identity),
                                       query.get("status",""), query.get("kind",""), query.get("watch") == "1",
                                       query.get("schedule") == "1")
        if not body and not query:
            data["hub"]=await asyncio.to_thread(research_hub.snapshot,data["now"])
        return JSONResponse(data)
    except research_store.Conflict:
        return error("其他页面已更新设置，请重新加载。", 409)
    except (json.JSONDecodeError, RecursionError, UnicodeError):
        return error("研究请求无效。")
    except ValueError as exc:
        return error(str(exc) or "请检查研究设置和证券代码。")
    except (OSError, sqlite3.Error):
        return error("本机研究记录暂不可用，请稍后重试。", 503)


async def messages(request):
    try:
        if request.url.path.endswith("/badge"):
            return JSONResponse(await asyncio.to_thread(paper_messages.badge))
        body = None
        if request.method == "POST":
            if int(request.headers["content-length"]) > 1024:
                return error("消息回复过大。", 413)
            body = await request.json()
            if not isinstance(body, dict):
                return error("消息回复格式无效。")
        return JSONResponse(await asyncio.to_thread(paper_messages.handle, body))
    except (json.JSONDecodeError, RecursionError, UnicodeError):
        return error("消息回复格式无效。")
    except paper_store.Conflict as exc:
        return error(str(exc), 409)
    except ValueError:
        return error("请核对消息和回复选项。")
    except (OSError, sqlite3.Error):
        return error("本机消息暂不可用，请刷新并核对回复。", 503)


async def paper(request):
    try:
        if request.url.path.endswith("/paper/quote"):
            data = await asyncio.to_thread(paper_store.quote, request.query_params.get("symbol",""))
            return JSONResponse(data)
        body = None
        if request.method == "POST":
            if int(request.headers["content-length"]) > 2048:
                return error("模拟委托请求过大。", 413)
            body = await request.json()
            if not isinstance(body,dict):
                return error("模拟委托请求无效。")
        data = await asyncio.to_thread(paper_auto.handle, body, account=request.query_params.get("account","free"))
        if body is not None:
            paper_worker.wake()
        data["error"] = data["error"] or paper_worker.health()
        return JSONResponse(data)
    except (json.JSONDecodeError, RecursionError, UnicodeError):
        return error("模拟委托请求无效。")
    except paper_store.Conflict as exc:
        return error(str(exc), 409)
    except paper_store.Unavailable as exc:
        return error(str(exc), 422 if request.method == "POST" else 503)
    except ValueError as exc:
        return error(str(exc) or "请核对模拟账户和委托内容。")
    except (OSError, sqlite3.Error, ArithmeticError):
        return error("本机模拟记录暂不可用，请刷新并核对委托。", 503)


@asynccontextmanager
async def lifespan(app):
    async with (news_event_worker.lifespan(app), scan_worker.lifespan(app),
                research_worker.lifespan(app), paper_worker.lifespan(app)):
        yield


def application(host, root):
    views = "".join((BASE / file).read_text() for file in (
        "etf.html", "overlap.html", "foreign_funds.html", "fundamentals.html", "ownership.html", "company.html", "market.html",
        "industry_chain.html", "sector.html", "foreign_sector.html",
        "news_time.html", "news_returns.html", "news_event_returns.html", "news_events.html",
        "news_review_days.html", "news_review.html", "news_chart.html", "news.html", "mcp_presence.html",
        "research_link.html",
    ))
    chart = mcp_app_html().replace("</head>", views + "</head>", 1)
    page = (BASE / "panel.html").read_text().replace("<!-- portfolio-analysis -->", (BASE / "analysis.html").read_text(), 1)
    page = page.replace("<!-- event-center -->", (BASE / "event_center.html").read_text(), 1)
    page = page.replace("<!-- research-center -->", (BASE / "research_center.html").read_text(), 1)
    page = page.replace("<!-- monitor -->", (BASE / "monitor.html").read_text(), 1)
    page = page.replace("<!-- paper-learning -->", (BASE / "paper_learning.html").read_text(), 1)
    page = page.replace("<!-- paper-compare -->", (BASE / "paper_compare.html").read_text(), 1)
    page = page.replace("<!-- research-hub -->", (BASE / "research_hub.html").read_text(), 1)
    page = page.replace("<!-- research-watch -->", (BASE / "research_watch.html").read_text(), 1)
    page = page.replace("<!-- research-schedule -->", (BASE / "research_schedule.html").read_text(), 1)
    page = page.replace("<!-- paper-trading -->", (BASE / "paper_trading.html").read_text(), 1)
    page = page.replace("<!-- message-center -->", (BASE / "message_center.html").read_text(), 1)
    app = Starlette(
        lifespan=lifespan,
        routes=[
            # The public shell contains no access path or portfolio data.
            Route("/", lambda req: HTMLResponse(page)),
            Route("/news/connect", news_settings),
            Route(news_auth.CALLBACK, news_settings),
            Route(root + "news/{op}", configure_news, methods=["GET", "POST"]),
            Route("/futu/connect", connect_futu),
            Route(CALLBACK, connect_futu),
            Route(root + "futu/start", start_futu, methods=["POST"]),
            Route(root, lambda req: HTMLResponse(page)),
            Route(root + "chart", lambda req: HTMLResponse(chart)),
            Route(root + "portfolio", lambda req: JSONResponse(snapshot())),
            Route(root + "sources", lambda req: JSONResponse(cn_quotes.SOURCES)),
            Route(root + "accounts", accounts),
            Route(root + "event-badges", event_badges),
            Route(root + "monitor", monitor, methods=["GET", "POST"]),
            Route(root + "research", research, methods=["GET", "POST"]),
            Route(root + "messages", messages, methods=["GET", "POST"]),
            Route(root + "messages/badge", messages),
            Route(root + "paper", paper, methods=["GET", "POST"]),
            Route(root + "paper/quote", paper),
            Route(root + "initial", initial),
            Route(root + "book", order_book),
            Route(root + "analysis/{part}", analysis, methods=["GET", "POST"]),
            Route(root + "chart-presence", chart_presence.report, methods=["POST"]),
            Route(root + "read/{tool}", readonly_api.read, methods=["POST"]),
            Route(root + "action", action, methods=["POST"]),
            Route(root + "import", upload, methods=["POST"]),
        ]
    )

    async def guard(req: Request, call_next):
        if req.headers.get("host") != host:
            return Response(status_code=403)
        if req.method == "HEAD" and req.url.path == "/":
            return Response(
                status_code=204,
                headers={"X-Portfolio-Instance": instance_id(root), "Cache-Control": "no-store"},
            )
        if req.method == "POST":
            if req.headers.get("origin") != "http://" + host:
                return Response(status_code=403)
            if not 0 < int(req.headers.get("content-length", "0")) <= 16 * 1024**2:
                return error("文件过大或为空。", 413)
        mode = req.query_params.get("source", "auto")
        if mode not in cn_quotes.SOURCES:
            return error("不支持的行情源。")
        token = cn_quotes.policy.set(mode)
        foreign = foreign_provider.set(foreign_candles)
        try:
            response = await call_next(req)
        finally:
            cn_quotes.policy.reset(token)
            foreign_provider.reset(foreign)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "SAMEORIGIN",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'self'; form-action 'none'; base-uri 'none'",
            }
        )
        return response

    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return app


if __name__ == "__main__":
    with socket.socket() as sock:
        host, path, owner = bind_panel(sock, HOME / "panel-address.txt")
        url = "http://" + host + path
        notice = "本机持仓面板，按 Ctrl+C 停止" if owner else "持仓面板已在运行"
        print(notice + "\n" + url, flush=True)
        if sys.stdout.isatty():
            webbrowser.open(url)
        if not owner:
            raise SystemExit(0)
        app = application(host, path)
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="warning", proxy_headers=False)
        )
        server.run(sockets=[sock])
