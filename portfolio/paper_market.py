"""Cash-market simulation for Shanghai and Shenzhen. Never sends an order.

Amounts in the matching engine are integer thousandths of a yuan. Book sizes
and orders use shares or ETF units, not the source's 100-unit lots.
"""

from datetime import datetime, timedelta
import math
import re

import research_calendar
import scan_feeds
from tools import cn_quotes


_SYMBOL = re.compile(r"([0-9]{6})(?:\.(SH|SZ|XSHG|XSHE))?")
_VENUES = {"SH": "XSHG", "SZ": "XSHE"}
# Exclude indices, CDRs, LOFs, bond and subscription codes. A code range
# identifies an instrument class, not evidence that a listing currently trades.
_SH_STOCK = ("600", "601", "603", "605", "688")
_SZ_STOCK = ("000", "001", "002", "003", "300", "301", "302")
_SH_ETF = (
    "510",
    "511",
    "512",
    "513",
    "515",
    "516",
    "517",
    "518",
    "520",
    "526",
    "530",
    "551",
    "560",
    "561",
    "562",
    "563",
    "565",
    "566",
    "567",
    "581",
    "587",
    "588",
    "589",
)
_SZ_ETF = ("158", "159")
_INVALID = "请填写沪深 A 股或场内 ETF 代码，如 600000、000001.SZ 或 510300.XSHG。"
_BAD_BOOK = "五档盘口暂不可用，请稍后重试。"


def normalize(value):
    match = _SYMBOL.fullmatch(value.strip().upper()) if isinstance(value, str) and value.isascii() else None
    if not match:
        raise ValueError(_INVALID)
    code, suffix = match.groups()
    if code.startswith(_SH_STOCK + _SH_ETF):
        venue = "XSHG"
    elif code != "000000" and code.startswith(_SZ_STOCK + _SZ_ETF):
        venue = "XSHE"
    else:
        raise ValueError(_INVALID)
    if suffix and _VENUES.get(suffix, suffix) != venue:
        raise ValueError("证券代码与交易所不符，请检查市场后缀。")
    return f"{code}.{venue}"


def instrument(symbol):
    code = normalize(symbol)
    fund = code.startswith(_SH_ETF + _SZ_ETF)
    star = code.startswith("688")
    return dict(
        kind="etf" if fund else "stock",
        digits=3 if fund else 2,
        minimum=200 if star else 100,
        step=1 if star else 100,
    )


def _price_ok(price, digits):
    return type(price) is int and 0 < price <= 1_000_000_000 and (digits == 3 or price % 10 == 0)


def validate(symbol, side, price, qty, *, sellable=None):
    """Check one limit order. sellable is settled, unfrozen inventory only."""
    code = normalize(symbol)
    spec = instrument(code)
    if side not in ("buy", "sell"):
        raise ValueError("请选择买入或卖出。")
    if not _price_ok(price, spec["digits"]):
        tick = "0.001" if spec["digits"] == 3 else "0.01"
        raise ValueError(f"请输入有效的正数限价，最小变动单位为 {tick} 元。")
    maximum = 100_000 if code.startswith("688") else 300_000 if code.startswith("30") else 1_000_000
    unit = "份" if spec["kind"] == "etf" else "股"
    if type(qty) is not int or not 0 < qty <= maximum:
        raise ValueError(f"数量应为正整数，单笔最多 {maximum:,} {unit}。")
    if side == "sell" and sellable is not None:
        if type(sellable) is not int or sellable < qty:
            raise ValueError("可卖数量不足，请检查未交收数量及已冻结的卖单。")
        # STAR: an entire sub-200 residual. Other listings: the whole
        # odd-lot remainder may be sold alone or with complete lots.
        if qty == sellable or (spec["step"] == 100 and (sellable - qty) % 100 == 0):
            return
    if qty < spec["minimum"] or qty % spec["step"]:
        rule = "科创板单笔至少 200 股，之后可逐股增加" if spec["step"] == 1 else f"数量须为 100 {unit}的整数倍"
        raise ValueError(rule + ("，不足起点的余量需一次卖完。" if side == "sell" else "。"))


def _local(ts):
    if type(ts) is int and 0 < ts < 10**11:
        return datetime.fromtimestamp(ts, cn_quotes.ZONE)
    raise ValueError("无效的交易时间。")


def day(ts):
    """Shanghai calendar date, including weekends and holidays."""
    return _local(ts).date().isoformat()


def previous_trading_day(day):
    """Return the previous Shanghai session, skipping weekends and exchange holidays."""
    for offset in range(1, 32):
        candidate = day - timedelta(days=offset)
        if research_calendar.window("CN", candidate, "post", "15:00")[1]:
            return candidate.isoformat()
    return None


def session(ts):
    """Today's continuous auctions or the next open date for a queued order."""
    now = _local(ts)
    midnight = now.replace(hour=0, minute=0, second=0)
    for offset in range(32):
        candidate = midnight + timedelta(days=offset)
        if candidate.year not in research_calendar._CLOSED["CN"]:
            break
        _, _, closed = research_calendar.window("CN", candidate.date(), "pre", "09:00")
        close = candidate.replace(hour=14, minute=57)
        if closed or now >= close:
            continue
        opening = candidate.replace(hour=9, minute=30)
        live = opening <= now < candidate.replace(hour=11, minute=30) or candidate.replace(hour=13) <= now < close
        return dict(
            day=candidate.date().isoformat(),
            opens=int(opening.timestamp()),
            closes=int(close.timestamp()),
            live=live,
        )
    raise ValueError("请更新交易日历后再提交模拟委托。")


