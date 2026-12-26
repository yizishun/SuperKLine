"""Public index quotes and price paths in each exchange's local time."""

import asyncio
import calendar
import math
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from tools import cn_quotes

# Tencent uses usDJI for the Dow index. usDJIA is a different security.
_INDICES = (
    ("000001.XSHG", "上证指数", "sh000001"),
    ("000300.XSHG", "沪深300", "sh000300"),
    ("399001.XSHE", "深证成指", "sz399001"),
    ("399006.XSHE", "创业板指", "sz399006"),
    ("000905.XSHG", "中证500", "sh000905"),
    ("000852.XSHG", "中证1000", "sh000852"),
    ("000688.XSHG", "科创50", "sh000688"),
    ("100.HSI", "恒生指数", "hkHSI"),
    ("100.HSTECH", "恒生科技", "hkHSTECH"),
    ("100.NDX", "纳斯达克100", "usNDX"),
    ("100.SPX", "标普500", "usINX"),
    ("100.DJIA", "道琼斯", "usDJI"),
)
_US = {"usNDX": "NDX", "usINX": "GSPC", "usDJI": "DJI"}
_ZONES = {"CN": cn_quotes.ZONE, "HK": ZoneInfo("Asia/Hong_Kong"), "US": ZoneInfo("America/New_York")}
_ERRORS = (OSError, HTTPException, KeyError, IndexError, ValueError, TypeError, OverflowError, AttributeError)
_cache = {}
_attempts = {}
_pending = {}


def _market(code):
    return "US" if code in _US else "HK" if code.startswith("hk") else "CN"


def _price(raw):
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Invalid index level")
    return value


def _quote(node, code, now):
    fields = node["qt"][code]
    if fields[2].lstrip(".") != code[2:]:
        raise ValueError("Index identity mismatch")
    fmt = ("%Y-%m-%d %H:%M:%S" if code in _US else
           "%Y/%m/%d %H:%M:%S" if code.startswith("hk") else "%Y%m%d%H%M%S")
    stamp = datetime.strptime(fields[30], fmt).replace(tzinfo=now.tzinfo)
    if stamp > now + timedelta(minutes=1):
        raise ValueError("Future index quote")
    return stamp, _price(fields[3]), _price(fields[4])


def _tencent(path, code):
    # The two public quote hosts occasionally return 5xx independently.
    try:
        doc = cn_quotes._get("https://ifzq.gtimg.cn/appstock/app/" + path)
    except HTTPError as exc:
        if exc.code < 500:
            raise
        doc = cn_quotes._get("https://web.ifzq.gtimg.cn/appstock/app/" + path)
    if doc["code"] != 0:
        raise ValueError("Index feed unavailable")
    return doc["data"][code]


def _history(code, now):
    endpoint = "usfqkline" if code in _US else "fqkline"
    node = _tencent(f"{endpoint}/get?param={code},day,,,300,qfq", code)
    rows = []
    for bar in node.get("day") or node["qfqday"]:
        day = date.fromisoformat(bar[0])
        if day > now.date() or (rows and day <= rows[-1][0]):
            raise ValueError("Unexpected index dates")
        rows.append((day, _price(bar[2])))
    if len(rows) < 2:
        raise ValueError("Missing index history")
    try:
        quote = _quote(node, code, now)
    except _ERRORS:
        quote = None
    return rows, quote


def _intraday(code, now):
    # Tencent serves a single undated point for US indices. Use exchange-timed
    # five-minute closes for those indices instead of drawing a synthetic line.
    if code in _US:
        ticker = _US[code]
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5E{ticker}?interval=5m&range=1d"
        node = cn_quotes._get(url)["chart"]["result"][0]
        meta = node["meta"]
        if meta["symbol"] != "^" + ticker or meta["exchangeTimezoneName"] != "America/New_York":
            raise ValueError("US index identity mismatch")
        stamp = datetime.fromtimestamp(meta["regularMarketTime"], now.tzinfo)
        if stamp > now + timedelta(minutes=1):
            raise ValueError("Future US index quote")
        quote = stamp, _price(meta["regularMarketPrice"]), _price(meta["chartPreviousClose"])
        closes = node["indicators"]["quote"][0]["close"]
        if len(closes) != len(node["timestamp"]):
            raise ValueError("Missing index observations")
        series = [(datetime.fromtimestamp(t, now.tzinfo), _price(c))
                  for t, c in zip(node["timestamp"], closes) if c is not None]
    else:
        node = _tencent("minute/query?code=" + code, code)
        quote = _quote(node, code, now)
        day = node["data"]["date"]
        # Hong Kong's half-day feed may repeat the final morning sample,
        # including cumulative turnover, in every afternoon slot.
        samples = [raw.split() for raw in node["data"]["data"]]
        while len(samples) > 1 and len(samples[-1]) > 2 and samples[-1][1:] == samples[-2][1:]:
            samples.pop()
        series = []
        for minute, close, *_ in samples:
            t = datetime.strptime(day + minute, "%Y%m%d%H%M").replace(tzinfo=now.tzinfo)
            series.append((t, _price(close)))
    if any(a[0] >= b[0] for a, b in zip(series, series[1:])):
        raise ValueError("Unordered index observations")
    return [(t, v) for t, v in series if t <= quote[0] + timedelta(seconds=59)], quote


