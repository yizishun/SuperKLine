"""HK and US stock multiples and industry averages, by exchange-local date."""

import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from zoneinfo import ZoneInfo

from futu_client import FutuError, market_code, request


# https://open.futunn.com/api/quote/fundamentals/valuation-detail
_METRICS = {"pe": 1, "pb": 2, "ps": 3}
_FIVE_YEARS = 6


def _multiple(value):
    if value is None:
        return None
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("Invalid valuation multiple")
    # No coverage is reported as zero. Preserve negative values such as loss-making PE.
    return value or None


def _series(code, kind):
    doc = request("valuation", code, valuation_type=kind, interval_type=_FIVE_YEARS)
    if (not isinstance(doc, dict) or doc.get("symbol", code) != code
            or type(doc.get("valuation_type")) is not int or doc["valuation_type"] != kind):
        raise ValueError("Unexpected valuation response")
    items = doc["trend"]["historical_items"]
    if not isinstance(items, list):
        raise ValueError("Missing valuation history")
    zone = ZoneInfo("Asia/Hong_Kong" if code.startswith("HK.") else "America/New_York")
    today = datetime.now(zone).date()
    series = {}
    for item in items:
        # The API already supplies dates in the security's market timezone.
        day = item["time_str"]
        parsed = date.fromisoformat(day)
        if parsed.isoformat() != day or parsed > today or day in series:
            raise ValueError("Invalid valuation date")
        series[day] = _multiple(item.get("value")), _multiple(item.get("plate_value"))
    if not any(value is not None for value, _ in series.values()):
        raise ValueError("No stock valuations")
    plate = doc.get("plate_distribution") or {}
    name = plate.get("plate_sc_name") or plate.get("plate_name")
    return series, name.strip() if isinstance(name, str) else ""


def fetch(symbol):
    """Join independent valuation histories without aligning by position or filling gaps."""
    code = market_code(symbol)
    series, names, errors = {}, set(), {}
    with ThreadPoolExecutor(max_workers=len(_METRICS)) as pool:
        jobs = {key: pool.submit(_series, code, kind) for key, kind in _METRICS.items()}
        for key, job in jobs.items():
            try:
                series[key], name = job.result()
                if name:
                    names.add(name)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError) as exc:
                errors[key] = exc
    if not series:
        for status in (401, 403):
            for error in errors.values():
                if isinstance(error, FutuError) and error.status == status:
                    raise error
        raise ValueError("富途暂无可用估值数据。")

    days = sorted({day for rows in series.values() for day in rows})
    points = []
    for day in days:
        row = {"date": day}
        for key in _METRICS:
            value, plate = series.get(key, {}).get(day, (None, None))
            row[key] = value
            # A single industry label must never describe different comparison groups.
            row["plate" + key.capitalize()] = plate if len(names) <= 1 else None
        points.append(row)
    return dict(source="富途", date=days[-1], points=points, failed=list(errors),
                plateName=next(iter(names)) if len(names) == 1 else "")
