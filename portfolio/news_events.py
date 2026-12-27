"""User-curated news timelines. Only the listing's cached public feed supplies links."""

import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import closing

import news_feed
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
"""

# The first UI binds one listing at creation. Keeping the join and provenance
# separate allows the same event to cover several listings in a future view.
_SELECT = """
SELECT e.id, s.symbol, s.name, e.title, e.note, e.keywords, e.archived, e.created, e.updated,
       min(a.time) AS first, max(a.time) AS last, count(a.id) AS count,
       coalesce((SELECT n.title FROM event_articles n
                 WHERE n.event_id=e.id AND n.symbol=s.symbol ORDER BY n.time DESC, n.id DESC LIMIT 1), '') AS latestTitle
FROM events e JOIN event_symbols s ON s.event_id=e.id
LEFT JOIN event_articles a ON a.event_id=s.event_id AND a.symbol=s.symbol
"""


class EventError(Exception):
    """Only fixed public error codes may cross the chart bridge."""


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
    if op == "unlink":
        remove = existing.intersection(ids)
        db.executemany("DELETE FROM event_articles WHERE event_id=? AND symbol=? AND id=?",
                       [(event_id, symbol, key) for key in remove])
        return bool(remove)
    missing = set(ids) - existing
    if not missing:
        return False
    # Never trust a client-supplied headline, URL or text. Snapshot only the
    # feed fields needed by the timeline, independently of feed eviction.
    source = {a["id"]: a for a in news_feed.cached_articles(symbol)}
    rows = []
    for key in missing:
        item = source.get(key)
        if not item or item.get("provider") != key.split(":", 1)[0] or type(item.get("time")) is not int:
            raise EventError("stale")
        rows.append((event_id, symbol, key, item["title"], item["time"], item["publisher"],
                     item["provider"], news_feed._link(item["url"]), item["summary"]))
    db.executemany("INSERT INTO event_articles "
                   "(event_id, symbol, id, title, time, publisher, provider, url, summary) "
                   "VALUES(?,?,?,?,?,?,?,?,?)", rows)
    return True


def _events(db, where="", params=()):
    rows = db.execute(_SELECT + where + " GROUP BY e.id, s.symbol ORDER BY e.updated DESC, e.rowid DESC", params)
    return [dict(row, archived=bool(row["archived"])) for row in rows]


def _get(db, event_id):
    events = _events(db, "WHERE e.id=?", (event_id,))
    if not events:
        raise EventError("not_found")
    event = events[0]
    articles = db.execute("SELECT id,title,time,publisher,provider,url,summary FROM event_articles "
                          "WHERE event_id=? AND symbol=? ORDER BY time,id", (event_id, event["symbol"]))
    event["articles"] = [dict(row) for row in articles]
    return event


def _apply(db, args, op):
    if op == "list":
        events = _events(db, "WHERE s.symbol=?", (_symbol(args["symbol"]),)) if "symbol" in args else _events(db)
        return dict(ok=True, events=events)
    now = int(time.time())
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
        record = db.execute("SELECT s.symbol, e.archived FROM events e JOIN event_symbols s ON s.event_id=e.id "
                            "WHERE e.id=?", (event_id,)).fetchone()
        if not record:
            raise EventError("not_found")
        symbol, archived = record
        if op in ("link", "unlink") or "symbol" in args:
            if _symbol(args.get("symbol")) != symbol:
                raise EventError("invalid")
        if op == "archive":
            if type(args.get("archived")) is not bool:
                raise EventError("invalid")
            db.execute("UPDATE events SET archived=?,updated=? WHERE id=? AND archived!=?",
                       (args["archived"], now, event_id, args["archived"]))
        elif archived:
            raise EventError("archived")
        elif op == "edit":
            fields = _fields(db, args, symbol, event_id)
            db.execute("UPDATE events SET title=?,title_key=?,note=?,keywords=?,updated=? WHERE id=?",
                       (*fields, now, event_id))
        elif _articles(db, op, event_id, symbol, args.get("articles")):
            db.execute("UPDATE events SET updated=? WHERE id=?", (now, event_id))
    return dict(ok=True, event=_get(db, event_id))


def handle(args):
    op = args.get("op") if isinstance(args, dict) else None
    if op not in ("list", "get", "create", "edit", "archive", "link", "unlink"):
        return dict(ok=False, error="invalid")
    try:
        DATABASE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not DATABASE.exists():
            DATABASE.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(DATABASE, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(_SCHEMA)
            # Serialize duplicate checks and writes across local browser tabs.
            db.execute("BEGIN" if op in ("list", "get") else "BEGIN IMMEDIATE")
            return _apply(db, args, op)
    except EventError as exc:
        return dict(ok=False, error=str(exc))
    except (KeyError, TypeError, ValueError, OverflowError):
        return dict(ok=False, error="invalid")
    except (sqlite3.Error, OSError):
        return dict(ok=False, error="storage")
