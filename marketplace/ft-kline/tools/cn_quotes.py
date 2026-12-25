"""Public unadjusted mainland stock / listed fund candles and order books, with no account data."""

from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timedelta
from http.client import HTTPException
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from tools import free_sources

ZONE = ZoneInfo("Asia/Shanghai")
# Opt in per request. Other plugin clients keep their existing provider policy.
policy = ContextVar("cn_quote_policy", default="native")
SOURCES = {"auto": "自动", "tencent": "腾讯行情", "eastmoney": "东方财富", "native": "插件默认"}
_DAILY_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_MARKETS = {"XSHG": ("sh", "1"), "XSHE": ("sz", "0")}


def supports_symbol(symbol: str) -> bool:
    return (
        re.fullmatch(
            r"((?:60|68|50|51|52|53|56|58)[0-9]{4})\.(XSHG)|((?:00|30|15|16|18)[0-9]{4})\.(XSHE)", symbol
        )
        is not None
    )


def _get(url):
    req = Request(url, headers={"User-Agent": "SuperKLine/0.9 (public chart)"})
    with urlopen(req, timeout=4) as response:
        return json.loads(response.read(2_000_000))


def _tencent(code, market, step, limit):
    ticker = _MARKETS[market][0] + code
    if step:
        url = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
        key = "m" + str(step)
        doc = _get(f"{url}?param={ticker},{key},,{max(limit, 250 if step == 1 else 260)}")
        node = doc["data"][ticker]
        if doc["code"] != 0:
            raise ValueError("Tencent query failed")
        return node["qt"][ticker][1], node[key]
    rows, end = [], ""
    while len(rows) < limit:
        count = min(640, max(2, limit - len(rows)))
        doc = _get(f"{_DAILY_URL}?param={ticker},day,,{end},{count},")
        if doc["code"] != 0:
            raise ValueError("Tencent query failed")
        if rows and not doc["data"]:
            break
        node = doc["data"][ticker]
        if not rows:
            name = node["qt"][ticker][1]
        page = node["day"]  # Never substitute qfqday for an unadjusted series.
        if rows and page and page[-1][0] >= rows[0][0]:
            raise ValueError("Non-advancing daily cursor")
        rows = page + rows
        if len(page) < count:
            break
        end = (datetime.strptime(rows[0][0], "%Y-%m-%d") - timedelta(days=1)).date().isoformat()
    return name, rows


def _eastmoney(code, market, step, limit):
    venue = _MARKETS[market][1]
    url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={venue}.{code}"
        f"&klt={step or 101}&fqt=0&end=20500101&lmt={limit}"
        "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
    )
    doc = _get(url)
    data = doc["data"]
    if doc["rc"] != 0 or data["code"] != code or str(data["market"]) != venue:
        raise ValueError("Wrong instrument")
    return data["name"], [s.split(",") for s in data["klines"]]


