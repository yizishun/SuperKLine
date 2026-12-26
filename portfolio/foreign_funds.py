"""Dated Futu ETF top holdings and separate portfolio allocations for HK and US."""

import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from futu_client import FutuError, market_code, request

_DIMENSIONS = {"ASSETS_BREAKDOWN": "assets", "SECTORS": "sectors", "REGIONS": "regions"}
_LABELS = {
    "Stock": "股票", "Equity": "股票", "Cash": "现金", "Bond": "债券", "Fixed Income": "固定收益",
    "Convertible": "可转债", "Preferred": "优先股", "Other": "其他", "Others": "其他",
    "Basic Materials": "基础材料", "Communications": "通信服务", "Communication Services": "通信服务",
    "Consumer Cyclical": "可选消费", "Consumer Defensive": "必需消费", "Energy": "能源",
    "Financial Services": "金融服务", "Healthcare": "医疗保健", "Industrials": "工业",
    "Real Estate": "房地产", "Technology": "科技", "Utilities": "公用事业",
    "Brazil": "巴西", "Canada": "加拿大", "China": "中国", "Hong Kong SAR": "中国香港",
    "Ireland": "爱尔兰", "Macao SAR": "中国澳门", "Mexico": "墨西哥", "Netherlands": "荷兰",
    "Singapore": "新加坡", "Switzerland": "瑞士", "United Kingdom": "英国", "United States": "美国",
    "Australia": "澳大利亚", "France": "法国", "Germany": "德国", "India": "印度",
    "Italy": "意大利", "Japan": "日本", "South Korea": "韩国", "Spain": "西班牙",
    "Sweden": "瑞典", "Taiwan": "中国台湾", "Taiwan, China": "中国台湾",
}
_ZONE = ZoneInfo("Asia/Hong_Kong")


def _date(ms):
    # The ETF feeds stamp both US and HK disclosure dates at Hong Kong midnight.
    if type(ms) is not int or ms < 631152000000:
        raise ValueError("Invalid ETF update timestamp")
    day = datetime.fromtimestamp(ms / 1000, _ZONE).date()
    if day > datetime.now(_ZONE).date():
        raise ValueError("Future ETF update")
    return day.isoformat()


def _weight(value):
    # Both APIs quote percentage points. Preserve rounding and signed exposures.
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Invalid ETF weight")
    return value


def _name(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Invalid ETF label")
    return value.strip()


def _listing(code):
    # An ETF can own foreign listings. Never infer one from its name, the ETF's
    # market or a corresponding ADR. Keep bonds and unmapped codes non-clickable.
    market, _, ticker = code.partition(".")
    if market not in ("HK", "US") or re.fullmatch(r"LIST[0-9]+", ticker):
        return ""
    symbol = ticker + "." + market
    try:
        return symbol if market_code(symbol) == code else ""
    except FutuError:
        return ""


def search(query):
    """Look up listed ETFs only after a search is submitted in the comparison panel."""
    if not isinstance(query, str) or not query.strip():
        return []
    query = query.strip()
    market = ""
    match = re.fullmatch(r"(?:(HK|US)\.(.+)|(.+)\.(HK|US))", query, re.I)
    if match:
        market = (match[1] or match[4]).upper()
        query = match[2] or match[3]
    if query.isascii() and query.isdigit() and len(query) <= 5:
        query = query.zfill(5)
    data = request("etf-search", query)
    results = {}
    for item in data["items"]:
        code = item.get("code")
        if item.get("sec_type") != "ETF" or not isinstance(code, str):
            continue
        if market and not code.startswith(market + "."):
            continue
        symbol = _listing(code)
        if symbol and item.get("market") == code[:2]:
            results[symbol] = dict(symbol=symbol, name=_name(item.get("sc_name")) or _name(item.get("name")) or symbol)
    return list(results.values())[:12]


def _holdings(data):
    # https://open.futunn.com/api/quote/etf/quote-etf-top-holdings
    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 10:
        raise ValueError("No top holdings")
    rows, seen = [], set()
    for item in items:
        code = _name(item.get("code"))
        symbol = _listing(code)
        name = _name(item.get("holding_name")) or code
        if not name or (symbol and symbol in seen):
            raise ValueError("Ambiguous ETF holding")
        seen.add(symbol)
        rows.append(dict(code=code, symbol=symbol, name=name, weight=_weight(item.get("holding_rate"))))
    return dict(date=_date(data.get("update_time")), rows=rows)


def _allocations(data):
    # https://open.futunn.com/api/quote/etf/quote-etf-investment-distribution
    groups = data.get("distributions")
    if not isinstance(groups, list):
        raise ValueError("Missing ETF distributions")
    result = {}
    for group in groups:
        key = _DIMENSIONS.get(group.get("distribution_type"))
        if not key or not group.get("items"):
            continue
        if key in result or not isinstance(group["items"], list):
            raise ValueError("Invalid ETF dimension")
        rows = []
        for item in group["items"]:
            name = _name(item.get("name"))
            rows.append(dict(name=name, nameZh=_LABELS.get(name, ""), weight=_weight(item.get("weight_pct"))))
        result[key] = dict(date=_date(group.get("update_time")), rows=rows)
    if not result:
        raise ValueError("No ETF allocation data")
    return result


def _read(code, endpoint, parse):
    data = request(endpoint, code)
    if not isinstance(data, dict) or data.get("symbol", code) != code or data.get("code", code) != code:
        raise ValueError("Unexpected ETF identity")
    return parse(data)


def fetch(symbol):
    """Keep both independent disclosures even if one source is unavailable."""
    if not isinstance(symbol, str):
        raise ValueError("Expected ETF symbol")
    code = market_code(symbol)
    if _listing(code) != symbol:
        raise ValueError("Expected a listed HK/US fund")
    result = dict(symbol=symbol, source="富途", partial=True, date="", rows=[], distributions={})
    errors = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {
            "holdings": pool.submit(_read, code, "etf-top", _holdings),
            "distributions": pool.submit(_read, code, "etf-distribution", _allocations),
        }
        for key, job in jobs.items():
            try:
                if key == "holdings":
                    result.update(job.result())
                else:
                    result[key] = job.result()
            except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError) as exc:
                errors[key] = exc
    if len(errors) == len(jobs):
        for status in (401, 403):
            for error in errors.values():
                if isinstance(error, FutuError) and error.status == status:
                    raise error
        raise ValueError("富途暂无可用的 ETF 披露。")
    result["failed"] = list(errors)
    return result
