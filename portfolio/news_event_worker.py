"""One background poller for the local panel. No browser or portfolio access."""

import json
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager

import news_article
import news_event_ai
import news_event_search as search
import news_events as store
import news_feed
import news_model
from news_publisher import text_key

INTERVAL = 600
MAX_READS = 32
RETRY_AFTER = 3600
_WAKE = threading.Event()
_RUN = threading.Lock()


def wake():
    _WAKE.set()


def _current(db, event):
    # Re-check after slow I/O. Disabling, restoring, or editing an event
    # invalidates work started under the previous opt-in or prompt.
    return db.execute("""
        SELECT 1 FROM event_watches w JOIN events e ON e.id=w.event_id CROSS JOIN tracking t
        WHERE t.enabled AND NOT e.archived AND t.generation=:generation AND w.revision=:revision
          AND w.event_id=:id AND w.symbol=:symbol
    """, event).fetchone() is not None


def _identity(article):
    link = article.get("url", "")
    if not link.startswith("https://gu.qq.com/"):
        link = link.partition("#")[0]
    title = text_key(article["title"])
    return link, title if len(title) >= 8 and not article["title"].endswith("…") else ""


def _seen(db, params):
    """Index older editions once per batch, before spending a full-text read."""
    links, titles = set(), {}
    def remember(url, title, stamp):
        if url:
            links.add(url)
        if title:
            titles.setdefault(title, []).append(stamp)

    for row in db.execute("SELECT link,headline,published FROM event_matches WHERE event_id=? AND symbol=?", params):
        remember(*row)
    for row in db.execute("SELECT url,title,time FROM event_articles WHERE event_id=? AND symbol=?", params):
        remember(*_identity(dict(row)), row["time"])

    def duplicate(article):
        link, title = _identity(article)
        return link in links or any(abs(article["time"] - ts) < 86400 for ts in titles.get(title, ()))
    return duplicate


def _reserve(event, article):
    """Take an attempt and the deduplication slot in the same transaction."""
    key = (event["id"], event["symbol"], article["id"])
    with store.transaction(write=True) as db:
        now = int(time.time())
        if not _current(db, event):
            return False
        if db.execute("SELECT 1 FROM event_articles WHERE event_id=? AND symbol=? AND id=?", key).fetchone():
            return False
        if db.execute("SELECT 1 FROM event_checks WHERE event_id=? AND symbol=? AND id=?", key).fetchone():
            return False
        if _seen(db, key[:2])(article):
            return False
        settings = store.tracking(db, now)
        if settings["used"] >= settings["limit"]:
            return False
        db.execute("INSERT INTO tracking_usage(day,used) VALUES(?,1) "
                   "ON CONFLICT(day) DO UPDATE SET used=used+1", (store.day(now),))
        db.execute("INSERT INTO event_checks(event_id,symbol,id,state,checked) VALUES(?,?,?,'reserved',?)",
                   (*key, now))
        db.execute("""INSERT INTO event_matches(event_id,symbol,id,phrase,link,headline,published)
                      VALUES(?,?,?,?,?,?,?)""", (*key, article.get("_query", ""), *_identity(article), article["time"]))
        db.execute("UPDATE event_watches SET last_call=? WHERE event_id=? AND symbol=?", (now,*key[:2]))
        return True


def _finish(event, article, level, reason):
    key = (event["id"], event["symbol"], article["id"])
    with store.transaction(write=True) as db:
        current = _current(db, event)
        state = {"high":"linked", "medium":"pending", "low":"ignored"}.get(level, "failed") if current else "cancelled"
        pending = json.dumps(store.snapshot(article), ensure_ascii=False) if state == "pending" else None
        # A manual link/removal while waiting for the model wins.
        changed = db.execute("""
            UPDATE event_checks SET state=?,reason=?,snapshot=?,unread=?
            WHERE event_id=? AND symbol=? AND id=? AND state='reserved'
        """, (state, reason if state in ("linked", "pending") else "", pending, state=="linked", *key))
        if not changed.rowcount or state not in ("linked", "pending"):
            return
        if state == "linked":
            store.insert_article(db, *key[:2], article)
        db.execute("UPDATE events SET updated=? WHERE id=?", (int(time.time()),event["id"]))


def _candidates(event, feed, now, extra=()):
    params = (event["id"], event["symbol"])
    with store.transaction() as db:
        known = {r[0] for r in db.execute("SELECT id FROM event_articles WHERE event_id=? AND symbol=?", params)}
        duplicate = _seen(db, params)
        deferred = set()
        for key, state in db.execute("SELECT id,state FROM event_checks WHERE event_id=? AND symbol=?", params):
            (deferred if state=="unavailable" else known).add(key)
    eligible = []
    sources = {s["provider"] for s in feed["sources"] if s["state"] == "ok"}
    groups = feed["items"]
    if extra:
        # Never revive stale ticker results just because a keyword request succeeded.
        rows = [edition for group in groups for edition in
                [{k:v for k,v in group.items() if k!="related"}, *group.get("related", [])]
                if edition["provider"] in sources]
        # Prefer the fresh keyword result for identical IDs. Its verified
        # edition can be read without issuing another Futu search.
        groups = news_feed._group([*extra, *rows])
    for group in groups:
        # Keep editions of one syndicated story together. Do not forward
        # group metadata into the publisher's exact-edition verification.
        main = dict(group)
        editions = [main, *main.pop("related", [])]
        if any(row["id"] in known or duplicate(row) for row in editions):
            continue
        choices = [row for row in editions if row["id"] not in deferred and (row.get("_query") or row["provider"] in sources)
                   and event["since"] < row["time"] <= now]
        if not choices:
            continue
        rank = max(news_event_ai.score(event, row) for row in choices)
        if rank > 0:
            eligible.append((rank, choices[0]["time"], choices))
    eligible.sort(key=lambda item: item[:2], reverse=True)
    return deque(item[2] for item in eligible)


