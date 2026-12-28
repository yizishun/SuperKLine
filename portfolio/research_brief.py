"""Bounded public context for scheduled market research. No live data requests."""

import re
import sqlite3
from contextlib import closing

import holdings
import research_leads
import scan_store
from scan_feeds import market_for

_LIMIT = 8
_HISTORY = 4 * 86400
_UNAVAILABLE = (OSError, sqlite3.Error, AttributeError, KeyError, TypeError, ValueError,
                OverflowError, RecursionError)


def _rotate(items, ts, *, keep=0):
    """Deterministic hourly rotation, with a daily offset for the same slot tomorrow."""
    if len(items) <= _LIMIT:
        return items
    other = items[keep:]
    index = (ts // 3600 + ts // 86400) % len(other)
    return items[:keep] + (other[index:] + other[:index])[:_LIMIT-keep]


def _observations(market, ts):
    # Do not initialize or migrate a database from the context reader.
    import research_store
    import research_watch
    path = holdings.HOME / "research.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if (research_store.config(db)["settings"]["enabled"] is not True
                or research_watch.config(db)["settings"]["enabled"] is not True):
            return []
        rows = db.execute("""SELECT DISTINCT symbol FROM watches
            WHERE status='active' AND NOT paper AND market=? AND created<=? AND since<=?
              AND typeof(until)='integer' AND (until>? OR locked)
            ORDER BY symbol LIMIT 100""", (market, ts, ts, ts))
        return _rotate([code for code, in rows if code != "00000.HK" and market_for(code) == market], ts)


def _candidates(db, market, ts, resumed):
    # The historical cross is a lead, not a still-valid quote. Keep its exact
    # timestamp. Exclude short-window moves available only for personal lists.
    rows = db.execute("""SELECT symbol, stamp, detected, change, rule FROM signals
        WHERE market=? AND rule IN ('rise','fall') AND stamp>? AND stamp>=? AND stamp<=?
          AND detected BETWEEN stamp AND ?
        ORDER BY stamp DESC, abs(change) DESC, symbol LIMIT 256""",
                      (market, ts-_HISTORY, resumed, ts, ts))
    signals = {}
    for symbol, stamp, detected, change, rule in rows:
        if (symbol in signals or symbol == "00000.HK" or market_for(symbol) != market
                or type(stamp) is not int or type(detected) is not int
                or not scan_store.valid_time(market, stamp, detected)
                or type(change) not in (int, float)
                or not -100 < change <= 1e6 or not change or (change > 0) != (rule == "rise")):
            continue
        signals[symbol] = dict(symbol=symbol, stamp=stamp, change=change, rule=rule)
    return _rotate(list(signals.values()), ts, keep=2)


def _headlines(symbols, ts):
    # Restrict the cache lookup to already selected symbols. Browsing a
    # different chart should never nominate a symbol for autonomous research.
    if not symbols:
        return []
    rows = research_leads._headlines(symbols, ts)
    items = []
    for symbol, entries in rows.items():
        for row in entries:
            title = row["title"]
            if not re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", title):
                items.append(dict(symbol=symbol, stamp=row["stamp"], title=title))
    unique = {}
    for item in sorted(items, key=lambda entry: -entry["stamp"]):
        key = re.sub(r"[\s，,。!?！？]+", "", item["title"].casefold())
        if key:
            unique.setdefault(key, item)
    return _rotate(list(unique.values()), ts, keep=2)


def context(market, ts):
    """Return optional public leads. Absence of a cache is not a negative signal."""
    out = dict(observations=[], candidates=[], headlines=[])
    if market not in ("CN", "HK", "US") or type(ts) is not int or not 0 < ts < 10**11:
        return out
    try:
        with scan_store.transaction() as db:
            if scan_store.config(db)[1]["markets"][market] is not True:
                return out
            resumed = scan_store.progress(db, market).get("resumed", 0)
            out["candidates"] = _candidates(db, market, ts, resumed)
    except _UNAVAILABLE:
        pass
    try:
        out["observations"] = _observations(market, ts)
    except _UNAVAILABLE:
        pass
    symbols = dict.fromkeys(out["observations"] + [item["symbol"] for item in out["candidates"]])
    try:
        out["headlines"] = _headlines(symbols, ts)
    except _UNAVAILABLE:
        pass
    return out
