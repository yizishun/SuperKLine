"""Typed, read-only research routes over the same public feeds as the portfolio UI."""

import asyncio
import math
from datetime import date, datetime
from statistics import median

import company
import etf
import foreign_company
import foreign_fund_quotes
import foreign_sector
import industry_chain
import market
import market_breadth
import market_indices
import sector
import sector_tags
import sector_trend
from futu_client import FutuError, _PLATE, market_code


SECTIONS = {
    "company": ("overview", "financials", "valuation", "ownership", "related"),
    "sector": ("overview", "peers", "trend", "tags", "chain"),
    "etf": ("profile", "components", "overlap"),
    "market": ("indices", "breadth", "map"),
}
PERIODS = ("day", "5d", "1m", "3m")
_MESSAGES = {
    "login": "该项查询需要富途行情授权，请在面板检查连接。",
    "denied": "当前富途账户未开通该项数据。",
    "rate": "富途请求过于频繁，请稍后重试。",
    "unclassified": "该证券暂无可核实的行业分类。",
    "unavailable": "该项公开数据暂不可用，不能据此判断数值为零。",
}


def _error(code, message=None):
    return dict(ok=False, error=code, message=message or _MESSAGES[code])


def _checked(data, source):
    if not data.get("ok"):
        reason = "login" if data.get("needsLogin") else data.get("quoteError") or data.get("error")
        return _error(reason if reason in _MESSAGES else "unavailable")
    return dict(data, source=data.get("source") or source)


def _kind(symbol):
    if not isinstance(symbol, str):
        return None
    if company._STOCK.fullmatch(symbol):
        return "stock"
    if etf.listed_code(symbol[:6]) and symbol[6:] == (".XSHG" if symbol.startswith("5") else ".XSHE"):
        return "fund"
    try:
        return None if _PLATE.fullmatch(market_code(symbol)) else "foreign"
    except FutuError:
        return None


def _multiples(history):
    """Match fundamentals.html: rolling years, positive samples, inclusive latest rank."""
    end = date.fromisoformat(history["date"])
    stats = {}
    for years in (1, 3, 5):
        try:
            start = end.replace(year=end.year - years)
        except ValueError:  # February 29
            start = end.replace(year=end.year - years, day=28)
        points = [p for p in history["points"] if p["date"] > start.isoformat()]
        if not points:
            continue
        metrics = {}
        for key in ("pe", "pb", "ps"):
            if key in history.get("failed", ()):
                continue
            values = [p[key] for p in points if (p.get(key) or 0) > 0]
            latest = points[-1].get(key)
            rank = (100 * sum(v <= latest for v in values) / len(values)
                    if values and latest and latest > 0 else None)
            metrics[key] = dict(latest=latest, percentile=rank, count=len(values),
                                median=median(values) if values else None)
        stats[f"{years}y"] = dict(start=points[0]["date"], end=points[-1]["date"], metrics=metrics)
    return stats


async def _company(symbol, section, foreign):
    provider = foreign_company if foreign else company
    data = await provider.fetch(symbol, page=section)
    if data.get("nonEquity"):
        return _error("not_equity", "该标的不适用公司研究。基金请改用 etf 查询。")
    source = "东方财富"
    if foreign and section in ("valuation", "related"):
        source = "富途"
    elif foreign and data.get("caps"):
        source = "东方财富、富途" if data.get("profile") else "富途"
    if data.get("ok") and section == "valuation":
        data = dict(valuationStats=_multiples(data["history"]), **data)
    return _checked(data, source)


async def _sector(symbol, section, foreign):
    if foreign:
        if section in ("tags", "chain"):
            return _error("unsupported_market", "独立概念标签和产业链仅支持沪深个股。港美股概念请查行业概览。")
        data = await foreign_sector.fetch(symbol, page=section)
        return _checked(data, "富途、东方财富" if data.get("reportCount") else "富途")
    if section == "chain":
        data = await industry_chain.fetch(symbol)
        if data.get("ok"):
            data = dict(data, note="保留匿名代号。原料与应用不代表已核实的交易对手。")
        return _checked(data, "同花顺、东方财富（年报链接如有来自巨潮资讯）")
    if section == "tags":
        return _checked(await sector_tags.fetch(symbol), "同花顺")
    if section == "trend":
        # Never accept a client-supplied board that may belong to another stock.
        owner = await sector.fetch(symbol, page="overview")
        if not owner.get("ok") or not owner.get("board"):
            return _error("unclassified")
        data = await sector_trend.snapshot(symbol, owner["board"])
        data = dict(data, stale=bool(data.get("stale") or owner.get("stale")))
        return _checked(data, "东方财富")
    return _checked(await sector.fetch(symbol, page=section), "东方财富、腾讯行情")


