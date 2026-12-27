"""Full-text event checks for AI observations, isolated from personal events."""

import hashlib
import re
import threading
import time
from itertools import zip_longest

import news_article
import news_event_ai as ai
import news_event_search as search
import news_feed
import news_model
import research_leads as leads
from news_publisher import text_key

INTERVAL = 600
RETRY = 3600
_RUN = threading.Lock()

# event_searches is the private scheduler table required by search.Round. The
# connection belongs to research.sqlite3, never the user's event database.
# Attempts survive the removal of a watch, including failures and cancellations.
SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_news_polls (
 watch INTEGER PRIMARY KEY REFERENCES watches(id) ON DELETE CASCADE,
 version INTEGER, since INTEGER, checked INTEGER);
CREATE TABLE IF NOT EXISTS event_searches (
 event_id INTEGER REFERENCES watches(id) ON DELETE CASCADE,
 symbol TEXT, provider TEXT, since INTEGER, checked INTEGER,
 state TEXT DEFAULT 'idle', hits INTEGER DEFAULT 0, cursor INTEGER DEFAULT 0,
 PRIMARY KEY(event_id, symbol, provider));
CREATE TABLE IF NOT EXISTS watch_news_checks (
 watch INTEGER, version INTEGER, symbol TEXT, article TEXT,
 key TEXT, link TEXT, title TEXT, stamp INTEGER,
 checked INTEGER, level TEXT, reason TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS watch_news_time ON watch_news_checks(checked);
CREATE INDEX IF NOT EXISTS watch_news_by_symbol ON watch_news_checks(symbol,stamp);
CREATE INDEX IF NOT EXISTS watch_news_matches ON watch_news_checks(watch,level,stamp);
"""


def stats(db, ts):
    from research_store import day_start
    start = day_start(ts)
    return db.execute("""SELECT count(*) FROM watch_news_checks
        WHERE checked>=? AND checked<? AND level!='unavailable'""", (start, start+86400)).fetchone()[0]


def latest(db, watch):
    row = db.execute("""SELECT title,stamp,reason FROM watch_news_checks
        WHERE watch=? AND symbol=? AND level='high' ORDER BY stamp DESC LIMIT 1""",
                     (watch["id"], watch["symbol"])).fetchone()
    return dict(row) if row else None


def pending(db, watch, ts):
    since = max(watch["since"], ts - leads.NEWS_TTL)
    return [dict(row) for row in db.execute("""SELECT key,title,stamp,reason FROM watch_news_checks
        WHERE watch=? AND symbol=? AND version=? AND level='high' AND stamp>? AND stamp<=?
        ORDER BY stamp DESC""", (watch["id"], watch["symbol"], watch["version"], since, ts))]


def _event(watch, ts):
    # Each Codex condition has already passed validate_plan. Check the public
    # search grammar again at this boundary, and keep one topic per condition.
    topics = []
    terms = []
    for c in watch["conditions"]:
        if c["kind"] not in ("news", "risk"):
            continue
        phrases = search.phrases("、".join(c["keywords"]))
        terms.append(phrases)
        topics.append(dict(symbol=watch["symbol"], name=watch["name"],
                           title=c["text"], keywords="、".join(phrases)))
    # Interleave topics. Rotate excess terms hourly so the six-query cap
    # never permanently hides a condition. Local ranking uses every term.
    keywords = {}
    for group in zip_longest(*terms):
        for phrase in group:
            if phrase:
                keywords.setdefault(phrase.casefold(), phrase)
    queries = list(keywords.values())
    if len(queries) > 6:
        offset = 6 * ((ts-watch["since"]) // max(search.INTERVALS.values())) % len(queries)
        queries = queries[offset:] + queries[:offset]
    return dict(id=watch["id"], symbol=watch["symbol"], version=watch["version"],
                since=watch["since"], name=watch["name"], topics=topics,
                keywords="、".join(queries[:6]))


def _room(db, ts):
    import research_watch
    return stats(db, ts) < research_watch.config(db)["settings"]["newsLimit"]


def _current(db, event):
    import research_watch
    return any(all(row[k] == event[k] for k in ("id", "symbol", "version", "since"))
               for row in research_watch.eligible(db, int(time.time())))


def _claim(db, event, ts):
    """Avoid bursts across restarts. Reset keyword cursors only on changes."""
    if not _room(db, ts) or not _current(db, event):
        return False
    row = db.execute("SELECT * FROM watch_news_polls WHERE watch=?", (event["id"],)).fetchone()
    if row and row["version"] == event["version"] and row["since"] == event["since"]:
        if row["checked"] > ts - INTERVAL:
            return False
    else:
        db.execute("DELETE FROM event_searches WHERE event_id=?", (event["id"],))
        if event["keywords"]:
            db.executemany("INSERT INTO event_searches(event_id,symbol,provider,since) VALUES(?,?,?,?)",
                           [(event["id"], event["symbol"], p, event["since"]) for p in search.INTERVALS])
    db.execute("INSERT OR REPLACE INTO watch_news_polls VALUES(?,?,?,?)",
               (event["id"], event["version"], event["since"], ts))
    return True


def _identity(symbol, article):
    key = leads._article_key(symbol, article["id"], leads._label(article["title"], 512))
    link = article["url"]
    if not link.startswith("https://gu.qq.com/"):
        link = link.partition("#")[0]
    return key, hashlib.sha256(link.encode()).hexdigest() if link else ""


def _seen(db, event, article, ts):
    key, link = _identity(event["symbol"], article)
    return db.execute("""SELECT 1 FROM watch_news_checks WHERE symbol=? AND stamp>? AND
        ((level='unavailable' AND article=? AND checked>?) OR
         (level!='unavailable' AND (article=? OR key=? OR (link!='' AND link=?)))) LIMIT 1""",
        (event["symbol"], ts-86400, article["id"], ts-RETRY, article["id"], key, link)).fetchone()


def _candidates(db, event, feed, extra, ts):
    # Never revive stale feeds when an independent keyword search succeeds.
    fresh = {s["provider"] for s in feed["sources"] if s["state"] == "ok"}
    rows = list(extra)
    for group in feed["items"]:
        main = dict(group)
        editions = [main, *main.pop("related", [])]
        rows.extend(a for a in editions if a["provider"] in fresh)
    eligible = []
    for group in news_feed._group(rows):
        main = dict(group)
        editions = [main, *main.pop("related", [])]
        choices = [a for a in editions
                   if max(event["since"], ts-leads.NEWS_TTL) < a["time"] <= ts
                   and not _seen(db, event, a, ts)]
        if not choices:
            continue
        # Spend one call per edition group on its strongest matching
        # condition. A different issuer topic must not widen the prompt.
        rank, topic = max(((max(ai.score(t, a) for a in choices), t) for t in event["topics"]),
                          key=lambda pair: pair[0])
        if rank:
            eligible.append((rank, choices[0]["time"], topic, choices))
    return [item[2:] for item in sorted(eligible, key=lambda x: x[:2], reverse=True)]


def _reserve(event, article, level="reserved"):
    import research_store as store
    with store.transaction(True) as db:
        ts = int(time.time())
        if (not max(event["since"], ts-leads.NEWS_TTL) < article["time"] <= ts
                or not _room(db, ts) or not _current(db, event) or _seen(db, event, article, ts)):
            return None
        key, link = _identity(event["symbol"], article)
        return db.execute("""INSERT INTO watch_news_checks
            (watch,version,symbol,article,key,link,title,stamp,checked,level) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (event["id"], event["version"], event["symbol"], article["id"], key, link,
             leads._label(article["title"], 512), article["time"], ts, level)).lastrowid


