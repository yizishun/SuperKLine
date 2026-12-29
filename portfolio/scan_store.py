"""Local market monitor. Keep real candidates, test results and account data separate."""

import json
import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import holdings

ZONES = {m: ZoneInfo(z) for m, z in (("CN", "Asia/Shanghai"), ("HK", "Asia/Hong_Kong"),
                                    ("US", "America/New_York"))}
DEFAULTS = dict(enabled=False, rise=5, fall=5, move=2, cooldown=30, markets=dict.fromkeys(ZONES, True))
HOURS = {"CN": ((570, 690), (780, 900)), "HK": ((570, 720), (780, 960)), "US": ((570, 960),)}
MAX_AGE = {"CN": 180, "HK": 1200, "US": 1200}
TTL = 30 * 60
HISTORY = 7 * 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
 id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER, settings TEXT, test_due INTEGER DEFAULT 0, test TEXT);
CREATE TABLE IF NOT EXISTS progress (market TEXT PRIMARY KEY, state TEXT, symbols TEXT);
CREATE TABLE IF NOT EXISTS observations (
 symbol TEXT PRIMARY KEY, stamp INTEGER, price REAL, history TEXT, move INTEGER);
CREATE TABLE IF NOT EXISTS signals (
 id INTEGER PRIMARY KEY, market TEXT, symbol TEXT, name TEXT, rule TEXT,
 stamp INTEGER, detected INTEGER, expires INTEGER, price REAL, base REAL, change REAL,
 source TEXT, priority INTEGER, threshold REAL, UNIQUE(symbol,rule,stamp));
CREATE INDEX IF NOT EXISTS signal_time ON signals(stamp DESC);
PRAGMA user_version=1;
"""


@contextmanager
def transaction(write=False):
    path = holdings.HOME / "market-monitor.sqlite3"
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
    # A read-only request on a fresh installation must not initialize a file.
    location = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    if not write and (not path.exists() or not path.stat().st_size):
        location = ":memory:"
    with closing(sqlite3.connect(location, uri=True, timeout=3)) as db, db:
        db.row_factory = sqlite3.Row
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            db.executescript("BEGIN IMMEDIATE;" + _SCHEMA)
            db.execute("INSERT OR IGNORE INTO config(id,revision,settings) VALUES(1,0,?)", (json.dumps(DEFAULTS),))
            db.commit()
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def config(db):
    row = db.execute("SELECT * FROM config").fetchone()
    settings = json.loads(row["settings"])
    # Installations predating individual market switches scanned all three.
    settings.setdefault("markets", DEFAULTS["markets"].copy())
    return row["revision"], settings, row["test_due"], json.loads(row["test"] or "null")


def market_scope():
    """Markets open to automatic research, with their last explicit resume time.

    The global price switch does not control separately opted-in event tracking.
    """
    with transaction() as db:
        flags = config(db)[1]["markets"]
        return {m: progress(db, m).get("resumed", 0) for m in ZONES if flags[m]}


def price_enabled(db, market, detected):
    """A price-only restart must not revive a pending signal or reset news tracking."""
    return config(db)[1]["enabled"] and detected >= progress(db, market).get("priceResumed", 0)


class Conflict(Exception):
    pass


def update(body, now):
    if body == {"op": "test"}:
        with transaction(True) as db:
            db.execute("UPDATE config SET test_due=?,test=NULL WHERE test_due=0", (now + 30,))
        return
    if (not isinstance(body, dict) or set(body) != {"op", "revision", "settings"}
            or body["op"] != "settings" or type(body["revision"]) is not int):
        raise ValueError()
    s = body["settings"]
    if (not isinstance(s, dict) or s.keys() - {"markets"} != DEFAULTS.keys() - {"markets"}
            or type(s["enabled"]) is not bool
            or type(s["cooldown"]) is not int or not 1 <= s["cooldown"] <= 240):
        raise ValueError()
    if "markets" in s:
        flags = s["markets"]
        if (not isinstance(flags, dict) or flags.keys() != ZONES.keys()
                or any(type(value) is not bool for value in flags.values())):
            raise ValueError()
    for key in ("rise", "fall", "move"):
        v = s[key]
        if type(v) not in (int, float) or not 0.1 <= v <= 100 or v != round(v, 1):
            raise ValueError()
    with transaction(True) as db:
        revision, old, _, _ = config(db)
        if revision != body["revision"]:
            raise Conflict()
        # Never re-enable a market when an older page only saves price rules.
        s = {"markets": old["markets"], **s}
        if old != s:
            db.execute("UPDATE config SET settings=?,revision=revision+1", (json.dumps(s),))
            # Re-evaluate scheduling on resume. Retain the cursor and prior prices
            # so editing a rule never replays the same quote as a new crossing.
            for market in ZONES:
                p = progress(db, market)
                if s["enabled"] and not old["enabled"]:
                    p["priceResumed"] = now
                if old["markets"][market] != s["markets"][market]:
                    p["focusWarning"] = ""
                    if s["markets"][market]:
                        p["resumed"] = now
                p.update(due=0, focusDue=0, retry=0, issues=0, warning="")
                save(db, market, p)
        return old["markets"] != s["markets"]


def progress(db, market):
    row = db.execute("SELECT state FROM progress WHERE market=?", (market,)).fetchone()
    if row:
        return json.loads(row[0])
    return dict(day="", round=0, total=0, checked=0, stale=0, valid=0, failed=0, lag=0, last=0,
                due=0, focusDue=0, focusIndex=0, issues=0, retry=0, warning="", source="", note="")


def save(db, market, state, symbols=None):
    db.execute("""INSERT INTO progress VALUES(?,?,?)
        ON CONFLICT(market) DO UPDATE SET state=excluded.state,symbols=coalesce(excluded.symbols,symbols)""",
               (market, json.dumps(state), json.dumps(symbols) if symbols is not None else None))


def day(market, now):
    return datetime.fromtimestamp(now, ZONES[market]).date().isoformat()


def lunch_window(market, ts):
    """The exchange-local day's regular break, even outside market hours."""
    sessions = HOURS.get(market, ())
    if len(sessions) != 2:
        return 0, 0
    # The exchange calendar imports ZONES from this module.
    import research_calendar as calendar

    local = datetime.fromtimestamp(ts, ZONES[market])
    _, _, closed = calendar.window(market, local.date(), "noon", calendar.RANGES[market]["noon"][0])
    if closed:  # Includes holidays, half days and unknown years.
        return 0, 0
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    close = int((midnight + timedelta(minutes=sessions[0][1])).timestamp())
    resume = int((midnight + timedelta(minutes=sessions[1][0])).timestamp())
    return close, resume


