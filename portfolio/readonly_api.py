"""Closed panel query API. No calls to the interactive chart/action dispatcher."""
import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from starlette.responses import JSONResponse

import chart_presence
import exposure
import foreign_book
import holdings
import overview
import readonly_news
import readonly_research
import scan_worker
import research_store
import research_schedule
import research_watch
from futu_client import FutuError
from readonly_schema import QUERIES
from tools import cn_quotes, fetch


def failure(reason, message):
    return dict(ok=False, error=reason, message=message)


def zone(symbol):
    return {"US": "America/New_York", "HK": "Asia/Hong_Kong"}.get(fetch.foreign_market(symbol), "Asia/Shanghai")


async def book(symbol):
    if fetch.foreign_market(symbol):
        result = await asyncio.to_thread(foreign_book.fetch_book, symbol)
    elif cn_quotes.supports_symbol(symbol):
        result = await asyncio.to_thread(cn_quotes.fetch_book, symbol)
        result = dict(result, unit="手", depth=5)
    else:
        return failure("unsupported_book", "该标的没有可用的盘口。")
    if result["symbol"] != symbol:
        return failure("symbol_mismatch", "返回的标的与查询不符。")
    price, previous = result.get("last"), result.get("previous")
    return dict(result, ok=True, currency=result.get("currency", "CNY"),
                change_pct=(price / previous - 1) * 100 if price and previous else None)


async def candles(symbol, interval, interval_value, limit, adjust, source):
    if source == "panel":
        view = chart_presence.current()
        source = view.get("source_mode", "auto") if view.get("symbol") == symbol else "auto"
    if fetch.foreign_market(symbol):
        if source not in ("auto", "futu"):
            return failure("source_mismatch", "港美股在持仓面板中使用富途行情。")
        source = "auto"
    sessions = None
    if interval in ("1d", "5d"):
        interval_value = sessions = 1 if interval == "1d" else 5
        interval, limit = "minute", 390 if sessions == 1 else 400
    elif interval != "minute" and interval_value != 1:
        return failure("invalid_interval", "只有分钟线可指定分钟数。")
    token = cn_quotes.policy.set(source)
    try:
        data = await asyncio.to_thread(fetch.fetch_candles, symbol, interval=interval,
                                       interval_value=interval_value, session_count=sessions,
                                       limit=limit, adjust=adjust)
    finally:
        cn_quotes.policy.reset(token)
    if not data.get("ok"):
        return failure(data.get("error") or "candles_unavailable",
                       "无法读取该标的和周期的 K 线，请检查面板行情源与权限。")
    # Exclude provider diagnostics and internal URLs, including when using the native provider.
    keys = ("symbol name source interval interval_value session_count adjust as_of updated_at "
            "trading_date rows count volume_unit data_freshness fallback_from history_complete "
            "available_sessions requested_sessions requested_count "
            "status freshness exchange_timezone market_status bar_time_convention").split()
    return dict(ok=True, notice="K 线时间按市场周期标记，非成交时刻。交易时段为估算，最新报价时间请查 quote_book。",
                **{k: data[k] for k in keys if k in data})


def statement(broker):
    path = holdings.DATABASE
    if not path.is_file():
        return None, []
    # holdings.connect bootstraps the database, so it must not be used here.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        return overview.positions(db, broker)


def select(row, fields):
    return {key: row[key] for key in fields.split()}


