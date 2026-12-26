"""Estimate securities-only price returns. No cash balance or account identifiers leave SQLite."""

import asyncio
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from tools import cn_quotes, free_sources

_INDEX = "000300.XSHG"
_LIMIT = 520  # Also allow for a statement that predates the most recent year.
_TIMEOUT = 12
_cache = {}


@dataclass
class _Flow:
    bought: float = 0
    sold: float = 0
    changes: dict = field(default_factory=lambda: defaultdict(int))


def _ledger(db, broker):
    """Only the latest continuous run of statements can be replayed backwards."""
    spans = db.execute("SELECT start,end FROM statements WHERE broker=? ORDER BY end DESC", (broker,)).fetchall()
    if not spans:
        return None
    start, end = spans[0]
    for first, last in spans[1:]:
        if date.fromisoformat(last) + timedelta(days=1) < date.fromisoformat(start):
            break
        start = min(first, start)
    first_day = (date.fromisoformat(end) - timedelta(days=365)).isoformat()
    start = max(start, first_day)
    params = (broker, start, end)
    snapshots = {day: {} for _, day in spans if day >= start}
    for day, symbol, qty in db.execute(
        "SELECT as_of,symbol,qty FROM holdings WHERE broker=? AND as_of BETWEEN ? AND ?", params
    ):
        snapshots[day][symbol] = qty
    flows = defaultdict(_Flow)
    for day, symbol, side, qty, net in db.execute(
        "SELECT day,symbol,side,qty,net FROM trades WHERE broker=? AND day BETWEEN ? AND ?", params
    ):
        flow = flows[day]
        if side == "buy":
            flow.bought -= float(net)
            flow.changes[symbol] += qty
        else:
            flow.sold += float(net)
            flow.changes[symbol] -= qty
    return first_day, start, end, snapshots, flows


def _daily(symbol):
    if symbol == _INDEX:
        for name, fetch in (("腾讯行情", free_sources.fetch_tencent_index_daily),
                            ("东方财富", free_sources.fetch_em_index_daily)):
            rows = fetch(symbol, limit=_LIMIT)
            if rows:
                return name, rows
    else:
        quote = cn_quotes.fetch(symbol, interval="day", interval_value=1, session_count=None,
                                limit=_LIMIT, adjust="none", mode="auto")
        if quote and quote.get("ok") and quote.get("symbol") == symbol:
            return cn_quotes.SOURCES[quote["source"].removesuffix("_free")], quote["rows"]
    return "", []


async def _prices(symbols, refresh, now):
    """Bound concurrency and cache only public quotes. A missing series is never valued at zero."""
    semaphore = asyncio.Semaphore(5)
    result, sources = {}, set()
    last_close = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)

    async def load(symbol):
        saved = _cache.get(symbol)
        if saved and not refresh and saved[0] == last_close:
            name, closes = saved[1:]
        else:
            try:
                async with semaphore:
                    name, rows = await asyncio.to_thread(_daily, symbol)
                closes = {}
                for row in rows:
                    day = datetime.fromtimestamp(row["time"], cn_quotes.ZONE).date()
                    if day > last_close:
                        continue
                    value = float(row["close"])
                    if value <= 0 or not math.isfinite(value) or day.isoformat() in closes:
                        return
                    closes[day.isoformat()] = value
            except (OSError, ValueError, KeyError, IndexError, OverflowError, TypeError):
                return
            if not closes:
                return
            if symbol not in _cache and len(_cache) >= 128:
                _cache.pop(next(iter(_cache)))
            _cache[symbol] = last_close, name, closes
        sources.add(name)
        result[symbol] = closes

    try:
        await asyncio.wait_for(asyncio.gather(*(load(s) for s in symbols)), timeout=_TIMEOUT)
    except asyncio.TimeoutError:
        pass  # A fixed-quantity comparison can still work without prices for exited positions.
    return result, "、".join(sorted(sources))


