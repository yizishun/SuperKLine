"""Offline regular sessions used only by the three proactive research windows.

The exchange notices are linked in the portfolio README. Missing years fail
closed so a stale calendar cannot silently spend the user's model budget.
"""
from datetime import datetime, timedelta

from scan_store import ZONES

# Month/day pairs in the exchange's time zone. Weekends are excluded separately.
_CLOSED = {
    "CN": {
        2026: "0101 0102 0216 0217 0218 0219 0220 0223 0406 0501 0504 0505 0619 0925 1001 1002 1005 1006 1007",
        2027: "0101 0205 0208 0209 0210 0211 0212 0405 0503 0504 0505 0609 0915 1001 1004 1005 1006 1007",
    },
    "HK": {
        2026: "0101 0217 0218 0219 0403 0406 0407 0501 0525 0619 0701 1001 1019 1225",
        2027: "0101 0208 0209 0326 0329 0405 0513 0609 0701 0916 1001 1008 1227",
    },
    "US": {
        2026: "0101 0119 0216 0403 0525 0619 0703 0907 1126 1225",
        2027: "0101 0118 0215 0326 0531 0618 0705 0906 1125 1224",
        2028: "0117 0221 0414 0529 0619 0704 0904 1123 1225",
    },
}
_EARLY = {
    "HK": {"2026-02-16", "2026-12-24", "2026-12-31", "2027-02-05", "2027-12-24", "2027-12-31"},
    "US": {"2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"},
}

RANGES = {
    "CN": dict(pre=("07:00","09:29"), noon=("11:30","12:59"), post=("15:00","20:00")),
    "HK": dict(pre=("07:00","09:29"), noon=("12:00","12:59"), post=("16:00","20:00")),
    "US": dict(pre=("07:00","09:29"), noon=("11:30","13:30"), post=("16:00","20:00")),
}


def window(market, day, phase, wall):
    """Return (planned time, exclusive start deadline, closure explanation)."""
    hour, minute = map(int, wall.split(":"))
    midnight = datetime(day.year, day.month, day.day, tzinfo=ZONES[market])
    at = int((midnight + timedelta(hours=hour, minutes=minute)).timestamp())
    if day.year not in _CLOSED[market]:
        return at, 0, "请更新交易日历"
    if day.weekday() >= 5 or day.strftime("%m%d") in _CLOSED[market][day.year].split():
        return at, 0, "交易所休市"
    if day.isoformat() in _EARLY.get(market, ()):
        if phase == "noon":
            return at, 0, "半日市，跳过午间"
        if phase == "post":
            at -= (4 if market == "HK" else 3) * 3600
    end = at + 1800
    if phase == "pre":
        end = min(end, int(midnight.timestamp()) + 570*60)
    elif phase == "noon" and market != "US":
        end = min(end, int(midnight.timestamp()) + 780*60)
    return at, end, ""


def following(market, day, phase, wall):
    for offset in range(1, 32):
        at, end, _ = window(market, day + timedelta(days=offset), phase, wall)
        if end:
            return at
    return 0