def day_close(market, ts):
    """Actual end of the exchange day, accounting for scheduled half days."""
    import research_calendar as calendar

    day = datetime.fromtimestamp(ts, ZONES[market]).date()
    end, _, closed = calendar.window(market, day, "post", calendar.RANGES[market]["post"][0])
    return 0 if closed else end


def market_expiry(market, stamp, ttl=TTL):
    """Pause the quote clock only for the remaining part of today's lunch."""
    expires = stamp + ttl
    close, resume = lunch_window(market, stamp)
    if close and ttl > 0 and stamp < resume and expires > close:
        expires += resume - max(stamp, close)
    return expires


def window(market, now):
    """Return regular session start and end, or (0, next weekday opening).

    These are polling windows. A holiday or early close cannot make an old
    quote current: each price still has to pass exchange-time checks.
    """
    local = datetime.fromtimestamp(now, ZONES[market])
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    while True:
        if midnight.weekday() < 5:
            for start, end in HOURS[market]:
                opening = int((midnight + timedelta(minutes=start)).timestamp())
                close = int((midnight + timedelta(minutes=end)).timestamp())
                if now < opening:
                    return 0, opening
                if now < close:
                    return opening, close
        midnight += timedelta(days=1)


def valid_time(market, stamp, now):
    return 0 <= now - stamp <= MAX_AGE[market] and 0 < window(market, now)[0] <= stamp


def _pct(price, base):
    return round((price / base - 1) * 100, 8)


def _crossings(q, prior, session, focus, settings, market):
    """Only a fresh entry into a threshold band can produce another signal."""
    stamp, price, prev = q["stamp"], q["price"], q["previous"]
    change = _pct(price, prev)
    same_session = prior and prior["stamp"] >= session
    same_day = same_session or (prior and day(market, prior["stamp"]) == day(market, stamp))
    before = _pct(prior["price"], prev) if same_day else 0
    hits, history, move = [], [], 0
    # After a long gap establish a baseline instead of dating an unknown
    # crossing to the instant a network connection or sleeping Mac returns.
    if not same_day or stamp - prior["stamp"] <= 15 * 60:
        if before < settings["rise"] <= change:
            hits.append(("rise", prev, change))
        if before > -settings["fall"] >= change:
            hits.append(("fall", prev, change))
    if focus:
        if same_session and stamp - prior["stamp"] <= 90:
            history = [x for x in json.loads(prior["history"]) if stamp - x[0] <= 345]
        if history and stamp - history[0][0] >= 255:
            _, base = min(history, key=lambda x: abs(stamp - x[0] - 300))
            delta = _pct(price, base)
            if abs(delta) >= settings["move"]:
                move = 1 if delta > 0 else -1
                if move != prior["move"]:
                    hits.append(("move", base, delta))
        history.append([stamp, price])
    return hits, history, move