async def positions(section, valuation, broker, *, details):
    day, rows = await asyncio.to_thread(statement, broker)
    if not day:
        return failure("missing_statement", "尚无所选券商的导入账单。")
    found = await overview.quotes(rows) if valuation == "latest" else {}
    summary = overview.summarize(day, rows, found)
    base = dict(ok=True, as_of=day, source="本机导入的券商账单", currency="CNY", weight_unit="%",
                valuation="latest" if summary["quoteTime"] else "statement",
                quote_source="腾讯行情" if summary["quoteTime"] else None,
                **select(summary, "quoteFrom quoteTime delayed"))
    if valuation != base["valuation"]:
        base["notice"] = "报价缺失或不在同一交易日，整体使用账单估值。"
    if section == "positions":
        fields = "symbol name weight"
        if details:
            fields += " qty cost value price pnl dayPnl"
            base.update(select(summary, "total pnl dayPnl"))
        return dict(base, items=[select(row, fields) for row in summary["items"]])
    # Only public securities and relative allocations may leave this function.
    data = await exposure.analyze([select(r, "symbol name value") for r in summary["items"]])
    stocks = []
    for r in data["stocks"]:
        stocks.append(dict(select(r, "symbol name industry weight"),
                           direct_pct=100 * r["direct"] / data["total"] if data["total"] else 0,
                           sources=[select(s, "symbol name weight") for s in r["sources"]]))
    return dict(base, stocks=stocks, **select(data, "coverage industryDate industryCoverage"),
                funds=[select(r, "symbol name source date coverage count status") for r in data["funds"]],
                industries=[select(r, "name weight") for r in data["industries"]])


async def dispatch(tool, args):
    if tool == "research_records":
        code = args["symbol"]
        if args.get("section") == "schedule":
            if args["job_id"] or code:
                return failure("invalid_query", "请使用研究记录查询单个标的或报告编号。")
            data = await asyncio.to_thread(research_schedule.snapshot)
            return dict(ok=True, source="本机主动研究", observed_at=data["now"], stats=data["stats"],
                        enabled=data["researchEnabled"] and data["settings"]["enabled"],
                        markets=data["markets"], slots=data["slots"], items=data["items"][:args["limit"]],
                        warning=data["error"])
        if args.get("section") == "watch":
            if args["job_id"]:
                return failure("invalid_query", "请在研究记录中按编号查看报告。")
            data = await asyncio.to_thread(research_watch.snapshot)
            items = [r for r in data["items"] if not r.get("paper") and (not code or r["symbol"] == code)]
            data["stats"].pop("paper", None)
            return dict(ok=True, source="本机 AI 观察", observed_at=data["now"], stats=data["stats"],
                        enabled=data["researchEnabled"] and data["settings"]["enabled"],
                        markets=data["markets"], monitorEnabled=data["monitorEnabled"],
                        newsEnabled=data["settings"]["news"], items=items[:args["limit"]])
        data = await asyncio.to_thread(research_store.snapshot, code=code, identity=args["job_id"])
        if args["job_id"]:
            if code and data["item"]["symbol"] != code:
                return failure("symbol_mismatch", "研究记录与所选标的不同。")
            return dict(data, ok=True, source="本机研究记录", symbol=data["item"]["symbol"],
                        observed_at=data["item"]["finished"] or data["item"]["created"])
        return dict(ok=True, source="本机研究中心", observed_at=data["now"], stats=data["stats"],
                    status=data["status"], items=data["items"][:args["limit"]])
    if tool == "market_signals":
        return await asyncio.to_thread(scan_worker.snapshot, readonly=True, **args)
    if tool == "current_chart":
        return chart_presence.current()
    if tool == "search_securities":
        return await asyncio.to_thread(fetch.search_symbols, **args)
    if tool == "quote_book":
        return await book(**args)
    if tool == "candles":
        return await candles(**args)
    if tool in ("portfolio", "position_details"):
        return await positions(**args, details=tool == "position_details")
    news = {"news": readonly_news.feed, "news_article": readonly_news.article, "events": readonly_news.events}
    if tool in news:
        return await asyncio.to_thread(news[tool], **args)
    if tool in readonly_research.SECTIONS:
        industry = args.pop("industry", None)
        index = args.pop("index_symbol", None)
        if industry and args["section"] != "map":
            return failure("invalid_industry", "行业筛选仅适用于热力图。")
        if index and args["section"] != "indices":
            return failure("invalid_index", "指数筛选仅适用于 indices。")
        result = await readonly_research.query(tool, **args)
        if tool == "market" and args["section"] == "indices" and result.get("ok"):
            if index:
                items = [r for r in result["items"] if r["symbol"] == index]
                if not items:
                    return failure("invalid_index", "请使用市场指数列表中的 symbol。")
                return dict(result, items=items)
            # Avoid sending many thousands of sparkline points on a summary request.
            result = dict(result, items=[
                dict(row, ranges={k: select(v, "base change pct") for k, v in row["ranges"].items()})
                for row in result["items"]])
        if tool == "market" and args["section"] == "map" and result.get("ok"):
            stocks = result.pop("stocks")
            result["stock_count"] = len(stocks)
            if industry:
                result["stocks"] = [r for r in stocks if r["industry"] == industry]
                if not result["stocks"]:
                    return failure("unknown_industry", "请使用热力图 industries 中的行业名称。")
        return result
    return failure("unknown_query", "不支持的只读查询。")


