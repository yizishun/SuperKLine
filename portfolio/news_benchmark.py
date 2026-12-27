"""Time-aligned, completed index closes for the news reader. No portfolio data."""

import threading
import time
from datetime import datetime, time as clock

import foreign_bars
import foreign_trend
import market_indices as indices
import news_feed
from tools import cn_quotes

_INDEX = {"CN": ("沪深300", "sh000300"), "HK": ("恒生指数", "hkHSI"), "US": ("标普500", "usINX")}
_LOCKS = {(market, step): threading.Lock() for market in _INDEX for step in (0, 1, 5)}
_cache = {}


def _daily(market, now):
    # Match the session-date anchors used by cn_quotes and foreign_bars. Do
    # not promote the intraday last price to a completed close.
    values, _ = indices._history(_INDEX[market][1], now)
    anchor = clock(15 if market == "CN" else 16)
    return [(datetime.combine(day, anchor, now.tzinfo), close) for day, close in values[-300:]]


def _china(step, now):
    limit = 250 if step == 1 else 260
    _, bars = cn_quotes._tencent("000300", "XSHG", step, limit)
    rows = cn_quotes._rows(bars, step, step, limit, now=now)
    return [(datetime.fromtimestamp(r["time"], now.tzinfo), r["close"]) for r in rows]


def _spx(step, now):
    # A full US session has 390 one-minute bars, and five full sessions
    # have 390 five-minute bars. Futu's current-candle page stops at 370.
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?interval={step}m&range=5d"
    doc = cn_quotes._get(url)["chart"]["result"][0]
    meta = doc["meta"]
    if (meta["symbol"] != "^GSPC" or meta["exchangeTimezoneName"] != now.tzinfo.key
            or meta["dataGranularity"] != f"{step}m"):
        raise ValueError("Wrong index or frequency")
    times, closes = doc["timestamp"], doc["indicators"]["quote"][0]["close"]
    periods = meta["tradingPeriods"]
    if not 1 <= len(periods) <= 5 or not len(times) == len(closes) <= 2000:
        raise ValueError("Invalid intraday series")
    result = []
    for group in periods[-step:]:
        session, = group
        start, end = session["start"], session["end"]
        # Yahoo timestamps are bar opens. Respect half days, omit trailing
        # snapshots, untraded slots and the unfinished last interval.
        for stamp, close in zip(times, closes):
            finish = stamp + step * 60
            if (close is not None and start <= stamp < finish <= end
                    and finish <= meta["regularMarketTime"]):
                result.append((datetime.fromtimestamp(finish, now.tzinfo), close))
    if len(result) < 2:
        raise ValueError("Missing US index history")
    return result


def _foreign(market, step, now):
    prices = []
    try:
        code = foreign_trend._MARKETS[market][0]
        bars = foreign_bars._kline(code, foreign_bars._MINUTES[step], foreign_bars._PAGE, "none")
        days = foreign_bars._normalize(bars, now.tzinfo, step)
        rows = [r for session in list(days.values())[-step:] for r in session]
        prices = [(datetime.fromtimestamp(r["time"], now.tzinfo), r["close"]) for r in rows]
        if market == "HK" or (len(days) >= step and rows and
                              datetime.fromtimestamp(rows[0]["open_time"], now.tzinfo).time() == clock(9, 30)):
            return "富途", prices
    except indices._ERRORS:
        if market != "US":
            raise

    # Replace the entire series. If the fallback is down, only exact
    # endpoints in the shorter Futu history can be compared.
    try:
        return "Yahoo Finance", _spx(step, now)
    except indices._ERRORS:
        if len(prices) < 2:
            raise
        return "富途", prices


def _load(market, step, now):
    if not step:
        source, prices = "腾讯行情", _daily(market, now)
    elif market == "CN":
        source, prices = "腾讯行情", _china(step, now)
    else:
        source, prices = _foreign(market, step, now)

    rows = []
    for stamp, close in prices:
        if stamp > now or stamp.weekday() >= 5:
            continue
        if step:
            minute = stamp.hour * 60 + stamp.minute
            if (stamp.second or stamp.microsecond or minute % step or
                    not 570 < minute <= (900 if market == "CN" else 960) or
                    (market == "CN" and 690 < minute <= 780) or
                    (market == "HK" and 720 < minute <= 780)):
                continue  # Includes zero-duration auction points.
        ts = int(stamp.timestamp())
        if (rows and ts <= rows[-1]["time"]) or isinstance(close, bool):
            raise ValueError("Invalid index observations")
        rows.append(dict(time=ts, close=indices._price(close)))
    if not 2 <= len(rows) <= (390 if step else 300):
        raise ValueError("Missing index history")
    return source, rows


def fetch(symbol, step):
    """Only the market and interval select a source. Share each request across all listings."""
    try:
        suffix = news_feed._listing(symbol).rsplit(".", 1)[1]
    except ValueError:
        return dict(ok=False)
    market = "CN" if suffix in ("SH", "SZ") else suffix
    if type(step) is not int or (market, step) not in _LOCKS:
        return dict(ok=False)
    key = market, step
    with _LOCKS[key]:
        entry = _cache.get(key)
        if entry and time.monotonic() < entry[0]:
            return entry[1]
        result = dict(ok=False, market=market, name=_INDEX[market][0], step=step, rows=[])
        try:
            now = datetime.now(indices._ZONES[market])
            source, rows = _load(market, step, now)
            result.update(ok=True, source=source, rows=rows, updated=int(now.timestamp()))
            ttl = 30 if step else 120
        except indices._ERRORS:
            ttl = 10
        _cache[key] = time.monotonic() + ttl, result
        return result
