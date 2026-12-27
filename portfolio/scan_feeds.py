"""Public instrument lists and batched quotes for the local market scanner.

Never use the general symbol_directory route here. It can consult a configured
FtShare account. Only public listings and the requested public codes are used.
"""

from datetime import datetime
from http.client import HTTPException
import math
import re
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import etf
import market as mainland
from tools import cn_quotes, fetch, free_sources


_CLOCKS = {
    "CN": ("%Y%m%d%H%M%S", cn_quotes.ZONE),
    "HK": ("%Y/%m/%d %H:%M:%S", ZoneInfo("Asia/Hong_Kong")),
    "US": ("%Y-%m-%d %H:%M:%S", ZoneInfo("America/New_York")),
}
_EXCHANGES = {"XSHG": "sh", "XSHE": "sz", "HK": "hk", "US": "us"}
_MARKER = {"sh": "1", "sz": "51", "hk": "100", "us": "200"}
_RECORD = re.compile(r'v_([a-zA-Z0-9.-]+)="([^"\r\n]+)";?')
_LIMIT = 512_000


def market_for(symbol):
    """Require an explicit exchange, including for priority stocks and ETFs."""
    if not isinstance(symbol, str) or not symbol.isascii():
        return None
    if cn_quotes.supports_symbol(symbol):
        return "CN"
    return fetch.foreign_market(symbol)


def directory(market):
    """Return a public scan universe. A listing here does not guarantee a quote."""
    if market == "CN":
        day = mainland._calendar(datetime.now(cn_quotes.ZONE).date())[-1]
        stocks = mainland._prices(day, detailed=True)
        items = {symbol: row["name"] for symbol, row in stocks.items()}
        note = f"沪深 A 股（{day}），不含北交所"
        try:
            funds = etf.directory()["items"]
        except etf.FEED_ERRORS:
            note += "，ETF 目录暂不可用"
        else:
            items.update({row["symbol"]: row["name"] for row in funds})
            note += "，含公开目录中的场内 ETF"
        source = "东方财富"
    elif market == "HK":
        rows = fetch._fetch_hk_symbol_directory()
        items = {row["symbol"]: row["name"] for row in rows}
        source, note = "港交所", "股票、交易所买卖产品及房托基金，行情可能延时"
    elif market == "US":
        rows = fetch._fetch_public_us_symbol_directory()
        items = {row["symbol"]: row["name"] for row in rows}
        source, note = "Nasdaq Trader", "美国上市证券，含 ETF 及部分权证，不含场外市场，行情可能延时"
    else:
        raise ValueError("Unsupported market")
    supported = {s: name for s, name in items.items() if market_for(s) == market}
    if not supported:
        raise ValueError("Empty public directory")
    return dict(items=supported, source=source, note=note)


def _read(keys):
    request = Request(free_sources.TENCENT_SOURCE_URL + "/q=" + ",".join(keys),
                      headers={"User-Agent": "SuperKLine/0.9 (public quotes)"})
    try:
        with urlopen(request, timeout=4) as response:
            data = response.read(_LIMIT + 1)
    except (OSError, HTTPException):
        # Don't propagate a provider error containing the list of requested codes.
        raise OSError("Public quote request failed") from None
    if not data or len(data) > _LIMIT:
        raise ValueError("Invalid public quote response")
    return data.decode("gbk", errors="replace")


def _quote(market, symbol, key, fields):
    if len(fields) < 41 or fields[0] != _MARKER[key[:2]] or fields[40].strip():
        # Includes S (suspended) and I/U (not trading).
        return None
    # Match both the response key and the vendor's embedded security ID. The
    # exchange suffix follows the entire US root, including class (e.g. BRK.B).
    root = key[2:]
    if market == "US":
        if fields[2] not in (root + ".OQ", root + ".N", root + ".AM"):
            return None
    elif fields[2] != root:
        return None
    price, previous, volume = (float(fields[i]) for i in (3, 4, 6))
    if not all(math.isfinite(v) and v > 0 for v in (price, previous, volume)):
        return None
    fmt, zone = _CLOCKS[market]
    stamp = datetime.strptime(fields[30], fmt).replace(tzinfo=zone)
    if stamp.strftime(fmt) != fields[30]:
        return None
    return dict(symbol=symbol, name=fields[1].strip()[:128] or symbol, price=price,
                previous=previous, stamp=int(stamp.timestamp()), source="腾讯行情")


def quotes(market, symbols):
    """One bounded request. The scanner checks freshness against its own clock."""
    symbols = list(symbols)
    if market not in _CLOCKS or len(symbols) > 80:
        raise ValueError("Invalid quote batch")
    keys = {}
    for symbol in symbols:
        if market_for(symbol) == market:
            code, exchange = symbol.rsplit(".", 1)
            keys[_EXCHANGES[exchange] + code] = symbol
    if not keys:
        return {}
    text = _read(keys)
    if text.strip() == 'v_pv_none_match="1";':
        return {}
    result, seen = {}, set()
    for line in text.splitlines():
        match = _RECORD.fullmatch(line.strip())
        if not match or match[1] not in keys:
            continue
        key = match[1]
        symbol = keys[key]
        if key in seen:
            result.pop(symbol, None)
            continue
        seen.add(key)
        try:
            row = _quote(market, symbol, key, match[2].split("~"))
        except (ValueError, OverflowError, OSError):
            continue
        if row:
            result[symbol] = row
    if not seen:
        raise ValueError("Unrecognized public quote response")
    return result
