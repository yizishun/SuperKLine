"""Rebase a HK/US stock and its industry index on shared exchange dates."""

import calendar
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from zoneinfo import ZoneInfo

from futu_client import market_code, request

_MARKETS = {
    "HK": ("HK.800000", "恒生指数", ZoneInfo("Asia/Hong_Kong")),
    "US": ("US..SPX", "标普500指数", ZoneInfo("America/New_York")),
}
_MONTHS = {"1m": 1, "3m": 3, "6m": 6, "1y": 12}
_LIMIT = 280


def _closes(code, adjust, today):
    data = request("kline", code, ktype=2, num=_LIMIT, autype=adjust)
    rows = data.get("kline_list") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not 2 <= len(rows) <= _LIMIT:
        raise ValueError("Missing daily closes")
    values = {}
    previous = date.min
    for row in rows:
        if not isinstance(row, dict) or row.get("code") != code:
            raise ValueError("Unexpected daily security")
        raw = str(row.get("date"))
        if not re.fullmatch(r"[0-9]{8}", raw):
            raise ValueError("Invalid session date")
        day = date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
        close = row.get("close_price")
        if (not previous < day <= today or type(close) not in (float, int)
                or not math.isfinite(close) or close <= 0):
            raise ValueError("Invalid daily close")
        values[day] = close
        previous = day
    return values


def _window(days, months):
    end = days[-1]
    year, m = divmod(end.year * 12 + end.month - 1 - months, 12)
    target = date(year, m + 1, min(end.day, calendar.monthrange(year, m + 1)[1]))
    for i in reversed(range(len(days))):
        if days[i] <= target:
            return (days[i:] if (target - days[i]).days <= 14 else []), False
    # For a recent listing show only its actual, shorter first month.
    return (days, True) if months == 1 else ([], False)


def _change(value, base):
    change = (value / base - 1) * 100
    if not math.isfinite(change):
        raise ValueError("Invalid relative performance")
    return round(change, 6)


def fetch(symbol, board):
    """Use current daily candles. Today's last price can still move during trading."""
    if not isinstance(symbol, str) or not isinstance(board, str):
        raise ValueError("Expected a stock and industry")
    code = market_code(symbol)
    market = code.partition(".")[0]
    if not re.fullmatch(market + r"\.LIST[0-9]+", board) or code == board:
        raise ValueError("Expected a same-market industry")
    index, name, zone = _MARKETS[market]
    today = datetime.now(zone).date()
    with ThreadPoolExecutor(max_workers=3) as pool:
        equity = pool.submit(_closes, code, 3, today)
        sector = pool.submit(_closes, board, 0, today)
        benchmark = pool.submit(_closes, index, 0, today)
        lines = {"stock": equity.result(), "industry": sector.result()}
        try:
            prices = benchmark.result()
        except (OSError, ValueError, OverflowError):
            prices = {}

    days = sorted(lines["stock"].keys() & lines["industry"].keys())
    if len(days) < 2:
        raise ValueError("Insufficient shared sessions")
    windows = {key: _window(days, count) for key, count in _MONTHS.items()}
    # An incomplete optional index must not shift the comparison's start or end.
    if all(day in prices for window, _ in windows.values() for day in window):
        lines["benchmark"] = prices
    ranges = {}
    for key, (window, partial) in windows.items():
        points = [dict(date=day.isoformat(), **{
            label: _change(values[day], values[window[0]]) for label, values in lines.items()
        }) for day in window]
        ranges[key] = dict(points=points, partial=partial)
    if not any(r["points"] for r in ranges.values()):
        raise ValueError("No comparable history")
    return dict(ranges=ranges, benchmark=name if "benchmark" in lines else "")
