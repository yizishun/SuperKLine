"""Exchange-local HK/US candles for the portfolio's Futu quote connection."""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from futu_client import FutuError, market_code, request

_PERIODS = {"day": 2, "week": 3, "month": 4, "quarter": 11, "year": 5}
_MINUTES = {1: 1, 3: 10, 5: 6, 10: 26, 15: 7, 30: 8, 60: 9, 120: 14, 180: 29, 240: 15}
_ZONES = {"HK": ZoneInfo("Asia/Hong_Kong"), "US": ZoneInfo("America/New_York")}
_PAGE = 370


def _scale(data):
    digits = int(data.get("volume_precision", 0))
    if not 0 <= digits <= 12:
        raise ValueError("Invalid volume precision")
    return 10 ** digits


def _kline(code, kind, count, adjust):
    """Use one price basis for the whole window, including dividends when adjusted."""
    if count <= _PAGE:
        # cur-kline's 1/2 exclude dividends, unlike history-kline's 1/2.
        mode = {"none": 0, "forward": 3, "backward": 4}[adjust]
        data = request("kline", code, ktype=kind, num=count, autype=mode)
        scale = _scale(data)
        rows = data.get("kline_list", [])
        if len(rows) > count or any(row["code"] != code for row in rows):
            raise ValueError("Unexpected current candles")
        return [(row, row, scale) for row in rows]

    mode = {"none": 0, "forward": 1, "backward": 2}[adjust]
    rows = []
    # REST needs an upper bound on the first page. For minute bars a date
    # means 00:00 (exclusive), but for daily and higher it is inclusive.
    end = datetime.now(_ZONES[code[:2]]).date()
    if kind in _MINUTES.values():
        end += timedelta(days=1)
    cursor = {"end": end.isoformat()}
    # Count-based pages move backwards. Use the opaque server cursor so that a
    # weekend, half day, or DST change at a page boundary loses no bars.
    for _ in range(math.ceil(4000 / _PAGE)):
        size = min(_PAGE, count - len(rows))
        page = request("history-kline", code, ktype=kind, num=size, autype=mode, **cursor)
        data = page.get("data", {})
        chunk = data.get("kline_list", [])
        if len(chunk) > size or any(row.get("code", code) != code for row in chunk):
            raise ValueError("Unexpected historical candles")
        scale = _scale(data)
        rows[:0] = [(row, row, scale) for row in chunk]
        if len(rows) >= count or not page.get("pagination", {}).get("has_more"):
            break
        stamp = int(data["next_time"])
        if not chunk or stamp <= 0 or stamp >= cursor.get("next_time", math.inf):
            raise ValueError("Invalid historical cursor")
        cursor = {"next_time": stamp}
    return rows


def _intraday(code):
    """NORMAL sections cover a complete 390-minute US day without history quota."""
    try:
        data = request("rt-data", code)
    except FutuError as error:
        if error.status == 404:  # No session on a non-trading day.
            return []
        raise
    scale = _scale(data)
    rows = []
    for section in data.get("section_list", []):
        if section["code"] != code:
            raise ValueError("Wrong security")
        if section.get("trade_section", "DEFAULT") not in {
            "DEFAULT", "REGULAR", "US_REGULAR", "AUCTION", "MORNING", "AFTERNOON",
        }:
            continue
        for point in section.get("point_list", []):
            # The service can send timestamp-only slots before a trade.
            if point.get("cur_price") is not None:
                rows.append((point, section, scale))
    return rows


