"""Attribute position values locally to disclosed mainland equities, leaving gaps explicit."""

import asyncio
import math
import zlib
from datetime import datetime, timedelta

import company
import etf
from tools import cn_quotes

_ERRORS = etf.FEED_ERRORS + (EOFError, zlib.error)
# Only public baskets and the market-wide industry directory are cached.
_cache = {}
_TIMEOUT = 16


def _industries(now):
    # One market-wide snapshot avoids sending a list of the account's positions.
    report = "RPT_VALUEANALYSIS_DET"
    start = (now.date() - timedelta(days=20)).isoformat()
    latest = company._query(report, f"(TRADE_DATE>='{start}')", "TRADE_DATE", 1, columns="TRADE_DATE")
    day = company._date(latest["result"]["data"][0]["TRADE_DATE"])
    if not day:
        raise ValueError("Missing industry date")
    snapshot = company._query(report, f"(TRADE_DATE='{day}')", "SECUCODE", 8500,
                              columns="SECUCODE,BOARD_NAME,TRADE_DATE")["result"]
    if not snapshot["data"] or len(snapshot["data"]) != snapshot["count"]:
        raise ValueError("Incomplete industry directory")
    mapping = {}
    for row in snapshot["data"]:
        if row["TRADE_DATE"][:10] != day:
            raise ValueError("Mixed industry dates")
        code, exchange = company._text(row["SECUCODE"]).split(".")
        symbol = etf._stock(code, {"SH": "1", "SZ": "0"}.get(exchange))
        name = company._text(row.get("BOARD_NAME"))
        if symbol and name:
            if symbol in mapping:
                raise ValueError("Duplicate industry mapping")
            mapping[symbol] = name
    return day, mapping


def _weights(symbol, now):
    code = symbol[:6]
    name = etf._profile(code, now.date())
    if not name:
        return None
    basket = etf.basket(code, name, now.date())
    if "nav" in basket:
        # Use the same prior-close/session checks as the ETF details page.
        snapshot = etf._snapshot(basket, now)
        total = math.fsum(row["weight"] or 0 for row in snapshot["rows"])
        if 0 < total <= 101:
            return snapshot
        # Never blend two different portfolios or disclosure periods.
        return etf._report(code, now.date())
    return basket


async def _public_data(symbols, refresh):
    now = datetime.now(cn_quotes.ZONE)
    result = {}
    pending = iter(symbols)

    async def load(key):
        saved = _cache.get(key)
        if not refresh and saved and now.date() == saved[0].date() and now - saved[0] < timedelta(minutes=15):
            result[key] = saved[1]
            return
        try:
            if key is None:
                value = await asyncio.to_thread(_industries, now)
            else:
                value = await asyncio.to_thread(_weights, key, now)
        except _ERRORS:
            return
        if len(_cache) >= 128 and key not in _cache:
            _cache.pop(next(iter(_cache)))
        _cache[key] = now, value
        result[key] = value

    async def worker():
        for symbol in pending:
            await load(symbol)

    try:
        await asyncio.wait_for(asyncio.gather(load(None), *(worker() for _ in range(min(4, len(symbols))))),
                               timeout=_TIMEOUT)
    except asyncio.TimeoutError:
        pass  # Retain completed lookups. Unresolved funds remain fully uncovered.
    return result


def _parts(basket):
    weights = {}
    for row in basket["rows"]:
        code = row["symbol"]
        if not company._STOCK.fullmatch(code) or code in weights:
            raise ValueError("Invalid equity in basket")
        weights[code] = (row["name"], etf._number(row["weight"] or 0))
    total = math.fsum(weight for _, weight in weights.values())
    if total > 101:
        raise ValueError("Unreliable aggregate weight")
    # Slight overages from rounding or cash substitution must not create capital.
    # Partial reports are never scaled up.
    factor = 100 / max(100, total)
    return total, [(symbol, name, weight * factor) for symbol, (name, weight) in weights.items() if weight]


def _aggregate(items, public):
    day, sectors = public.get(None, ("", {}))
    funds, stocks, industries = [], {}, {}
    total = math.fsum(item["value"] for item in items)

    def pct(amount):
        return min(100, 100 * amount / total) if total else 0

    def stock(symbol, name):
        if symbol not in stocks:
            stocks[symbol] = dict(symbol=symbol, name=name, industry=sectors.get(symbol, ""),
                                  direct=0, sources=[])
        return stocks[symbol]

    for item in items:
        symbol, name, value = item["symbol"], item["name"], item["value"]
        if company._STOCK.fullmatch(symbol):
            stock(symbol, name).update(direct=value, name=name)
            continue
        fund = dict(symbol=symbol, name=name, value=value, source="", date="", daily=False,
                    rawCoverage=0, coverage=0, uncovered=value, count=0, status="unavailable")
        funds.append(fund)
        if not etf.listed_code(symbol[:6]) or (symbol in public and public[symbol] is None):
            fund["status"] = "unsupported"
            continue
        if symbol not in public:
            continue
        basket = public[symbol]
        try:
            raw, parts = _parts(basket)
        except (TypeError, KeyError, ValueError, OverflowError):
            continue
        coverage = min(raw, 100)
        fund.update(source=basket["source"], date=basket["date"], daily=basket.get("daily", False),
                    rawCoverage=raw, coverage=coverage, uncovered=value * (100 - coverage) / 100,
                    count=len(parts), status="empty" if not parts else "partial" if coverage < 100 else "ok")
        for code, label, weight in parts:
            stock(code, label)["sources"].append(dict(symbol=symbol, name=name, weight=weight,
                                                       value=value * weight / 100))

    def order(row):
        return -row["value"], row["symbol"]

    for row in stocks.values():
        row["sources"].sort(key=order)
        indirect = math.fsum(src["value"] for src in row["sources"])
        value = row["direct"] + indirect
        row.update(indirect=indirect, value=value, weight=pct(value))
        if row["industry"]:
            sector = row["industry"]
            industries[sector] = industries.get(sector, 0) + value

    direct = math.fsum(row["direct"] for row in stocks.values())
    indirect = math.fsum(row["indirect"] for row in stocks.values())
    return dict(total=total, direct=direct, indirect=indirect, coverage=pct(direct + indirect),
                uncovered=math.fsum(f["uncovered"] for f in funds),
                stocks=sorted(stocks.values(), key=order), funds=sorted(funds, key=order),
                industryDate=day, industryCoverage=pct(math.fsum(industries.values())),
                industries=[dict(name=name, value=value, weight=pct(value))
                            for name, value in sorted(industries.items(), key=lambda pair: -pair[1])])


async def analyze(items, refresh=False):
    symbols = {item["symbol"] for item in items}
    if len(symbols) != len(items) or any(
        not cn_quotes.supports_symbol(item["symbol"]) or not math.isfinite(item["value"]) or item["value"] < 0
        for item in items
    ):
        raise ValueError("Invalid position snapshot")
    funds = sorted(symbol for symbol in symbols if etf.listed_code(symbol[:6]))
    public = await _public_data(funds, refresh) if items else {}
    return _aggregate(items, public)