def _finish(event, identity, level, reason):
    import research_store as store
    with store.transaction(True) as db:
        if not _current(db, event):
            level, reason = "cancelled", ""
        db.execute("UPDATE watch_news_checks SET level=?,reason=? WHERE rowid=? AND level='reserved'",
                   (level, reason, identity))


def _named(event, body):
    # An untagged keyword hit needs explicit confirmation of the issuer.
    name = text_key(event["name"])
    code = event["symbol"].partition(".")[0]
    return ((len(name) >= 2 and name in text_key(body)) or
            (code.isdigit() and re.search(r"(?<![0-9])" + code + r"(?![0-9])", body)))


def _scan(event, searches, stop):
    import research_store as store
    try:
        feed = news_feed.fetch(event["symbol"])
    except (OSError, RuntimeError, ValueError):
        feed = dict(items=[], sources=[])
    extra = searches.fetch(event)
    healthy = bool(extra or any(s["state"] == "ok" for s in feed["sources"]))
    with store.transaction() as db:
        candidates = _candidates(db, event, feed, extra, int(time.time()))

    # Keep reads and spending bounded even if one issuer dominates the feed.
    reads = calls = 0
    for topic, group in candidates:
        for article in group:
            if stop.is_set() or reads >= 6 or calls >= 2:
                return healthy
            with store.transaction() as db:
                if not _current(db, event) or not _room(db, int(time.time())):
                    return healthy
            reads += 1
            try:
                body, _ = news_article.read(article)
            except (news_article.ArticleError, OSError, ValueError, TypeError, KeyError):
                _reserve(event, article, "unavailable")
                continue
            if stop.is_set():
                return healthy
            attempt = _reserve(event, article)
            if attempt is None:
                break
            calls += 1
            try:
                level, reason = ai.classify(topic, article, body)
            except news_model.NewsModelError:
                _finish(event, attempt, "failed", "")
                raise  # A timeout may be billable. Stop the round without replay.
            if level == "high" and article.get("_query") and not _named(event, body):
                level = "medium"
            _finish(event, attempt, level, reason)
            break
    return healthy


def run_due(stop):
    """Called once per minute. No network or credential lookup for idle watches."""
    import research_store as store
    import research_watch
    if stop.is_set() or not _RUN.acquire(blocking=False):
        return True
    try:
        ts = int(time.time())
        with store.transaction(True) as db:
            db.execute("""DELETE FROM watch_news_checks WHERE checked<=?
                OR (level='unavailable' AND checked<=?)""", (ts-180*86400, ts-RETRY))
            if not _room(db, ts):
                return True
            active = research_watch.eligible(db, ts)
            if not active:
                return True
            if db.execute("SELECT 1 FROM watch_news_checks WHERE level='failed' AND checked>? LIMIT 1",
                          (ts-INTERVAL,)).fetchone():
                return False
            previous = {r["watch"]: r for r in db.execute("SELECT * FROM watch_news_polls")}
            watches = []
            for watch in active:
                last = previous.get(watch["id"])
                if (last and last["version"] == watch["version"] and last["since"] == watch["since"]
                        and last["checked"] > ts-INTERVAL):
                    continue
                watches.append((last["checked"] if last else 0, _event(watch, ts)))
        if not watches or stop.is_set():
            return True
        if not news_model.available():
            return False
        searches = search.Round(store, _current, stop)
        healthy = True
        for _, event in sorted(watches, key=lambda pair: pair[0])[:6]:
            if stop.is_set():
                break
            with store.transaction(True) as db:
                if not _claim(db, event, int(time.time())):
                    continue
            if not _scan(event, searches, stop):
                healthy = False
        return healthy
    except Exception:
        # Keep provider diagnostics, article bodies and credentials out of logs.
        return False
    finally:
        _RUN.release()
