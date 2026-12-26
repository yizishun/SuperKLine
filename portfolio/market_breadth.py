"""Shanghai and Shenzhen A-share breadth, price limits and matched turnover."""

import asyncio
import time
import zlib
from datetime import datetime
from http.client import HTTPException

from company import _number, _read
from tools.cn_quotes import ZONE

_EMPTY = dict(up=None, flat=None, down=None, limitUp=None, limitDown=None, amount=None,
              previousAmount=None, previousDate=None, amountTime=None, time=None)
_cache = None
_pending = None


def _day(raw):
    day = datetime.strptime(raw, "%Y%m%d").date()
    if day.weekday() >= 5 or day > datetime.now(ZONE).date():
        raise ValueError("Unexpected trading day")
    return day.isoformat()


def _count(value):
    if type(value) is not int or not 0 <= value <= 10_000:
        raise ValueError("Invalid stock count")
    return value


def _breadth():
    # Shanghai A and Shenzhen A. The composite indices also include B shares.
    doc = _read("https://push2.eastmoney.com/api/qt/ulist.np/get?secids=1.000002,0.399107"
                "&fields=f12,f13,f6,f104,f105,f106,f124", "https://quote.eastmoney.com/")
    rows = doc["data"]["diff"]
    if doc["rc"] != 0 or len(rows) != 2 or {(r["f13"], r["f12"]) for r in rows} != {(1, "000002"), (0, "399107")}:
        raise ValueError("Unexpected indices")
    times = [datetime.fromtimestamp(r["f124"], ZONE) for r in rows]
    if times[0].date() != times[1].date():
        raise ValueError("Different quote dates")
    up, down, flat = (sum(_count(r[key]) for r in rows) for key in ("f104", "f105", "f106"))
    if not up + down + flat:
        raise ValueError("Missing breadth")
    stamp = min(times)
    values = [_number(r.get("f6")) for r in rows]
    amount = sum(values) if all(v and v > 0 for v in values) else None
    return dict(date=_day(stamp.strftime("%Y%m%d")), time=stamp.strftime("%H:%M"),
                up=up, down=down, flat=flat, amount=amount)


def _limits():
    # Omit date so weekends resolve to the last trading session, not two zeroes.
    doc = _read("https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
                "?page=1&limit=1&filter=HS,GEM2STAR,ST", "https://data.10jqka.com.cn/")
    if doc["status_code"] != 0:
        raise ValueError("Limit pool unavailable")
    data = doc["data"]
    return dict(date=_day(data["date"]), limitUp=_count(data["limit_up_count"]["today"]["num"]),
                limitDown=_count(data["limit_down_count"]["today"]["num"]))


def _minutes(code):
    doc = _read("https://web.ifzq.gtimg.cn/appstock/app/day/query?code=" + code, "https://gu.qq.com/")
    series = doc["data"][code]
    if doc["code"] != 0 or series["qt"][code][2] != code[2:]:
        raise ValueError("Unexpected turnover index")
    days = {}
    for session in series["data"][:2]:
        day = _day(session["date"])
        if day in days:
            raise ValueError("Duplicate session")
        amounts = {}
        for line in session["data"]:
            minute, _, _, raw = line.split()
            # Tencent reports cumulative CNY, not per-minute amounts.
            value = _number(raw)
            if (value is not None and value > 0 and len(minute) == 4 and minute.isdigit()
                    and minute[2:] < "60" and ("0930" <= minute <= "1130" or "1300" <= minute <= "1500")):
                amounts[minute] = value
        days[day] = amounts
    return days


def _turnover(sh, sz):
    if not sh or not sz or max(sh) != max(sz):
        return None
    day = max(sh)
    minute = max(sh[day].keys() & sz[day].keys(), default=None)
    if not minute:
        return None
    result = dict(date=day, amountTime=minute[:2] + ":" + minute[2:], amount=sh[day][minute] + sz[day][minute])
    # Never compare a partial trading day with yesterday's full session.
    if len(sh) == len(sz) == 2 and min(sh) == min(sz):
        previous = min(sh)
        if minute in sh[previous] and minute in sz[previous]:
            result.update(previousDate=previous, previousAmount=sh[previous][minute] + sz[previous][minute])
    return result


async def _load():
    global _cache

    async def read(fn, *args):
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=6)
        except (OSError, HTTPException, EOFError, zlib.error, ValueError, TypeError, KeyError,
                IndexError, OverflowError, AttributeError, asyncio.TimeoutError):
            return None

    quotes, limits, sh, sz = await asyncio.gather(read(_breadth), read(_limits), read(_minutes, "sh000002"),
                                                read(_minutes, "sz399107"))
    parts = (quotes, limits, _turnover(sh, sz))
    latest = max((p["date"] for p in parts if p), default=None)
    result = dict(_EMPTY, ok=bool(latest), date=latest)
    for part in parts:
        if part and part["date"] == latest:
            result.update(part)
    if result["amount"] and not result["amountTime"]:
        result["amountTime"] = result["time"]
    if not result["time"]:
        result["time"] = result["amountTime"]
    _cache = time.monotonic(), result
    return result


async def snapshot(refresh=False):
    """Share concurrent loads and cap repeated manual requests even after failure."""
    global _pending
    if _cache:
        timestamp, result = _cache
        ttl = 10 if refresh else 60 if result["ok"] else 20
        if time.monotonic() - timestamp < ttl:
            return result.copy()
    if _pending is None or _pending.done():
        _pending = asyncio.create_task(_load())
    return (await asyncio.shield(_pending)).copy()
