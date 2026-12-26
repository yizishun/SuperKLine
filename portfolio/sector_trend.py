"""Compare A shares with a daily equal-weight industry basket and the CSI 300."""

import asyncio
import calendar
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

import company
import market
import market_indices
from tools import free_sources
from tools.cn_quotes import ZONE

_MONTHS = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}
_SIZE = 10000
_ERRORS = market._ERRORS + (asyncio.TimeoutError, AttributeError)
_cache = {}
_pending = {}


def _benchmark(now, cutoff):
    try:
        rows, _ = market_indices._history("sh000300", now)
        source = "腾讯行情"
    except _ERRORS:
        bars = free_sources.fetch_em_index_daily("000300.XSHG", limit=300) or []
        rows = [(datetime.fromtimestamp(b["time"], ZONE).date(), b["close"]) for b in bars]
        source = "东方财富"
    prices = {}
    for day, value in rows:
        if day <= cutoff:
            if day in prices or not market._positive(value):
                raise ValueError("Invalid CSI 300 close")
            prices[day] = float(value)
    if not prices or (cutoff - max(prices)).days > 14:
        raise ValueError("Missing CSI 300 history")
    return source, prices


def _page(board, start, end, page):
    # Bound both the dates and the ordering, so a new session cannot shift
    # rows between pages while requests are in flight.
    query = urlencode(dict(
        reportName=market._REPORT, columns="BOARD_CODE,BOARD_NAME,SECUCODE,TRADE_DATE,CHANGE_RATE",
        filter=f"""(BOARD_CODE="{board}")(TRADE_DATE>='{start}')(TRADE_DATE<='{end}')""",
        sortColumns="TRADE_DATE,SECUCODE", sortTypes="-1,1", pageSize=_SIZE, pageNumber=page,
        source="WEB", client="WEB"))
    doc = company._read("https://datacenter-web.eastmoney.com/api/data/v1/get?" + query,
                        "https://data.eastmoney.com/")
    result = doc["result"]
    count, pages, rows = result["count"], result["pages"], result["data"]
    if (not 1 <= page <= pages <= 10 or pages != math.ceil(count / _SIZE)
            or len(rows) != min(_SIZE, count - (page - 1) * _SIZE)):
        raise ValueError("Invalid sector page")
    return count, pages, rows


def _universe(board, start, end, pages):
    count, _, first = pages[0]
    industry = company._text(first[0]["BOARD_NAME"])
    history = defaultdict(dict)
    for total, _, rows in pages:
        if total != count:
            raise ValueError("Changing sector archive")
        for row in rows:
            day = date.fromisoformat(row["TRADE_DATE"][:10])
            if (not start <= day <= end or row["BOARD_CODE"] != board or not industry
                    or company._text(row["BOARD_NAME"]) != industry):
                raise ValueError("Wrong sector or session")
            symbol = market._symbol(row)
            if not symbol:  # Match the Shanghai/Shenzhen universe of the sector table.
                continue
            rate = company._number(row["CHANGE_RATE"])
            if symbol in history[day] or (rate is not None and rate <= -100):
                raise ValueError("Invalid sector return")
            history[day][symbol] = rate
    if not history or (end - max(history)).days > 14:
        raise ValueError("Missing sector history")
    return industry, dict(history)


async def _archive(key, now, cutoff):
    if key == "benchmark":
        return await asyncio.to_thread(_benchmark, now, cutoff)

    def chunk(offset):
        # A single year-long query is slow even for small industries. Split
        # into three disjoint windows with at most three requests in flight.
        end = cutoff - timedelta(days=offset)
        start = end - timedelta(days=131)
        pages = [_page(key, start, end, 1)]
        for n in range(2, pages[0][1] + 1):
            pages.append(_page(key, start, end, n))
        return _universe(key, start, end, pages)

    chunks = await asyncio.gather(*(asyncio.to_thread(chunk, offset) for offset in (0, 132, 264)),
                                  return_exceptions=True)
    if isinstance(chunks[0], Exception):
        raise chunks[0]
    name, history = chunks[0]
    for older in chunks[1:]:
        if isinstance(older, Exception) or older[0] != name:
            break  # A failed older window must not discard the latest three months.
        history.update(older[1])
    return name, history


async def _load(key, now, cutoff, refresh):
    # Reuse the same archive when navigating among peers, without caching
    # any account information or downloading hundreds of individual charts.
    saved = _cache.get(key)
    if saved and not refresh and saved[0] == cutoff and (
            (max(saved[2][1]) == cutoff and (cutoff - min(saved[2][1])).days >= 366)
            or (now - saved[1]).total_seconds() < 900):
        return saved[2], False
    task_key = (asyncio.get_running_loop(), key, cutoff)
    task = _pending.get(task_key)
    if task is None:
        task = asyncio.create_task(asyncio.wait_for(_archive(key, now, cutoff), timeout=15))
        _pending[task_key] = task
        task.add_done_callback(lambda _: _pending.pop(task_key, None))
    try:
        data = await asyncio.shield(task)
    except _ERRORS:
        if saved and now - saved[1] < timedelta(days=3):
            return saved[2], True
        return None, False
    if len(_cache) >= 10 and key not in _cache:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (cutoff, now, data)
    return data, False