def metadata(tool, symbol, data):
    now = int(time.time())
    tz = zone(symbol) if symbol else None
    source = data.get("source") or data.get("provider") or {
        "current_chart": "SuperKLine 面板", "events": "本机事件时间线",
        "news": "各源状态见 sources", "etf": "基金披露，详见分项来源",
    }.get(tool, "见各项来源")
    as_of = (data.get("as_of") or data.get("date") or data.get("time") or
             data.get("updated") or data.get("updated_at") or data.get("observed_at"))
    ts = as_of if type(as_of) is int else None
    if tool == "quote_book" and as_of:
        ts = int(datetime.strptime(as_of, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(tz)).timestamp())
    # Age of a bar / observation is not exchange feed latency. Never infer real time from retrieval time.
    age = now - ts if ts and 0 < ts <= now else None
    snapshot = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                          allow_nan=False).encode()).hexdigest()[:24]
    delayed = data.get("delayed")
    if data.get("status") in ("上次快照", "非当日快照", "报价延迟"):
        delayed = True
    return dict(query=tool, symbol=symbol or None, source=source, obtained_at=now, data_time=as_of,
                exchange_timezone=tz, age_seconds=age, stale=data.get("stale"),
                status=data.get("status"), delayed=delayed, snapshot_id=snapshot)


async def read(request):
    tool = request.path_params["tool"]
    if tool not in QUERIES or request.headers.get("x-portfolio-client") != "readonly-mcp":
        return JSONResponse(failure("unknown_query", "不支持的只读查询。"), status_code=404)
    if tool == "position_details" and not (holdings.HOME / "mcp-position-details.enabled").is_file():
        return JSONResponse(failure("denied", "未开启持仓明细权限。"), status_code=403)
    try:
        raw = await request.body()
        if len(raw) > 4096:
            raise ValueError
        args = QUERIES[tool].model_validate_json(raw).model_dump()
        for k in ("symbol", "compare"):
            if args.get(k):
                args[k] = fetch._canonical_market_symbol(args[k])
                if not (fetch.foreign_market(args[k]) or cn_quotes.supports_symbol(args[k])):
                    raise ValueError
    except (ValidationError, ValueError, TypeError):
        return JSONResponse(failure("invalid_query", "请核对请求字段、证券类型和交易所后缀。"), status_code=400)
    try:
        result = await asyncio.wait_for(dispatch(tool, args), timeout=50)
        if result.get("ok"):
            symbol = args.get("symbol") or result.get("symbol") or (result.get("event") or {}).get("symbol", "")
            return JSONResponse(dict(result, meta=metadata(tool, symbol, result)))
        return JSONResponse(result)
    except FutuError as exc:
        return JSONResponse(failure("futu_unavailable", "请检查面板的富途连接与行情权限。" if
                                    exc.status in (401, 403) else "富途服务暂时不可用。"))
    except TimeoutError:
        return JSONResponse(failure("timeout", "查询超时，未取得完整结果。"))
    except Exception:
        # An exception may contain a full request path, provider query string or local account data.
        return JSONResponse(failure("unavailable", "本次未取得可核验的数据。请检查面板相应页面。"))
