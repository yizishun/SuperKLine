"""Public Shanghai/Shenzhen equity breadth, sector returns and heat-map constituents."""

import calendar
import math
import threading
import time
import zlib
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from urllib.parse import urlencode

import company
import market_quotes
from tools.cn_quotes import ZONE

_REPORT = "RPT_VALUEANALYSIS_DET"
_ERRORS = (OSError, HTTPException, EOFError, zlib.error, ValueError, KeyError, IndexError, TypeError, OverflowError)
_lock = threading.Lock()
_cache = {}


def _rows(doc, *, empty=False):
    if empty and isinstance(doc, dict) and doc.get("code") == 9201 and doc.get("result") is None:
        return []
    result = doc["result"]
    rows = result["data"]
    if not isinstance(rows, list) or not rows or len(rows) != result["count"]:
        raise ValueError("Incomplete market snapshot")
    return rows


def _calendar(today):
    # Use a small slice of the same daily archive. It includes suspended shares,
    # and unlike counting weekdays it respects the exchange's holiday calendar.
    start = (today - timedelta(days=130)).isoformat()
    condition = f"""(TRADE_DATE>='{start}')(SECURITY_CODE>="600000")(SECURITY_CODE<="600010")"""
    rows = _rows(company._query(_REPORT, condition, "TRADE_DATE", 2000, columns="TRADE_DATE"))
    days = sorted({company._date(row["TRADE_DATE"]) for row in rows})
    if not days[0] or days[0] < start or days[-1] > today.isoformat() or len(days) < 6:
        raise ValueError("Invalid market calendar")
    return days


def _base(days, period):
    if period in ("day", "5d"):
        return days[-2 if period == "day" else -6]
    end = date.fromisoformat(days[-1])
    year, month = divmod(end.year * 12 + end.month - 1 - int(period[0]), 12)
    target = date(year, month + 1, min(end.day, calendar.monthrange(year, month + 1)[1]))
    for day in reversed(days):
        if day <= target.isoformat() and (target - date.fromisoformat(day)).days <= 14:
            return day
    raise ValueError("Missing comparison session")


def _symbol(row):
    code, exchange = company._text(row["SECUCODE"]).split(".")
    symbol = code + {"SH": ".XSHG", "SZ": ".XSHE"}.get(exchange, "")
    return symbol if company._STOCK.fullmatch(symbol) else None


def _positive(value):
    n = company._number(value)
    return n if n and n > 0 else None


def _prices(day, detailed=False):
    columns = "SECUCODE,TRADE_DATE,CLOSE_PRICE"
    if detailed:
        columns += ",SECURITY_NAME_ABBR,BOARD_NAME,TOTAL_MARKET_CAP,CHANGE_RATE"
    rows = _rows(company._query(_REPORT, f"(TRADE_DATE='{day}')", "SECUCODE", 8500, columns=columns))
    result = {}
    for row in rows:
        if row["TRADE_DATE"][:10] != day:
            raise ValueError("Inconsistent market dates")
        symbol = _symbol(row)
        if not symbol:
            continue
        if symbol in result:
            raise ValueError("Duplicate security")
        close = _positive(row.get("CLOSE_PRICE"))
        if detailed:
            result[symbol] = dict(symbol=symbol, name=company._text(row["SECURITY_NAME_ABBR"]) or symbol[:6],
                                  industry=company._text(row.get("BOARD_NAME")) or "未分类",
                                  cap=_positive(row.get("TOTAL_MARKET_CAP")), close=close,
                                  dayChange=company._number(row.get("CHANGE_RATE")) if close else None)
        elif close:
            result[symbol] = close
    if not result:
        raise ValueError("No mainland stock data")
    return result


def _suspended(day):
    condition = f"""(MARKET="全部")(DATETIME='{day}')"""
    rows = _rows(company._query("RPT_CUSTOM_SUSPEND_DATA_INTERFACE", condition, "SUSPEND_START_DATE", 500), empty=True)
    suspended = set()
    # The endpoint also returns next week's notices and resumed securities.
    for row in rows:
        start = row["SUSPEND_START_TIME"]
        end = row.get("SUSPEND_END_TIME")
        if start <= day + " 09:30:00" and (not end or end >= day + " 15:00:00"):
            suspended.add(_symbol(row))
    return suspended