def _target(end, months):
    year, month = divmod(end.year * 12 + end.month - 1 - months, 12)
    return date(year, month + 1, min(end.day, calendar.monthrange(year, month + 1)[1]))


def _sessions(history, prices):
    end = min(max(history), max(prices))
    if end not in history or end not in prices:
        raise ValueError("No common closing session")
    # Never bridge a gap in either source with the other source's returns.
    days = []
    for day in sorted(prices.keys() | history.keys(), reverse=True):
        if day > end:
            continue
        if day not in prices or day not in history:
            break
        days.append(day)
    return days[::-1]


def _window(days, period):
    boundary = _target(days[-1], _MONTHS[period])
    for i in range(len(days) - 1, -1, -1):
        if days[i] <= boundary:
            return (days[i:] if (boundary - days[i]).days <= 14 else []), False
    if period == "1m" and len(days) >= 2:
        return days, True
    return [], False


def _percent(growth):
    value = 100 * (growth - 1)
    if not math.isfinite(value):
        raise ValueError("Invalid cumulative change")
    return round(value, 6)


def _paths(symbol, history, prices):
    days = _sessions(history, prices)
    if symbol not in history[days[-1]]:
        raise ValueError("Missing issuer")
    # An IPO's first-day pop is not an investable close-to-close return:
    # require membership on both dates.
    daily = {}
    for i in range(len(days) - 1, 0, -1):
        day = days[i]
        before = history.get(days[i - 1], {})
        current = history.get(day, {})
        if symbol not in before or current.get(symbol) is None:
            break
        rates = [v for s, v in current.items() if s in before and v is not None]
        daily[day] = current[symbol], math.fsum(rates) / len(rates), len(rates)
    days = days[-len(daily) - 1:]
    ranges = {}
    for period in _MONTHS:
        window, partial = _window(days, period)
        result = ranges[period] = dict(points=[], count=0, minCount=0, maxCount=0, partial=partial)
        if not window:
            continue
        base = window[0]
        points = [dict(date=base.isoformat(), stock=0, industry=0, benchmark=0)]
        stock = basket = 1
        counts = []
        for day in window[1:]:
            change, average, count = daily[day]
            stock *= 1 + change / 100
            basket *= 1 + average / 100
            points.append(dict(date=day.isoformat(), stock=_percent(stock), industry=_percent(basket),
                               benchmark=_percent(prices[day] / prices[base])))
            counts.append(count)
        result.update(points=points, count=counts[-1], minCount=min(counts), maxCount=max(counts))
    return days[-1], ranges


async def _feeds(board, refresh):
    if not isinstance(board, str) or not re.fullmatch(r"[0-9]{6}", board):
        raise ValueError("Invalid industry")
    now = datetime.now(ZONE)
    cutoff = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    (archive, old), (benchmark, delayed) = await asyncio.gather(
        _load(board, now, cutoff, refresh), _load("benchmark", now, cutoff, refresh))
    if not archive or not benchmark:
        raise ValueError("Missing sector or benchmark")
    name, history = archive
    source, prices = benchmark
    return name, history, source, prices, old or delayed or max(history) != max(prices)


async def annual(board, refresh=False):
    """Compound each peer's complete daily history once, on the chart's 1Y window."""
    try:
        _, history, _, prices, stale = await _feeds(board, refresh)
        days, _ = _window(_sessions(history, prices), "1y")
        if not days:
            raise ValueError("Incomplete year")
        growth = dict.fromkeys(history[days[0]], 1.0)
        for day in days[1:]:
            rates = history[day]
            growth = {s: g * (1 + rates[s] / 100) for s, g in growth.items() if rates.get(s) is not None}
        changes = {s: _percent(g) for s, g in growth.items()}
    except _ERRORS:
        return dict(ok=False, date="", baseDate="", stale=False, changes={})
    return dict(ok=bool(changes), date=days[-1].isoformat(), baseDate=days[0].isoformat(),
                stale=stale, changes=changes)


async def snapshot(symbol, board, refresh=False):
    """Return cumulative percentage changes rebased at the same trading close."""
    if not isinstance(symbol, str) or not company._STOCK.fullmatch(symbol):
        return {"ok": False}
    try:
        name, history, source, prices, stale = await _feeds(board, refresh)
        end, ranges = _paths(symbol, history, prices)
    except _ERRORS:
        return {"ok": False}
    return dict(ok=any(r["points"] for r in ranges.values()), symbol=symbol, board=board, industry=name,
                date=end.isoformat(), source="东方财富" if source == "东方财富" else "东方财富、" + source,
                stale=stale,
                method="沪深行业成分每日等权，含本股，按日涨跌幅复合计算", ranges=ranges)