def _milli(raw, digits):
    # Avoid rounding off-tick snapshots into executable prices.
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3}0*)?", raw):
        raise ValueError(_BAD_BOOK)
    yuan, _, fraction = raw.partition(".")
    price = int(yuan) * 1000 + int((fraction + "000")[:3])
    if price and not _price_ok(price, digits):
        raise ValueError(_BAD_BOOK)
    return price


def fetch(symbol):
    """Get only the public Tencent tick stream. Keep the raw halt flag and clock."""
    symbol = normalize(symbol)
    ticker = ("sh" if symbol.endswith(".XSHG") else "sz") + symbol[:6]
    try:
        record = scan_feeds._RECORD.fullmatch(scan_feeds._read([ticker]).strip())
        if not record or record[1] != ticker:
            raise ValueError()
        fields = record[2].split("~")
        if len(fields) < 41 or fields[0] != scan_feeds._MARKER[ticker[:2]]:
            raise ValueError()
        book = cn_quotes._book_fields(symbol, ticker, fields, datetime.now(cn_quotes.ZONE))
        digits = book["digits"]

        def levels(side, start):
            return [
                dict(price=_milli(fields[start + 2 * i], digits), qty=row["lots"] * 100)
                for i, row in enumerate(book[side])
                if row
            ]

        stamp = datetime.strptime(book["as_of"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=cn_quotes.ZONE)
        volume = float(fields[6] or "0")
        result = dict(
            symbol=symbol,
            name=book["name"].strip()[:80] or symbol,
            last=_milli(fields[3] or "0", digits),
            stamp=int(stamp.timestamp()),
            bids=levels("bids", 9),
            asks=levels("asks", 19),
            halted=bool(fields[40].strip()) or not math.isfinite(volume) or volume <= 0,
        )
        # Optional Tencent upper/lower prices. Never infer a uniform percentage
        # from a stock code, or apply a previous session's band to a queued order.
        if len(fields) > 48 and fields[47] and fields[48]:
            high, low = (_milli(raw, digits) for raw in fields[47:49])
            if 0 < low < high and low <= result["last"] <= high:
                result["band"] = low, high
        return result
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError):
        raise ValueError(_BAD_BOOK) from None


def fetch_morning_close(symbol):
    """Read an unadjusted, complete morning from the public 1D chart feed."""
    try:
        data = cn_quotes.fetch(
            symbol, interval="minute", interval_value=1, session_count=1,
            limit=240, adjust="none", mode="auto",
        )
        # cn_quotes checks venue, continuity and OHLCV. Do not use a partial
        # morning, a different period or a chart already containing afternoon bars.
        if not (
            data and data["ok"] is True and data["symbol"] == symbol
            and data["interval"] == "minute" and data["interval_value"] == 1
            and data["adjust"] == "none" and data["timestamp_convention"] == "bar_close"
            and len(data["rows"]) == 120
        ):
            return None
        bar = data["rows"][-1]
        price = _milli(str(bar["close"]), instrument(symbol)["digits"])
        return dict(symbol=symbol, stamp=bar["time"], price=price)
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError):
        return None


def _depth(levels, direction, digits):
    if not isinstance(levels, list) or len(levels) > 5:
        return False
    previous = None
    for row in levels:
        price, qty = row["price"], row["qty"]
        if (
            not _price_ok(price, digits)
            or type(qty) is not int
            or qty <= 0
            or (previous is not None and (price - previous) * direction <= 0)
        ):
            return False
        previous = price
    return True


def valid(book, ts):
    """A reference snapshot need not be executable. Require live, uncrossed depth."""
    try:
        stamp, symbol = book["stamp"], book["symbol"]
        if (
            book["halted"] is not False
            or normalize(symbol) != symbol
            or type(stamp) is not int
            or type(ts) is not int
            or not 0 <= ts - stamp <= 15
            or not session(ts)["live"]
            or not session(stamp)["live"]
        ):
            return False
        digits = instrument(symbol)["digits"]
        bids, asks = book["bids"], book["asks"]
        return (
            _price_ok(book["last"], digits)
            and bool(bids or asks)
            and _depth(bids, -1, digits)
            and _depth(asks, 1, digits)
            and all(in_band(book, r["price"]) for r in bids + asks)
            and (not bids or not asks or bids[0]["price"] < asks[0]["price"])
        )
    except (ValueError, KeyError, TypeError, IndexError):
        return False


def in_band(book, price):
    band = book.get("band")
    return not band or band[0] <= price <= band[1]


def take(levels, side, limit, qty):
    """Consume an already validated opposite side in price order. No synthetic fills."""
    if side not in ("buy", "sell") or not _price_ok(limit, 3) or type(qty) is not int or qty <= 0:
        raise ValueError("请检查模拟委托的方向、限价和数量。")
    fills = []
    for level in levels:
        price = level["price"]
        if (side == "buy" and price > limit) or (side == "sell" and price < limit):
            break
        matched = min(qty, level["qty"])
        if matched > 0:
            level["qty"] -= matched
            fills.append((price, matched))
            qty -= matched
        if not qty:
            break
    return fills