def _normalize(bars, zone, step):
    days = {}
    previous = 0
    hk = zone.key == "Asia/Hong_Kong"
    for bar, _, scale in bars:
        if step:
            ms = bar.get("time_key") or bar["time"]
            if type(ms) is not int or ms < 10**11 or ms % 60_000:
                raise ValueError("Invalid minute timestamp")
            stamp = ms // 1000
            local = datetime.fromtimestamp(stamp, zone)
            if "date" in bar and str(bar["date"]) != local.strftime("%Y%m%d"):
                raise ValueError("Unexpected trading day")
            minute = local.hour * 60 + local.minute
            if not 570 <= minute <= 960 or (hk and 720 < minute < 780):
                raise ValueError("Outside regular hours")
        else:
            # Both endpoints use date for the local calendar day. Use the same
            # stable chart anchor as the Tencent daily provider across DST.
            local = datetime.strptime(str(bar["date"]), "%Y%m%d").replace(hour=16, tzinfo=zone)
            stamp = int(local.timestamp())
        if stamp <= previous:
            raise ValueError("Non-increasing bar timestamps")
        suffix = "_price" if "open_price" in bar else ""
        o, h, low = (float(bar[key + suffix]) for key in ("open", "high", "low"))
        close = float(bar["cur_price"] if "cur_price" in bar else bar["close" + suffix])
        volume = float(bar.get("volume", 0)) / scale
        if (not all(map(math.isfinite, (o, h, low, close, volume))) or volume < 0
                or not 0 < low <= min(o, close) <= max(o, close) <= h):
            raise ValueError("Invalid prices or volume")
        row = dict(time=stamp, open=o, high=h, low=low, close=close, volume=volume)
        if step:
            session = ("morning" if minute <= 720 else "afternoon") if hk else "regular"
            start = 780 if session == "afternoon" else 570
            # HK may include a separate 09:30 auction point. No previous
            # minute is implied, nor should any afternoon bar span lunch.
            row.update(session=session, open_time=max(previous, stamp - 60 * min(step, minute - start)))
        previous = stamp
        days.setdefault(local.date(), []).append(row)
    return days


def fetch(symbol, *, interval, interval_value, session_count=None, limit, adjust):
    """Return a canonical chart result. The caller handles connection/auth errors."""
    market = symbol.rsplit(".", 1)[-1]
    if market not in _ZONES:
        return None
    zone = _ZONES[market]
    step = interval_value if interval == "minute" else 0
    kind = _MINUTES.get(step) if step else _PERIODS.get(interval)
    if not kind or (not step and interval_value != 1) or adjust not in {"none", "forward", "backward"}:
        return dict(ok=False, error="unsupported_source_request", message="富途不支持此周期或复权方式。")
    sessions = max(1, min(int(session_count or 1), 10)) if step else None
    limit = max(2, min(int(limit), 4000))
    try:
        code = market_code(symbol)
        bars = _intraday(code) if step == sessions == 1 and adjust == "none" else []
        if not bars:
            count = limit
            if step:
                segments = (150, 180) if market == "HK" else (390,)
                per_day = sum(math.ceil(length / step) for length in segments)
                if step == 1 and market == "HK":
                    per_day += 1
                count = min(limit, per_day * sessions)
            bars = _kline(code, kind, count, adjust)
        days = _normalize(bars, zone, step)
        selected = list(days.values())[-sessions:] if step else list(days.values())
        rows = [row for day in selected for row in day][-limit:]
        if step == sessions == 1 and len(rows) == 1:
            return dict(ok=False, error="insufficient_data",
                        message="当前只有 1 根分钟线，至少需要 2 根才能绘图，请稍后重试。")
        if len(rows) < 2:
            raise ValueError("Too few candles")
        meta = bars[-1][1]
    except FutuError:
        raise
    except (KeyError, ValueError, TypeError, OverflowError, OSError, AttributeError):
        return dict(ok=False, error="public_source_unavailable", message="富途未返回有效的 K 线，请稍后重试。")
    result = dict(
        ok=True, symbol=symbol, name=meta.get("sc_name") or meta.get("name") or symbol,
        source="futu", source_symbol=code, source_url="https://open.futunn.com/zh-cn/",
        interval=interval, interval_value=interval_value, adjust=adjust, session_count=sessions,
        requested_count=limit, rows=rows, count=len(rows), volume_unit="shares",
        exchange_timezone=zone.key, updated_at=int(time.time()), as_of=rows[-1]["time"],
        history_complete=len(rows) >= limit, transport="https",
        timestamp_convention="bar_close" if step else "session_date_at_16_local",
    )
    if step:
        # A page can include five dates while cutting off the first morning.
        first = datetime.fromtimestamp(rows[0]["open_time"], zone)
        result.update(requested_sessions=sessions, available_sessions=len(selected),
                      history_complete=len(selected) == sessions and (first.hour, first.minute) == (9, 30),
                      sessions=sorted({row["session"] for row in rows}))
    return result