async def _fund(symbol, section, foreign):
    if foreign:
        data = await foreign_company.fetch(symbol, page="fund")
        if data.get("notFund"):
            return _error("not_fund", "该证券未被识别为 ETF。")
        if not data.get("fund"):
            return _checked(dict(data, ok=False), "富途")
        fund = dict(data["fund"], stale=data.get("stale", []))
        if section == "profile":
            fund.pop("rows", None)
        elif section == "components":
            fund = await asyncio.to_thread(foreign_fund_quotes.enrich, fund)
        return dict(fund, ok=True, coverage="富途披露的前十大持仓，仅按上市代码匹配。")
    if section == "profile":
        name = await asyncio.to_thread(etf._profile, symbol[:6], datetime.now(etf.cn_quotes.ZONE).date())
        if not name:
            return _error("not_fund", "公开资料未能确认 ETF 身份。")
        return dict(ok=True, symbol=symbol, name=name, source="天天基金或腾讯行情")
    data = await asyncio.to_thread(etf.fetch, symbol)
    if data.get("etf") is False:
        return _error("not_fund", "公开资料未能确认 ETF 身份。")
    daily = data["daily"]
    return dict(data, ok=True, symbol=symbol, partial=not daily, quoteSource="腾讯行情",
                coverage="申赎清单沪深股票估算权重" if daily else "定期报告披露的部分沪深股票")


def _overlap(left, right, foreign):
    """Mirror the two comparison panes, including unknown vs zero overlap."""
    for side in (left, right):
        if not side.get("ok"):
            return side
        if not side["rows"]:
            return _error("no_holdings", f"{side['symbol']} 无可用于比较的成分股披露。")
    weights = {r["symbol"]: r["weight"] for r in left["rows"] if r["symbol"]}
    common = []
    for row in right["rows"]:
        if row["symbol"] not in weights:
            continue
        a, b = weights[row["symbol"]], row["weight"]
        shared = min(a, b) if a is not None and b is not None else None
        if foreign and shared is not None and shared <= 0:
            shared = None
        common.append(dict(symbol=row["symbol"], name=row["name"], left=a, right=b, shared=shared))
    common.sort(key=lambda r: (r["shared"] is None, -(r["shared"] or 0)))
    known = [r["shared"] for r in common if r["shared"] is not None]
    partial = (foreign or left["date"] != right["date"] or
               any(f["partial"] or any(r["weight"] is None for r in f["rows"]) for f in (left, right)))
    score = math.fsum(known) if known or not partial else None

    def info(fund):
        return {k: fund[k] for k in ("symbol", "name", "date", "source", "coverage", "stale", "as_of")
                if k in fund}

    return dict(ok=True, left=info(left), right=info(right), common=common, score=score, partial=partial,
                source="、".join(dict.fromkeys([left["source"], right["source"]])),
                method="同一上市代码的可比权重取较小值相加，单位为百分比。部分披露不归一化，空值不能视作零。")


async def _breadth():
    # market.html falls back to individual stock counts only on the same day.
    async def daily():
        try:
            return await asyncio.to_thread(market.snapshot, "day")
        except market._ERRORS:
            return {}

    live, snapshot = await asyncio.gather(market_breadth.snapshot(), daily())
    day = max(live.get("date") or "", snapshot.get("date") or "")
    if not day:
        return _error("unavailable")
    result = dict(live) if live.get("date") == day else {}
    if snapshot.get("date") == day:
        fallback = snapshot["breadth"]
        if result.get("up") is None:
            result.update({key: fallback.get(key) for key in ("up", "flat", "down")}, countsFromMap=True)
        if result.get("amount") is None:
            result.update(amount=fallback.get("amount"), amountFromMap=True)
        result["time"] = result.get("time") or snapshot.get("time")
        result["stale"] = bool(snapshot.get("stale") and (result.get("countsFromMap") or result.get("amountFromMap")))
    return dict(result, ok=True, date=day, source="东方财富、同花顺、腾讯行情", scope="沪深 A 股")


async def query(category, section, symbol=None, compare=None, period="day"):
    """Dispatch an allowlisted section only. No chart actions, account access or AI calls."""
    if not isinstance(category, str) or section not in SECTIONS.get(category, ()):
        return _error("invalid_section", "不支持该研究类别或子页。")
    if period not in PERIODS or (period != "day" and section != "map"):
        return _error("invalid_period", "只有市场热力图可指定 day、5d、1m 或 3m。")
    if compare is not None and section != "overlap":
        return _error("invalid_compare", "只有 ETF 重叠查询接受第二个标的。")
    try:
        if category == "market":
            if symbol is not None:
                return _error("invalid_symbol", "市场查询无需指定证券代码。")
            if section == "indices":
                return _checked(await market_indices.snapshot(), "腾讯行情、Yahoo Finance")
            if section == "breadth":
                return await _breadth()
            data = await asyncio.to_thread(market.snapshot, period)
            return dict(data, ok=True, scope="沪深 A 股")

        kind = _kind(symbol)
        if not kind:
            return _error("invalid_symbol", "请使用沪深、港股或美股的标准证券代码。")
        foreign = kind == "foreign"
        if category == "etf":
            if kind == "stock":
                return _error("not_fund", "沪深个股不适用 ETF 分析。")
            if section != "overlap":
                return await _fund(symbol, section, foreign)
            if compare == symbol or _kind(compare) != kind:
                return _error("invalid_compare", "请另选一只 ETF。沪深基金之间可比较，港美基金之间可比较。")
            left, right = await asyncio.gather(_fund(symbol, section, foreign), _fund(compare, section, foreign))
            return _overlap(left, right, foreign)
        if kind == "fund":
            return _error("not_equity", "该标的不适用个股研究，请改用 etf 查询。")
        if category == "company":
            return await _company(symbol, section, foreign)
        return await _sector(symbol, section, foreign)
    except market._ERRORS + (AttributeError,):
        # Keep vendor exception text (URLs, account details) out of the tool result.
        return _error("unavailable")