def _rows(bars, step, sessions, limit, *, now):
    """Bar close in exchange time. Both feeds report mainland volume in lots."""
    days = defaultdict(list)
    auction = {}
    previous = 0
    for raw in bars:
        stamp, *values = raw[:6]
        date_fmt = ("%Y%m%d%H%M" if stamp.isdigit() else "%Y-%m-%d %H:%M") if step else "%Y-%m-%d"
        dt = datetime.strptime(stamp, date_fmt).replace(tzinfo=ZONE)
        if not step:
            dt = dt.replace(hour=15)
        ts = int(dt.timestamp())
        if ts <= previous or dt.date() > now.date():
            raise ValueError("Invalid candle time")
        previous = ts
        o, c, h, low, lots = map(float, values)
        if not (
            all(map(math.isfinite, (o, c, h, low, lots)))
            and lots >= 0
            and 0 < low <= min(o, c) <= max(o, c) <= h
        ):
            raise ValueError("Invalid OHLCV")
        day = dt.date()
        row = dict(time=ts, open=o, high=h, low=low, close=c, volume=lots * 100)
        if step:
            minute = dt.hour * 60 + dt.minute
            if minute == 570:
                # Tencent separates the opening auction at 09:30 on m1.
                auction[day] = row
                continue
            if minute % step or not (570 < minute <= 690 or 780 < minute <= 900):
                raise ValueError("Invalid exchange interval")
            row.update(open_time=ts - 60 * step, session="morning" if minute <= 690 else "afternoon")
            if minute == 570 + step and day in auction:
                first = auction[day]
                row.update(
                    open=first["open"],
                    high=max(h, first["high"]),
                    low=min(low, first["low"]),
                    volume=row["volume"] + first["volume"],
                )
        days[day].append(row)
    chosen = list(days)[-sessions:] if step else list(days)
    if step:
        if len(chosen) < sessions:
            raise ValueError("Too few sessions")
        for day in chosen:
            bars_for_day = days[day]
            full = day < now.date() or now.hour >= 15
            if full and len(bars_for_day) != 240 // step:
                raise ValueError("Incomplete session")
            if not full:
                last = datetime.fromtimestamp(bars_for_day[-1]["time"], ZONE)
                end = last.hour * 60 + last.minute
                elapsed = end - 570 - (90 if end > 690 else 0)
                if len(bars_for_day) != elapsed // step:
                    raise ValueError("Incomplete trading session")
    result = [bar for day in chosen for bar in days[day]][-limit:]
    if len(result) < 2:
        raise ValueError("Too few candles")
    return result


def fetch(symbol, *, interval, interval_value, session_count, limit, adjust, mode):
    """Return None for the native route. Never splice providers within one chart."""
    if mode == "native":
        return None
    if mode not in SOURCES:
        raise ValueError("Unknown candle source")
    step = interval_value if interval == "minute" else 0
    sessions = session_count or 1
    supported = (
        supports_symbol(symbol)
        and adjust == "none"
        and (
            (interval == "day" and interval_value == 1)
            or (interval == "minute" and (step, sessions) in ((1, 1), (5, 5)) and limit >= 240)
        )
    )
    if not supported:
        if mode == "auto":
            return None
        return dict(
            ok=False,
            error="unsupported_source_request",
            message="该来源仅支持沪深股票和场内基金的不复权日线、1D、5D。请切回自动。",
        )
    code, market = symbol.split(".")
    limit = max(2, min(int(limit), 4000 if not step else 300))
    providers = {"tencent": _tencent, "eastmoney": _eastmoney}
    for source in providers if mode == "auto" else [mode]:
        try:
            name, bars = providers[source](code, market, step, limit)
            rows = _rows(bars, step, sessions, limit, now=datetime.now(ZONE))
        except (
            OSError,
            HTTPException,
            KeyError,
            IndexError,
            ValueError,
            TypeError,
            OverflowError,
            AttributeError,
        ):
            continue
        output = dict(
            ok=True,
            symbol=symbol,
            name=name,
            source=source + "_free",
            interval=interval,
            interval_value=interval_value,
            adjust="none",
            instrument_type="etf" if code.startswith(("15", "16", "18", "5")) else "stock",
            rows=rows,
            count=len(rows),
            updated_at=int(time.time()),
            volume_unit="shares",
            exchange_timezone=ZONE.key,
            as_of=rows[-1]["time"],
            transport="https",
        )
        if step:
            output.update(
                session_count=sessions,
                requested_sessions=sessions,
                available_sessions=sessions,
                sessions=sorted({row["session"] for row in rows}),
                timestamp_convention="bar_close",
            )
        if mode == "auto" and source == "eastmoney":
            output["fallback_from"] = "tencent_free"
        return output
    if mode == "auto":
        return None
    return dict(
        ok=False,
        error="public_source_unavailable",
        message=SOURCES[mode] + "未返回完整有效的行情，请切换来源或重试。",
    )


