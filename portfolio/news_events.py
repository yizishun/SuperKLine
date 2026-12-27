"""Local event timelines. Only server-resolved public articles can supply links."""

import json
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import closing, contextmanager

import news_event_ai
import news_event_search as search
import news_feed
import news_model
from holdings import HOME

DATABASE = HOME / "news-events.sqlite3"
_ARTICLE_ID = re.compile(r"(longbridge|finnhub|futu):[a-zA-Z0-9_-]{1,96}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, title_key TEXT NOT NULL,
    note TEXT NOT NULL, keywords TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_symbols (
    event_id TEXT REFERENCES events(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY(event_id, symbol)
);
CREATE INDEX IF NOT EXISTS events_by_symbol ON event_symbols(symbol, event_id);
CREATE TABLE IF NOT EXISTS event_articles (
    event_id TEXT NOT NULL, symbol TEXT NOT NULL, id TEXT NOT NULL,
    title TEXT NOT NULL, time INTEGER NOT NULL, publisher TEXT NOT NULL,
    provider TEXT NOT NULL, url TEXT NOT NULL, summary TEXT NOT NULL,
    PRIMARY KEY(event_id, symbol, id),
    FOREIGN KEY(event_id, symbol) REFERENCES event_symbols(event_id, symbol) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS event_timeline ON event_articles(event_id, symbol, time, id);

-- Additive migration. Existing events stay opted out, including after restore.
CREATE TABLE IF NOT EXISTS tracking (
    id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL DEFAULT 0,
    daily_cap INTEGER NOT NULL DEFAULT 20, since INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0, last_run INTEGER, next_run INTEGER,
    status TEXT NOT NULL DEFAULT 'idle', unavailable INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO tracking(id) VALUES(1);
CREATE TABLE IF NOT EXISTS event_watches (
    event_id TEXT NOT NULL, symbol TEXT NOT NULL, since INTEGER NOT NULL,
    revision TEXT NOT NULL, last_call INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(event_id, symbol),
    FOREIGN KEY(event_id, symbol) REFERENCES event_symbols(event_id, symbol) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS tracking_usage (
    day INTEGER PRIMARY KEY, used INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_checks (
    event_id TEXT NOT NULL, symbol TEXT NOT NULL, id TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', snapshot TEXT,
    unread INTEGER NOT NULL DEFAULT 0, checked INTEGER NOT NULL,
    PRIMARY KEY(event_id, symbol, id),
    FOREIGN KEY(event_id, symbol) REFERENCES event_symbols(event_id, symbol) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS checks_by_state ON event_checks(event_id,symbol,state,unread);
PRAGMA user_version=1;
"""

# The first UI binds one listing at creation. Keeping the join and provenance
# separate allows the same event to cover several listings in a future view.
_SELECT = """
SELECT e.id, s.symbol, s.name, e.title, e.note, e.keywords, e.archived, e.created, e.updated,
       w.event_id IS NOT NULL AS auto,
       (SELECT count(*) FROM event_checks c WHERE c.event_id=e.id AND c.symbol=s.symbol AND c.unread=1) AS unread,
       (SELECT count(*) FROM event_checks c WHERE c.event_id=e.id AND c.symbol=s.symbol AND c.state='pending') AS pending,
       min(a.time) AS first, max(a.time) AS last, count(a.id) AS count,
       coalesce((SELECT n.title FROM event_articles n
                 WHERE n.event_id=e.id AND n.symbol=s.symbol ORDER BY n.time DESC, n.id DESC LIMIT 1), '') AS latestTitle
FROM events e JOIN event_symbols s ON s.event_id=e.id
LEFT JOIN event_watches w ON w.event_id=e.id AND w.symbol=s.symbol
LEFT JOIN event_articles a ON a.event_id=s.event_id AND a.symbol=s.symbol
"""


class EventError(Exception):
    """Only fixed public error codes may cross the chart bridge."""


@contextmanager
def transaction(write=False):
    DATABASE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not DATABASE.exists():
        DATABASE.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(DATABASE, timeout=3)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            db.executescript("BEGIN IMMEDIATE;" + (_SCHEMA if not version else "") + search.SCHEMA + "COMMIT;")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def day(now):
    """All listings share one Beijing calendar day, regardless of host timezone."""
    return (now + 8 * 3600) // 86400


def tracking(db, now):
    setting = db.execute("SELECT * FROM tracking WHERE id=1").fetchone()
    used = db.execute("SELECT used FROM tracking_usage WHERE day=?", (day(now),)).fetchone()
    used = used[0] if used else 0
    active = db.execute("SELECT count(*) FROM event_watches").fetchone()[0]
    enabled, cap = bool(setting["enabled"]), setting["daily_cap"]
    due, status = setting["next_run"] or now, setting["status"]
    if not enabled or not active:
        status, due = ("idle" if enabled else "off"), None
    elif used >= cap:
        status, due = "quota", (day(now)+1) * 86400 - 8 * 3600
    elif not news_model.MODEL:
        status = "model"
    return dict(enabled=enabled, limit=cap, used=used, active=active, model=news_model.MODEL,
                lastRun=setting["last_run"], nextRun=due, running=status=="running",
                status=status, unavailable=setting["unavailable"])


def _symbol(value):
    code, market = news_feed._listing(value).rsplit(".", 1)
    if market == "HK":
        return code.zfill(5) + ".HK"
    return code + "." + {"SH": "XSHG", "SZ": "XSHE"}.get(market, market)


def _text(value, limit):
    if not isinstance(value, str) or "\x00" in value:
        raise EventError("invalid")
    value = value.strip()
    if len(value) > limit:
        raise EventError("limit")
    return value


def _fields(db, args, symbol, event_id):
    title = _text(args.get("title"), 120)
    key = " ".join(unicodedata.normalize("NFKC", title).casefold().split())
    if not key:
        raise EventError("invalid")
    if db.execute("SELECT 1 FROM events e JOIN event_symbols s ON s.event_id=e.id "
                  "WHERE s.symbol=? AND e.title_key=? AND e.id!=?", (symbol, key, event_id)).fetchone():
        raise EventError("duplicate")
    return title, key, _text(args.get("note", ""), 2000), _text(args.get("keywords", ""), 240)


def snapshot(item):
    key = item["id"]
    if (not _ARTICLE_ID.fullmatch(key) or item["provider"] != key.split(":", 1)[0]
            or type(item["time"]) is not int):
        raise EventError("stale")
    return dict(id=key, title=item["title"], time=item["time"], publisher=item["publisher"],
                provider=item["provider"], url=news_feed._link(item["url"]), summary=item["summary"])


def insert_article(db, event_id, symbol, item):
    db.execute("INSERT INTO event_articles (event_id,symbol,id,title,time,publisher,provider,url,summary) "
               "VALUES(:event,:symbol,:id,:title,:time,:publisher,:provider,:url,:summary)",
               dict(snapshot(item), event=event_id, symbol=symbol))


def _articles(db, op, event_id, symbol, ids):
    if not isinstance(ids, list) or (op != "create" and not ids):
        raise EventError("invalid")
    if len(ids) > 1000:
        raise EventError("limit")
    if not all(isinstance(key, str) and _ARTICLE_ID.fullmatch(key) for key in ids):
        raise EventError("invalid")
    if not ids:
        return False
    existing = {row[0] for row in db.execute(
        "SELECT id FROM event_articles WHERE event_id=? AND symbol=?", (event_id, symbol))}
    if op in ("unlink", "read"):
        remove = existing.intersection(ids)
        keys = [(event_id, symbol, key) for key in remove]
        if op == "read":
            db.executemany("UPDATE event_checks SET unread=0 WHERE event_id=? AND symbol=? AND id=?", keys)
            return False
        db.executemany("DELETE FROM event_articles WHERE event_id=? AND symbol=? AND id=?", keys)
        # A manually removed article must not be auto-linked again.
        db.executemany("INSERT OR REPLACE INTO event_checks(event_id,symbol,id,state,checked) "
                       "VALUES(?,?,?,'removed',?)", [(*key, int(time.time())) for key in keys])
        return bool(remove)
    missing = set(ids) - existing
    if not missing:
        return False
    # Never trust a client-supplied headline, URL or text. Snapshot only the
    # feed fields needed by the timeline, independently of feed eviction.
    source = {a["id"]: a for a in news_feed.cached_articles(symbol)}
    for key in missing:
        if key not in source:
            raise EventError("stale")
        insert_article(db, event_id, symbol, source[key])
        db.execute("UPDATE event_checks SET state='accepted', snapshot=NULL, unread=0 "
                   "WHERE event_id=? AND symbol=? AND id=?", (event_id,symbol,key))
    return True


def _events(db, where="", params=()):
    rows = db.execute(_SELECT + where + " GROUP BY e.id, s.symbol ORDER BY e.updated DESC, e.rowid DESC", params)
    return [dict(row, archived=bool(row["archived"]), auto=bool(row["auto"])) for row in rows]


def _get(db, event_id):
    events = _events(db, "WHERE e.id=?", (event_id,))
    if not events:
        raise EventError("not_found")
    event = events[0]
    params = (event_id, event["symbol"])
    event["searches"] = search.sources(db, *params)
    event["searchSources"] = [r["provider"] for r in event["searches"]]
    event["searchChecked"] = max((r["checked"] for r in event["searches"] if r["checked"]), default=None)
    matches = dict(db.execute("SELECT id,phrase FROM event_matches WHERE event_id=? AND symbol=? AND phrase!=''", params))
    articles = db.execute("""
        SELECT a.id,a.title,a.time,a.publisher,a.provider,a.url,a.summary,
               c.state,coalesce(c.reason,'') AS reason,c.unread
        FROM event_articles a LEFT JOIN event_checks c USING(event_id,symbol,id)
        WHERE a.event_id=? AND a.symbol=? ORDER BY a.time,a.id
    """, params)
    event["articles"] = []
    for row in articles:
        item = dict(row, unread=bool(row["unread"]))
        item["auto"] = item.pop("state") == "linked"
        event["articles"].append(item)
    candidates = db.execute("SELECT snapshot,reason FROM event_checks "
                            "WHERE event_id=? AND symbol=? AND state='pending' ORDER BY checked DESC", params)
    event["candidates"] = [dict(json.loads(row["snapshot"]), reason=row["reason"]) for row in candidates]
    for article in event["articles"] + event["candidates"]:
        if article["id"] in matches:
            article["matchedQuery"] = matches[article["id"]]
    return event


def _decide(db, args, event_id, symbol):
    key = args.get("article")
    if not isinstance(key, str) or not _ARTICLE_ID.fullmatch(key) or type(args.get("accept")) is not bool:
        raise EventError("invalid")
    params = (event_id,symbol,key)
    pending = db.execute("SELECT snapshot FROM event_checks WHERE event_id=? AND symbol=? "
                         "AND id=? AND state='pending'", params).fetchone()
    if not pending:
        raise EventError("stale")
    if args["accept"]:
        insert_article(db, event_id, symbol, json.loads(pending[0]))
    db.execute("UPDATE event_checks SET state=?,snapshot=NULL WHERE event_id=? AND symbol=? AND id=?",
               ("accepted" if args["accept"] else "ignored", *params))


def _settings(db, args, now):
    enabled, cap = args.get("enabled"), args.get("limit")
    if type(enabled) is not bool or type(cap) is not int or not 1 <= cap <= 200:
        raise EventError("invalid")
    # Changing the daily limit must neither reset usage nor move the cutoff.
    db.execute("""UPDATE tracking SET enabled=:enabled, daily_cap=:cap,
        since=CASE WHEN enabled!=:enabled THEN :now ELSE since END,
        generation=generation+(enabled!=:enabled), next_run=:now,
        status='idle' WHERE id=1""", dict(enabled=enabled,cap=cap,now=now))
    return dict(ok=True)


def _watch(db, event_id, symbol, enabled, now):
    if type(enabled) is not bool:
        raise EventError("invalid")
    if enabled:
        db.execute("INSERT OR IGNORE INTO event_watches(event_id,symbol,since,revision) VALUES(?,?,?,?)",
                   (event_id, symbol, now, secrets.token_hex(12)))
    else:
        db.execute("DELETE FROM event_watches WHERE event_id=? AND symbol=?", (event_id, symbol))
        db.execute("UPDATE event_searches SET state='idle',checked=NULL,hits=0 WHERE event_id=? AND symbol=?",
                   (event_id, symbol))
    db.execute("UPDATE tracking SET next_run=? WHERE id=1", (now,))


def _apply(db, args, op):
    now = int(time.time())
    if op == "settings":
        return _settings(db, args, now)
    if op == "badges":
        symbol = _symbol(args["symbol"]) if "symbol" in args else None
        rows = db.execute("""
            SELECT e.id,e.updated,w.event_id IS NOT NULL AS auto,
                (SELECT max(x.checked) FROM event_searches x WHERE x.event_id=e.id AND x.symbol=s.symbol) AS searchChecked,
                (SELECT count(*) FROM event_articles a WHERE a.event_id=e.id AND a.symbol=s.symbol) AS count,
                coalesce(sum(c.unread),0) AS unread,coalesce(sum(c.state='pending'),0) AS pending
            FROM events e JOIN event_symbols s ON s.event_id=e.id
            LEFT JOIN event_watches w USING(event_id,symbol)
            LEFT JOIN event_checks c USING(event_id,symbol)
            WHERE NOT e.archived AND (? IS NULL OR s.symbol=?) GROUP BY e.id,s.symbol""", (symbol,symbol))
        events = [dict(row, auto=bool(row["auto"])) for row in rows]
        return dict(ok=True, events=events, unread=sum(r["unread"] for r in events),
                    pending=sum(r["pending"] for r in events))
    if op == "list":
        events = _events(db, "WHERE s.symbol=?", (_symbol(args["symbol"]),)) if "symbol" in args else _events(db)
        return dict(ok=True, events=events)
    if op == "create":
        event_id = secrets.token_hex(16)
        symbol = _symbol(args.get("symbol"))
        fields = _fields(db, args, symbol, event_id)
        name = _text(args.get("name", ""), 240)
        db.execute("INSERT INTO events (id,title,title_key,note,keywords,created,updated) VALUES(?,?,?,?,?,?,?)",
                   (event_id, *fields, now, now))
        db.execute("INSERT INTO event_symbols (event_id,symbol,name) VALUES(?,?,?)", (event_id, symbol, name))
        _articles(db, op, event_id, symbol, args.get("articles", []))
    else:
        event_id = args.get("id")
        if not isinstance(event_id, str) or not re.fullmatch("[0-9a-f]{32}", event_id):
            raise EventError("invalid")
        if op == "get":
            return dict(ok=True, event=_get(db, event_id))
        record = db.execute("SELECT s.symbol, e.archived,e.keywords FROM events e JOIN event_symbols s ON s.event_id=e.id "
                            "WHERE e.id=?", (event_id,)).fetchone()
        if not record:
            raise EventError("not_found")
        symbol, archived, previous_keywords = record
        if op in ("link", "unlink", "auto", "decide", "read") or "symbol" in args:
            if _symbol(args.get("symbol")) != symbol:
                raise EventError("invalid")
        if op == "archive":
            if type(args.get("archived")) is not bool:
                raise EventError("invalid")
            db.execute("UPDATE events SET archived=?,updated=? WHERE id=? AND archived!=?",
                       (args["archived"], now, event_id, args["archived"]))
            if args["archived"]:
                _watch(db, event_id, symbol, False, now)
        elif archived:
            raise EventError("archived")
        elif op == "auto":
            _watch(db, event_id, symbol, args.get("enabled"), now)
        elif op == "decide":
            _decide(db, args, event_id, symbol)
            db.execute("UPDATE events SET updated=? WHERE id=?", (now, event_id))
        elif op == "edit":
            fields = _fields(db, args, symbol, event_id)
            db.execute("UPDATE events SET title=?,title_key=?,note=?,keywords=?,updated=? WHERE id=?",
                       (*fields, now, event_id))
            db.execute("UPDATE event_watches SET revision=? WHERE event_id=? AND symbol=?",
                       (secrets.token_hex(12),event_id,symbol))
        elif _articles(db, op, event_id, symbol, args.get("articles")):
            db.execute("UPDATE events SET updated=? WHERE id=?", (now, event_id))
    if op in ("create", "edit"):
        try:
            search.configure(db, event_id, symbol, args.get("searchSources"), fields[-1],
                             op == "edit" and previous_keywords != fields[-1], now)
        except ValueError:
            raise EventError("keywords") from None
    return dict(ok=True, event=_get(db, event_id))


def _suggest(args):
    symbol = _symbol(args.get("symbol"))
    title = _text(args.get("title"), 120)
    name = _text(args.get("name", ""), 240)
    if not title:
        raise EventError("invalid")
    if args["op"] == "create":
        # Reject duplicate names before spending a call. Do not hold a write
        # transaction while waiting for the model. The insert checks again.
        with transaction() as db:
            _fields(db, args, symbol, "")
    try:
        return news_event_ai.suggest(symbol, name, title)
    except news_model.NewsModelError:
        raise EventError("suggest") from None


def handle(args):
    op = args.get("op") if isinstance(args, dict) else None
    if op not in ("preview", "keywords", "list", "get", "create", "edit", "archive", "link", "unlink", "settings", "auto", "decide", "read", "badges"):
        return dict(ok=False, error="invalid")
    try:
        if op == "preview":
            _symbol(args.get("symbol"))
            try:
                return search.preview(args.get("searchSources"), _text(args.get("keywords"), 240))
            except ValueError:
                raise EventError("keywords") from None
        if op == "keywords":
            return dict(ok=True, keywords=_suggest(args))
        if op == "create" and args.get("generate") is True and not args.get("keywords"):
            args = dict(args, keywords="、".join(_suggest(args)))
        with transaction(write=op not in ("list", "get", "badges")) as db:
            result = _apply(db, args, op)
            result["tracking"] = tracking(db, int(time.time()))
            return result
    except EventError as exc:
        return dict(ok=False, error=str(exc))
    except (KeyError, TypeError, ValueError, OverflowError):
        return dict(ok=False, error="invalid")
    except (sqlite3.Error, OSError):
        return dict(ok=False, error="storage")