def _candidate(q, market, focus, settings, hit, now):
    rule, base, change = hit
    return dict(market=market, symbol=q["symbol"], name=q["name"], rule=rule, stamp=q["stamp"],
                detected=now, expires=market_expiry(market, q["stamp"]), price=q["price"], base=base, change=change,
                source=q["source"], priority=focus, threshold=settings[rule])


def observe(db, market, symbols, quotes, priority, settings, now):
    """Write observations and candidates in the same transaction as the cursor."""
    valid = stale = failed = lag = 0
    opening, _ = window(market, now)
    for symbol in symbols:
        q = quotes.get(symbol)
        if (not q or q.get("symbol") != symbol or not all(math.isfinite(q[k]) and q[k] > 0
                                                          for k in ("price", "previous", "stamp"))):
            failed += 1
            continue
        stamp = int(q["stamp"])
        prior = db.execute("SELECT * FROM observations WHERE symbol=?", (symbol,)).fetchone()
        if not valid_time(market, stamp, now) or (prior and stamp < prior["stamp"]):
            stale += 1
            continue
        valid += 1
        lag = max(lag, now - stamp)
        if prior and stamp == prior["stamp"]:
            continue
        focus = symbol in priority
        hits, history, move = _crossings(q, prior, opening, focus, settings, market)
        db.execute("INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?)",
                   (symbol, stamp, q["price"], json.dumps(history), move))
        for hit in hits:
            data = _candidate(q, market, focus, settings, hit, now)
            db.execute("""INSERT INTO signals(market,symbol,name,rule,stamp,detected,expires,price,base,
                change,source,priority,threshold)
                SELECT :market,:symbol,:name,:rule,:stamp,:detected,:expires,:price,:base,:change,
                       :source,:priority,:threshold WHERE NOT EXISTS
                (SELECT 1 FROM signals WHERE symbol=:symbol AND rule=:rule AND stamp>:cutoff)""",
                       dict(data, cutoff=stamp - settings["cooldown"] * 60))
    return dict(valid=valid, stale=stale, failed=failed, lag=lag)


def run_test(now):
    """Exercise the same rule with a fictitious quote even when markets are closed."""
    with transaction(True) as db:
        _, _, due, _ = config(db)
        if not due or now < due:
            return
        q = dict(symbol="DEMO", name="模拟标的", price=106, previous=100, stamp=due, source="本机模拟")
        hits, _, _ = _crossings(q, None, due, False, DEFAULTS, "CN")
        test = _candidate(q, "CN", False, DEFAULTS, hits[0], now)
        db.execute("UPDATE config SET test_due=0,test=?", (json.dumps(dict(test, id=0, missed=now >= test["expires"])),))


def candidates(db, now, *, market=None, symbol=None, active_only=False, limit=200):
    where = ["stamp>=?", "stamp<=?"]
    args = [now - HISTORY, now]
    for field, value in (("market", market), ("symbol", symbol)):
        if value:
            where.append(field + "=?")
            args.append(value)
    if active_only:
        where.append("expires>?")
        args.append(now)
    suffix = " FROM signals WHERE " + " AND ".join(where)
    total, active = db.execute("SELECT count(*),sum(expires>?)" + suffix, [now, *args]).fetchone()
    rows = db.execute("SELECT *" + suffix + " ORDER BY stamp DESC,id DESC LIMIT ?", [*args, limit])
    return dict(totalCount=total, activeCount=active or 0,
                signals=[dict(r, active=r["expires"] > now, priority=bool(r["priority"])) for r in rows])


def has_candidate(identity, symbol):
    if not identity or not identity.isdecimal() or len(identity) > 18:
        return False
    with transaction() as db:
        return bool(db.execute("SELECT 1 FROM signals WHERE id=? AND symbol=?", (identity, symbol)).fetchone())