def _book_side(fields, offset, direction):
    """Five levels, best first. A limit move can leave one side empty."""
    levels = []
    for i in range(offset, offset + 10, 2):
        price = float(fields[i] or 0)
        lots = int(fields[i + 1] or 0)
        if price == 0 and lots == 0:
            levels.append(None)
            continue
        if not math.isfinite(price) or price <= 0 or lots <= 0:
            raise ValueError("Invalid order book level")
        if levels and (not levels[-1] or (price - levels[-1]["price"]) * direction <= 0):
            raise ValueError("Non-contiguous or unordered price levels")
        levels.append({"price": price, "lots": lots})
    return levels


def _book_timing(now, stamp):
    """Shanghai wall-clock windows control polling, not a guarantee of trading or tick freshness."""
    for delta in range(4):
        day = now + timedelta(days=delta)
        if day.weekday() >= 5:
            continue
        for hour, minute, length in ((9, 15, 135), (13, 0, 120)):
            start = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if now < start:
                pause = not delta and hour == 13
                return ("午间快照" if pause else "休市快照"), math.ceil((start - now).total_seconds())
            if now < start + timedelta(minutes=length):
                if stamp.date() != now.date():
                    return "非当日快照", 60
                if (now - stamp).total_seconds() > 15:
                    return "报价延迟", 15
                return "盘中快照", 3
    raise ValueError("No upcoming weekday")


def _parse_book(symbol, ticker, text, now):
    match = re.fullmatch(r'v_(\w+)="([^"]+)";?', text.strip())
    if not match or match[1] != ticker:
        raise ValueError("Unexpected quote response")
    return _book_fields(symbol, ticker, match[2].split("~"), now)


def _book_fields(symbol, ticker, fields, now):
    if not isinstance(fields, list) or not all(isinstance(v, str) for v in fields[:31]):
        raise ValueError("Unexpected quote fields")
    if len(fields) < 31 or fields[2] != ticker[2:] or not re.fullmatch(r"\d{14}", fields[30]):
        raise ValueError("Invalid quote identity or time")
    stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=ZONE)
    if stamp > now + timedelta(minutes=1):
        raise ValueError("Future quote time")
    last, previous = (float(value or 0) for value in fields[3:5])
    if not all(math.isfinite(value) and value >= 0 for value in (last, previous)):
        raise ValueError("Invalid quote price")
    status, refresh = _book_timing(now, stamp)
    return dict(
        symbol=symbol,
        name=fields[1],
        source="腾讯行情",
        as_of=stamp.strftime("%Y-%m-%d %H:%M:%S"),
        status=status,
        refresh_after=refresh,
        digits=3 if ticker[2:].startswith(("15", "16", "18", "5")) else 2,
        last=last or None,
        previous=previous or None,
        bids=_book_side(fields, 9, -1),
        asks=_book_side(fields, 19, 1),
    )


def fetch_book(symbol):
    """One public snapshot, independent of the candle source. No account or chart state."""
    if not supports_symbol(symbol):
        raise ValueError("Unsupported symbol")
    code, market = symbol.split(".")
    ticker = _MARKETS[market][0] + code
    text = free_sources._http_get_text(f"{free_sources.TENCENT_SOURCE_URL}/q={ticker}")
    if text:
        return _parse_book(symbol, ticker, text, datetime.now(ZONE))
    # The daily endpoint embeds the original quote in qt. Never derive depth from bars.
    try:
        doc = _get(f"{_DAILY_URL}?param={ticker},day,,,2,")
        if doc["code"] != 0:
            raise ValueError("Quote feed unavailable")
        fields = doc["data"][ticker]["qt"][ticker]
    except (KeyError, TypeError, HTTPException) as exc:
        raise ValueError("Missing quote fallback") from exc
    return _book_fields(symbol, ticker, fields, datetime.now(ZONE))