def _point(day, growth, index, base):
    return dict(date=day, portfolio=round((growth - 1) * 100, 6),
                benchmark=round((index[day] / index[base] - 1) * 100, 6))


def _estimate(days, start, end, snapshots, flows, prices):
    """Infer each close's quantities; validate every available statement, including non-trading days."""
    sessions = {day for day in days if day >= start}
    if not flows.keys() <= sessions:
        return [], "成交日期与可用交易日不匹配。"
    opening = [day for day in days if day < start]
    if opening:
        sessions.add(opening[-1])
    positions = snapshots[end].copy()
    values = {}
    for day in sorted(sessions | snapshots.keys(), reverse=True):
        if day in snapshots and snapshots[day] != positions:
            return [], "成交回推与账单持仓不一致。"
        if day not in sessions:
            continue
        try:
            values[day] = math.fsum(qty * prices[symbol][day] for symbol, qty in positions.items())
        except KeyError:
            return [], "部分历史持仓缺少收盘价。"
        if day in flows:
            for symbol, delta in flows[day].changes.items():
                qty = positions.get(symbol, 0) - delta
                if qty < 0:
                    return [], "成交无法回推期初数量。"
                if qty:
                    positions[symbol] = qty
                else:
                    positions.pop(symbol, None)

    # Treat purchases (including charges) as start-of-day contributions, and sale
    # proceeds net of charges as end-of-day withdrawals from the securities sleeve.
    points, growth, previous = [], 1.0, None
    index = prices[_INDEX]
    for day in sorted(values):
        flow = flows.get(day, _Flow())
        if previous and (values[previous] or flow.bought or points):
            if not points:
                points.append(_point(previous, 1, index, previous))
            capital = values[previous] + flow.bought
            if capital:
                growth *= (values[day] + flow.sold) / capital
            points.append(_point(day, growth, index, points[0]["date"]))
        previous = day
    if not points:
        return [], "账单期间可比较的交易日不足。"
    return points, "按账单成交逐日回推，买入按日初投入、卖出按日末收回。不含账户现金和分红。"


def _simulate(days, positions, prices):
    if not positions:
        return []
    values = {}
    for day in days:
        try:
            values[day] = math.fsum(qty * prices[symbol][day] for symbol, qty in positions.items())
        except KeyError:
            continue
    if len(values) < 2:
        return []
    base = next(iter(values))
    return [_point(day, value / values[base], prices[_INDEX], base) for day, value in values.items()]


async def analyze(db, broker, refresh=False):
    """Read SQLite synchronously on its owning thread before doing any network I/O."""
    result = dict(ok=False, mode="unavailable", points=[], as_of=None, source="", reason="请先导入对账单。")
    ledger = _ledger(db, broker)
    if not ledger:
        return result
    first_day, start, end, snapshots, flows = ledger
    result["as_of"] = end
    symbols = set(snapshots[end])
    for flow in flows.values():
        symbols.update(flow.changes)
    if not symbols:
        return dict(result, reason="所选账户没有可分析的证券持仓。")
    prices, result["source"] = await _prices([_INDEX, *sorted(symbols)], refresh, datetime.now(cn_quotes.ZONE))
    days = sorted(day for day in prices.get(_INDEX, {}) if first_day <= day <= end)
    if len(days) < 2:
        return dict(result, reason="账单期间缺少可用的沪深300收盘行情。")
    points, reason = _estimate(days, start, end, snapshots, flows, prices)
    if points:
        return dict(result, ok=True, mode="estimated", points=points, reason=reason)
    fallback = _simulate(days, snapshots[end], prices)
    if not fallback:
        return dict(result, reason="持仓和沪深300共同收盘行情不足，暂时无法比较。")
    return dict(result, ok=True, mode="simulated", points=fallback,
                reason=reason + "固定期末持仓数量回看共同交易日，仅作模拟，不代表实际收益。")