def _range(rows=(), base=None, latest=None):
    if base is None and len(rows) >= 2:
        base = rows[0][1]
    if latest is None and rows:
        latest = rows[-1][1]
    delta = latest - base if base and latest else None
    return dict(base=base, change=round(delta, 4) if delta is not None else None,
                pct=round(100 * delta / base, 5) if delta is not None else None,
                points=[v for _, v in rows], labels=[str(label) for label, _ in rows])


def _since(rows, target):
    # Use the last trading session on or before a calendar boundary. A
    # truncated series entirely after that boundary cannot represent it.
    for i in range(len(rows) - 2, -1, -1):
        if rows[i][0] <= target:
            if (target - rows[i][0]).days > 14:
                break
            return _range(rows[i:])
    return _range()


def _item(spec, history, intraday, stale=False):
    symbol, name, code = spec
    market = _market(code)
    result = dict(symbol=symbol, name=name, market=market, close=None, as_of="", source="", stale=stale,
                  ranges={p: _range() for p in ("1d", "5d", "1m", "ytd")})
    rows, daily_quote = history or ([], None)
    minutes, minute_quote = intraday or ([], None)
    quotes = [q for q in (daily_quote, minute_quote) if q and (not rows or q[0].date() >= rows[-1][0])]
    if not rows and not quotes:
        return result
    if quotes:
        stamp, close, previous = max(quotes, key=lambda q: q[0])
        day = stamp.date()
        as_of = stamp.strftime("%Y-%m-%d %H:%M")
        if rows and rows[-1][0] == day:
            rows = rows[:-1]
        # A saved history may be a session behind a newly fetched quote. Only
        # join them if the preceding close matches the quote's own reference.
        if rows and (abs(rows[-1][1] - previous) > .02 or (day - rows[-1][0]).days > 14):
            rows = []
        rows = rows + [(day, close)]
    else:
        day, close = rows[-1]
        previous = rows[-2][1]
        as_of = day.isoformat()

    path = [(t.strftime("%H:%M"), value) for t, value in minutes if t.date() == day]
    if len(path) < 2:
        path = []
    result.update(close=close, as_of=as_of, source="腾讯行情")
    if code in _US:
        if not history:
            result["source"] = "Yahoo Finance"
        elif path or (minute_quote and as_of == minute_quote[0].strftime("%Y-%m-%d %H:%M")):
            result["source"] += "、Yahoo Finance"
    ranges = result["ranges"]
    ranges["1d"] = _range(path, previous, close)
    if len(rows) >= 6:
        ranges["5d"] = _range(rows[-6:])
    year, month = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    prior_month = date(year, month, min(day.day, calendar.monthrange(year, month)[1]))
    ranges["1m"] = _since(rows, prior_month)
    ranges["ytd"] = _since(rows, date(day.year - 1, 12, 31))
    return result


async def _collect(now, refresh):
    gate = asyncio.Semaphore(8)

    async def load(spec, reader):
        _, _, code = spec
        market = _market(code)
        local = now.astimezone(_ZONES[market])
        key = (code, reader)
        current = _cache.get(key)
        active = local.weekday() < 5 and 9 <= local.hour <= (15 if market == "CN" else 16)
        ttl = (90 if reader is _intraday else 1800) if active else 3600
        if not refresh:
            if current and (now - current[0]).total_seconds() < ttl:
                return
            if key in _attempts and (now - _attempts[key]).total_seconds() < 90:
                return
        _attempts[key] = now
        try:
            async with gate:
                data = await asyncio.to_thread(reader, code, local)
        except _ERRORS:
            return
        _cache[key] = (now, data)

    try:
        await asyncio.wait_for(asyncio.gather(*(load(spec, reader) for reader in (_history, _intraday)
                                               for spec in _INDICES)), timeout=13)
    except asyncio.TimeoutError:
        pass
    items = []
    for spec in _INDICES:
        code = spec[2]
        feeds = {}
        stale = False
        for reader in (_history, _intraday):
            key = (code, reader)
            cached = _cache.get(key)
            if cached and now - cached[0] < timedelta(days=2):
                feeds[reader] = cached[1]
                stale |= _attempts[key] > cached[0]
        items.append(_item(spec, feeds.get(_history), feeds.get(_intraday), stale))
    return dict(ok=any(item["close"] for item in items), items=items)


async def snapshot(refresh=False):
    """Share simultaneous requests, and retry unavailable feeds independently."""
    loop = asyncio.get_running_loop()
    task = _pending.get(loop)
    if task is None:
        task = loop.create_task(_collect(datetime.now(timezone.utc), refresh))
        _pending[loop] = task
        task.add_done_callback(lambda _: _pending.pop(loop, None))
    return await asyncio.shield(task)
