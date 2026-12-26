"""Read-only Futu quotes and venue-specific order books for HK and US stocks/ETFs."""

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from futu_client import FutuError, market_code, request


_MARKETS = {
    "HK": (ZoneInfo("Asia/Hong_Kong"), "香港时间", 3),
    "US": (ZoneInfo("America/New_York"), "美东时间", 2),
}
_DEPTH = 10
_DISPLAY = "%Y-%m-%d %H:%M:%S"


def _currency(code):
    # HKEX Stock Code Allocation Plan: USD ETF/leveraged counters and RMB counters.
    # https://www.hkex.com.hk/-/media/HKEX-Market/Products/Securities/Stock-Code-Allocation-Plan/scap.pdf
    if code.startswith("US."):
        return "USD"
    ticker = code.partition(".")[2]
    if "80000" <= ticker <= "89999":
        return "CNY"
    if "09000" <= ticker <= "09599" or "09700" <= ticker <= "09849" or "41500" <= ticker <= "41599":
        return "USD"
    return "HKD"


def _one(rows, code):
    if not (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            and rows[0].get("code") == code):
        raise ValueError("富途返回的证券代码不匹配")
    return rows[0]


def _number(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("富途报价数值无效")
    return value


def _stamp(ms, now):
    if type(ms) is not int or not 946684800000 <= ms <= (now.timestamp() + 60) * 1000:
        raise ValueError("富途行情时间无效")
    return datetime.fromtimestamp(ms / 1000, now.tzinfo)


def _levels(book, side):
    if book.get(side + "_flag") == 0:
        return []
    levels = book.get(side + "_list", [])
    precision = book.get("order_volume_precision", 0)
    if not isinstance(levels, list) or type(precision) is not int or not 0 <= precision <= 9:
        raise ValueError("无效的盘口格式")
    result = []
    previous_price = None
    direction = 1 if side == "ask" else -1
    for level in levels[:_DEPTH]:
        if not isinstance(level, dict):
            raise ValueError("无效的盘口档位")
        price = _number(level.get("price"))
        size = level.get("volume")
        if not price or type(size) is not int or not 0 <= size <= 2**53 - 1:
            raise ValueError("无效的挂单价格或数量")
        if previous_price is not None and (price - previous_price) * direction <= 0:
            raise ValueError("盘口价格未按档位排列")
        previous_price = price
        # SEHK can include empty price ticks. Keep the provider's level numbers.
        if size == 0:
            result.append(None)
            continue
        # The panel's shared field is named lots. Futu reports shares, not board lots.
        result.append(dict(price=price, lots=size / 10**precision if precision else size))
    return result if any(result) else []


def _depth(code, now):
    books = _one(request("order-book", code, num=_DEPTH), code).get("books", [])
    if not isinstance(books, list):
        raise ValueError("无效的盘口数据")
    # US feeds may include separate NASDAQ and ARCA books. Never sum or splice venues.
    candidates = []
    for book in books:
        if not isinstance(book, dict):
            raise ValueError("无效的盘口数据")
        exchange = book.get("exchange") or ""
        if exchange not in (("SEHK", "") if code.startswith("HK.") else ("US", "NASDAQ", "ARCA", "UTP", "")):
            continue
        bids, asks = _levels(book, "bid"), _levels(book, "ask")
        if not bids and not asks:
            continue
        ms = book.get("exchange_data_time_ms")
        stamp = _stamp(ms, now) if ms else None
        candidates.append((bids, asks, exchange, stamp))
    return max(candidates, key=lambda row: sum(map(bool, row[0] + row[1])), default=([], [], "", None))


def _timing(market, now, stamp, suspended):
    """Local clock windows guide polling only. A holiday or a halt can leave an old quote."""
    if suspended:
        return "停牌", 300
    minute = now.hour * 60 + now.minute
    hk = market == "HK"
    start, end = (540, 970) if hk else (240, 1200)
    if now.weekday() >= 5 or not start <= minute < end:
        resume = now.replace(hour=start // 60, minute=0, second=0, microsecond=0)
        while resume <= now or resume.weekday() >= 5:
            resume += timedelta(days=1)
        return "休市快照", math.ceil(resume.timestamp() - now.timestamp())
    if hk and 720 <= minute < 780:
        resume = now.replace(hour=13, minute=0, second=0, microsecond=0)
        return "午间快照", math.ceil((resume - now).total_seconds())
    if not hk and (minute < 570 or minute >= 960):
        return ("盘前·常规报价" if minute < 570 else "盘后·常规报价"), 15
    if stamp.date() != now.date():
        return "非当日快照", 60
    if (now - stamp).total_seconds() > 30:
        return "上次快照", 10
    return "盘中快照", 5


def fetch_book(symbol, *, quote_only=False):
    code = market_code(symbol)
    market = code.partition(".")[0]
    if market not in _MARKETS:
        raise ValueError("仅支持港美股")
    zone, zone_label, digits = _MARKETS[market]
    quotes = request("quote", code)
    quote = _one(quotes.get("quote_list") if isinstance(quotes, dict) else quotes, code)
    now = datetime.now(zone)
    stamp = _stamp(quote.get("data_time"), now)
    if quote.get("data_date") and quote["data_date"] != stamp.date().isoformat():
        raise ValueError("富途报价日期不匹配")
    name = quote.get("sc_name") or quote.get("name") or code.partition(".")[2]
    if not isinstance(name, str):
        raise ValueError("富途证券名称无效")
    last = _number(quote.get("last_price")) or None
    previous = _number(quote.get("prev_close_price")) or None
    prices = {key: _number(quote.get(key + "_price")) or None for key in ("open", "high", "low")}
    if prices["low"] and prices["high"] and prices["low"] > prices["high"]:
        raise ValueError("富途报价价格区间无效")
    suspended = quote.get("suspension") is True or quote.get("sec_status") == "SUSPENDED"
    status, refresh = _timing(market, now, stamp, suspended)
    notice = ""
    try:
        bids, asks, exchange, book_stamp = ([], [], "", None) if quote_only else _depth(code, now)
    except (OSError, ValueError, OverflowError) as exc:
        bids, asks, exchange, book_stamp = [], [], "", None
        if isinstance(exc, FutuError) and exc.status == 403:
            notice = "当前富途账号无盘口权限，仅显示报价。"
        else:
            notice = "盘口暂不可用，仅显示报价。"
    source = "富途" if exchange in ("", "SEHK", "US") else "富途 " + exchange
    for value in (last, previous, *prices.values(), *(level["price"] for level in bids + asks if level)):
        if value:
            digits = max(digits, len(f"{value:.8f}".rstrip("0").partition(".")[2]))
    return dict(
        symbol=symbol, name=name, source=source, currency=_currency(code), zone_label=zone_label,
        as_of=stamp.strftime(_DISPLAY), book_as_of=book_stamp.strftime(_DISPLAY) if book_stamp else "",
        status=status, refresh_after=refresh, notice=notice, last=last, previous=previous,
        volume=_number(quote.get("volume")), turnover=_number(quote.get("turnover")), **prices,
        bids=bids, asks=asks, digits=digits, unit="股", depth=max(len(bids), len(asks)),
    )