@lru_cache(maxsize=8)
def _actions(start, end):
    """Tax-inclusive cash and bonus shares per ten shares on each ex-date."""
    condition = f"(EX_DIVIDEND_DATE>'{start}')(EX_DIVIDEND_DATE<='{end}')"
    events = defaultdict(list)
    total = 0
    page = 1
    while True:
        query = urlencode(dict(reportName="RPT_SHAREBONUS_DET", filter=condition,
                               columns="SECUCODE,EX_DIVIDEND_DATE,BONUS_IT_RATIO,PRETAX_BONUS_RMB",
                               sortColumns="EX_DIVIDEND_DATE,SECUCODE", sortTypes="-1,-1",
                               pageSize=500, pageNumber=page, source="WEB", client="WEB"))
        doc = company._read("https://datacenter-web.eastmoney.com/api/data/v1/get?" + query,
                            "https://data.eastmoney.com/")
        if page == 1 and isinstance(doc, dict) and doc.get("code") == 9201 and doc.get("result") is None:
            break
        result = doc["result"]
        if not result["data"] or not 1 <= result["pages"] <= 20:
            raise ValueError("Invalid action pages")
        total += len(result["data"])
        for row in result["data"]:
            symbol = _symbol(row)
            if not symbol:
                continue
            day = row["EX_DIVIDEND_DATE"][:10]
            bonus = company._number(row.get("BONUS_IT_RATIO")) or 0
            cash = company._number(row.get("PRETAX_BONUS_RMB")) or 0
            if not start < day <= end or bonus < 0 or cash < 0 or any(e[0] == day for e in events[symbol]):
                raise ValueError("Invalid action")
            events[symbol].append((day, bonus / 10, cash / 10))
        if page == result["pages"]:
            if total != result["count"]:
                raise ValueError("Incomplete action history")
            break
        page += 1
    return dict(events)


def _change(base, close, actions):
    if not base or not close:
        return None
    shares, cash = 1, 0
    for _, bonus, dividend in sorted(actions):
        cash += shares * dividend
        shares *= 1 + bonus
    return round(100 * ((close * shares + cash) / base - 1), 6)


def _summary(rows, field):
    values = [r[field] for r in rows if r[field] is not None]
    up, down = sum(v > 0 for v in values), sum(v < 0 for v in values)
    # Missing live quotes have no close. A suspended security in the daily archive
    # still has a carried close but no day change or turnover.
    amounts = [r["amount"] for r in rows if r["dayChange"] is not None or r["close"] is None]
    return dict(count=len(rows), up=up, down=down, flat=len(values) - up - down, missing=len(rows) - len(values),
                change=math.fsum(values) / len(values) if values else None,
                amount=math.fsum(amounts) if amounts and all(amounts) else None)


def _compose(period, days, prices, quotes, suspended):
    quote_day = quotes.get("date", "")
    ticks = quotes.get("quotes", {})
    if quote_day < days[-1] or len(ticks) < len(prices) * .95:
        ticks = {}
    live = bool(ticks and quote_day > days[-1])
    if live:
        days = [*days, quote_day]
    day, base = days[-1], _base(days, period)
    adjusted = period != "day"
    earlier, actions = {}, {}
    if adjusted:
        earlier = _history(base)
        try:
            actions = _actions(base, day)
        except _ERRORS:
            adjusted = False
    groups, stocks = defaultdict(list), []
    for symbol, price in prices.items():
        row = dict(price)
        tick = ticks.get(symbol, {})
        row["amount"] = tick.get("amount")
        if live:
            close = tick.get("close")
            cap = price["cap"]
            row.update(close=close, dayChange=tick.get("change"),
                       cap=cap * close / price["close"] if cap and close and price["close"] else None)
        elif row["dayChange"] == 0 and not row["amount"] and (suspended is None or symbol in suspended):
            row["dayChange"] = None
        row["change"] = row["dayChange"]
        if period != "day" and row["dayChange"] is not None:
            row["change"] = _change(earlier.get(symbol), row["close"], actions.get(symbol, ()))
        stocks.append(row)
        groups[row["industry"]].append(row)
    sectors = []
    for name, members in groups.items():
        cap = math.fsum(r["cap"] for r in members if r["cap"]) or None
        sectors.append(dict(name=name, cap=cap, **_summary(members, "change")))
    breadth = dict(_summary(stocks, "dayChange"), limitUp=None, limitDown=None, previousAmount=None)
    return dict(period=period, date=day, baseDate=base, live=live, time=quotes.get("time", "") if live else "",
                source="东方财富 · 腾讯行情" if ticks else "东方财富", stale=False, adjusted=adjusted, breadth=breadth,
                industries=sorted(sectors, key=lambda r: -(r["cap"] or 0)),
                stocks=sorted(stocks, key=lambda r: -(r["cap"] or 0)))


_history = lru_cache(maxsize=8)(_prices)


def snapshot(period="day", refresh=False):
    """Share one consistent price universe across tabs, never caching portfolio data."""
    if period not in ("day", "5d", "1m", "3m"):
        raise ValueError("Unknown market period")
    now = datetime.now(ZONE)
    with _lock:
        try:
            cached = _cache.get("universe")
            if refresh or not cached or now.date() != cached[0] or time.monotonic() - cached[1] >= 300:
                days = _calendar(now.date())
                prices = _prices(days[-1], detailed=True)
                try:
                    suspended = _suspended(days[-1])
                except _ERRORS:
                    suspended = None
                _cache["universe"] = (now.date(), time.monotonic(), days, prices, suspended)
            else:
                _, _, days, prices, suspended = cached
            try:
                quotes = market_quotes.latest(prices, refresh=refresh)
            except _ERRORS:
                quotes = {}
            result = _compose(period, days, prices, quotes, suspended)
        except _ERRORS as exc:
            if period not in _cache:
                raise ValueError("Market snapshot unavailable") from exc
            return dict(_cache[period], stale=True)
        _cache[period] = result
        return dict(result)