def _defer(event, editions):
    # Inaccessible stories must not take up every slot on each poll.
    with store.transaction(write=True) as db:
        if _current(db, event):
            db.executemany("""INSERT OR IGNORE INTO event_checks(event_id,symbol,id,state,checked)
                              VALUES(?,?,?,'unavailable',?)""",
                           [(event["id"],event["symbol"],a["id"],int(time.time())) for a in editions])


def _ready(event, stop):
    if stop.is_set():
        return False
    with store.transaction() as db:
        if not _current(db, event):
            return False
        settings = store.tracking(db, int(time.time()))
        return settings["used"] < settings["limit"]


def _scan(watches, stop):
    if not news_model.available():
        return "model", 0
    feeds, queue = {}, deque()
    searches = search.Round(store, _current, stop)
    status, unavailable = "ok", 0
    for event in watches:
        if not _ready(event, stop):
            continue
        symbol = event["symbol"]
        if symbol not in feeds:
            try:
                feeds[symbol] = news_feed.fetch(symbol)
            except (ValueError, OSError, RuntimeError):
                feeds[symbol] = None
        feed = feeds[symbol] or dict(sources=[], items=[])
        if (not any(s["state"] == "ok" for s in feed["sources"]) or
                any(s["state"] not in ("ok", "missing") for s in feed["sources"])):
            status = "source"
        extra = searches.fetch(event)
        candidates = _candidates(event, feed, int(time.time()), extra)
        if candidates:
            queue.append((event, candidates))

    # Round robin by event, starting with the least recently served event.
    # Only the current verified body is held in memory. A failed fetch
    # cannot spend a model call. Back off failed full-text downloads.
    attempts = 0
    while queue and attempts < MAX_READS:
        event, candidates = queue.popleft()
        if not _ready(event, stop):
            continue
        choices = candidates.popleft()
        if candidates:
            queue.append((event, candidates))
        batch = choices[:MAX_READS-attempts]
        for article in batch:
            if stop.is_set():
                return status, unavailable
            attempts += 1
            try:
                body, _ = news_article.read(article)
                break
            except (news_article.ArticleError, OSError, KeyError, ValueError, TypeError):
                continue
        else:
            unavailable += 1
            _defer(event, batch)
            continue
        if stop.is_set() or not _reserve(event, article):
            continue
        try:
            level, reason = news_event_ai.classify(event, article, body)
        except news_model.NewsModelError:
            # The provider may have billed a timed-out request. Never replay
            # it or burn the rest of the budget on a broken model endpoint.
            _finish(event, article, None, "")
            return "model", unavailable
        if level == "high" and article.get("_query"):
            # An untagged industry or product lead needs confirmation even
            # when the model thinks it directly advances the event.
            name = text_key(event["name"])
            code = event["symbol"].split(".")[0]
            named = (len(name) >= 2 and name in text_key(body)) or (
                code.isdigit() and re.search(r"(?<![0-9])" + re.escape(code) + r"(?![0-9])", body))
            if not named:
                level = "medium"
        _finish(event, article, level, reason)
    return status, unavailable


def run_due(stop):
    """Return the delay until another check. No network when opted out."""
    if not _RUN.acquire(blocking=False):
        return INTERVAL
    try:
        now = int(time.time())
        with store.transaction(write=True) as db:
            settings = store.tracking(db, now)
            due = settings["nextRun"]
            if due is None:
                return INTERVAL
            if due > now:
                return min(INTERVAL, due-now)
            watches = [dict(row) for row in db.execute("""
                SELECT e.id,e.title,e.keywords,e.note,s.symbol,s.name,w.revision,
                       max(w.since,t.since) AS since,t.generation
                FROM event_watches w JOIN event_symbols s USING(event_id,symbol)
                JOIN events e ON e.id=w.event_id CROSS JOIN tracking t
                WHERE NOT e.archived AND t.enabled ORDER BY w.last_call,e.created,e.id
            """)]
            if not watches:
                return INTERVAL
            db.execute("DELETE FROM event_checks WHERE state='unavailable' AND checked<=?", (now-RETRY_AFTER,))
            db.execute("UPDATE tracking SET status='running',next_run=? WHERE id=1", (now+INTERVAL,))
        status, unavailable = "error", 0
        try:
            status, unavailable = _scan(watches, stop)
        finally:
            with store.transaction(write=True) as db:
                ended = int(time.time())
                db.execute("""UPDATE tracking SET status=?,last_run=?,unavailable=?,
                    next_run=min(next_run,?) WHERE generation=? AND enabled""",
                           (status,ended,unavailable,ended+INTERVAL,watches[0]["generation"]))
                due = store.tracking(db, ended)["nextRun"]
        return min(INTERVAL, max(1, due-ended)) if due else INTERVAL
    finally:
        _RUN.release()


def _poll(stop):
    while not stop.is_set():
        _WAKE.clear()
        try:
            delay = run_due(stop)
        except Exception:
            # Keep the panel alive across local storage / provider failures.
            # Do not log raw provider exceptions, credentials or event text.
            delay = INTERVAL
        if not stop.is_set():
            _WAKE.wait(delay)


@asynccontextmanager
async def lifespan(_app):
    stop = threading.Event()
    worker = threading.Thread(target=_poll, args=(stop,), name="event-tracking", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        wake()
