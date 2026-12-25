"""Public unadjusted mainland stock / listed fund candles, with no account data."""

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

ZONE = ZoneInfo("Asia/Shanghai")
# Opt in per request. Other plugin clients keep their existing provider policy.
policy = ContextVar("cn_quote_policy", default="native")
SOURCES = {"auto": "自动", "tencent": "腾讯行情", "eastmoney": "东方财富", "native": "插件默认"}
_MARKETS = {"XSHG": ("sh", "1"), "XSHE": ("sz", "0")}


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
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    while len(rows) < limit:
        count = min(640, max(2, limit - len(rows)))
        doc = _get(f"{url}?param={ticker},day,,{end},{count},")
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
    match = re.fullmatch(
        r"((?:60|68|50|51|52|56|58)[0-9]{4})\.(XSHG)|((?:00|30|15|16|18)[0-9]{4})\.(XSHE)", symbol
    )
    supported = (
        match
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
