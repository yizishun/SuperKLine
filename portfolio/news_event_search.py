"""Opt-in public keyword searches. Never persist provider credentials or bodies."""

import re
import time
import unicodedata

import news_finance_search

INTERVALS = {"futu": 1800, "longbridge": 3600}
SCHEMA = """
CREATE TABLE IF NOT EXISTS event_searches (
    event_id TEXT NOT NULL, symbol TEXT NOT NULL, provider TEXT NOT NULL,
    since INTEGER NOT NULL, checked INTEGER, state TEXT NOT NULL DEFAULT 'idle',
    hits INTEGER NOT NULL DEFAULT 0, cursor INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(event_id, symbol, provider),
    FOREIGN KEY(event_id,symbol) REFERENCES event_symbols(event_id,symbol) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS event_matches (
    event_id TEXT NOT NULL, symbol TEXT NOT NULL, id TEXT NOT NULL,
    phrase TEXT NOT NULL, link TEXT NOT NULL, headline TEXT NOT NULL, published INTEGER NOT NULL,
    PRIMARY KEY(event_id,symbol,id),
    FOREIGN KEY(event_id,symbol) REFERENCES event_symbols(event_id,symbol) ON DELETE CASCADE
);
PRAGMA user_version=2;
"""


def phrases(value):
    """Spaces join terms in one query. Commas, not spaces, separate queries."""
    queries = {}
    for part in re.split(r"[,、;\n]", unicodedata.normalize("NFKC", value)):
        query = " ".join(part.split())
        if not query:
            continue
        if (not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 &.+-]{2,32}", query)
                or not re.search(r"[\u3400-\u9fffA-Za-z]", query)
                or re.search(r"\d{8}|www\.|https?\b|\.(?:cn|com|net|org)\b", query, re.I)):
            raise ValueError("keywords")
        queries.setdefault(query.casefold(), query)
    if not 1 <= len(queries) <= 6:
        raise ValueError("keywords")
    return list(queries.values())


def configure(db, event_id, symbol, requested, keywords, changed, now):
    key = (event_id, symbol)
    previous = {row[0] for row in db.execute(
        "SELECT provider FROM event_searches WHERE event_id=? AND symbol=?", key)}
    if requested is None:
        requested = list(previous)
    if not isinstance(requested, list) or len(requested) > len(INTERVALS) or any(
            not isinstance(p, str) or p not in INTERVALS for p in requested):
        raise ValueError("sources")
    if requested:
        phrases(keywords)
    if changed or set(requested) != previous:
        for p in previous:
            if changed or p not in requested:
                db.execute("DELETE FROM event_searches WHERE event_id=? AND symbol=? AND provider=?", (*key, p))
        db.executemany("INSERT OR IGNORE INTO event_searches(event_id,symbol,provider,since) VALUES(?,?,?,?)",
                       [(*key, p, now) for p in requested])
        db.execute("UPDATE tracking SET next_run=? WHERE enabled", (now,))


def sources(db, event_id, symbol):
    rows = db.execute("SELECT provider,checked,state,hits FROM event_searches WHERE event_id=? AND symbol=?",
                      (event_id, symbol))
    return [dict(r) for r in rows]


class Round:
    """One poll shares identical requests between events. Only this poll retains results."""

    def __init__(self, store, current, stop):
        self.store, self.current, self.stop = store, current, stop
        self.cache, self.blocked = {}, {}

    def _lookup(self, provider, query):
        key = (provider, query.casefold())
        if key in self.cache:
            return self.cache[key]
        if provider in self.blocked:
            return self.blocked[provider], []
        state, rows = news_finance_search.search(provider, query, int(time.time()))
        if state in ("limited", "expired", "forbidden", "missing"):
            self.blocked[provider] = state
        self.cache[key] = state, rows
        return state, rows

    def fetch(self, event):
        params = event["id"], event["symbol"]
        with self.store.transaction() as db:
            plans = db.execute("SELECT * FROM event_searches WHERE event_id=? AND symbol=?", params).fetchall()
        if not plans:
            return []
        terms = phrases(event["keywords"])
        found = {}
        for plan in plans:
            p = plan["provider"]
            now = int(time.time())
            last = plan["checked"]
            if last and plan["state"] not in ("missing", "expired") and now-last < INTERVALS[p]:
                continue
            start = plan["cursor"] % len(terms)
            batch = terms[start:] + terms[:start]
            status, hits, advanced = "ok", set(), 0
            for query in batch:
                with self.store.transaction() as db:
                    if self.stop.is_set() or not self.current(db, event):
                        return []
                state, rows = self._lookup(p, query)
                if state != "ok":
                    status = state
                    break
                advanced += 1
                for row in rows:
                    if max(plan["since"], event["since"]) < row["time"] <= now:
                        hits.add(row["id"])
                        found.setdefault(row["id"], dict(row, _query=query))
            with self.store.transaction(write=True) as db:
                if not self.current(db, event):
                    return []
                db.execute("""UPDATE event_searches SET checked=?,state=?,hits=?,cursor=?
                               WHERE event_id=? AND symbol=? AND provider=?""",
                           (now, status, len(hits), (start+advanced) % len(terms), *params, p))
        return list(found.values())


def preview(requested, keywords):
    """Try a draft without mutating watches, downloading articles or invoking AI."""
    from concurrent.futures import ThreadPoolExecutor
    import news_feed
    if (not isinstance(requested, list) or not 1 <= len(requested) <= len(INTERVALS)
            or not all(isinstance(p, str) and p in INTERVALS for p in requested)):
        raise ValueError("sources")
    queries = phrases(keywords)
    now = int(time.time())

    def probe(provider):
        found = {}
        for query in queries:
            state, items = news_finance_search.search(provider, query, now)
            if state != "ok":
                break
            for item in items:
                if now-7*86400 < item["time"] <= now:
                    # Do not return provider metadata, links, markup or full text to the chart.
                    found.setdefault(item["id"], dict(id=item["id"], time=item["time"], title=item["title"],
                                                      provider=provider, query=query, url=item["url"]))
        return dict(provider=provider, state=state, hits=len(found)), list(found.values())

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(probe, dict.fromkeys(requested)))
    groups = news_feed._group([r for _, rows in results for r in rows])
    return dict(ok=True, sources=[s for s, _ in results], count=len(groups),
                items=[{k: row[k] for k in ("provider", "title", "time", "query")} for row in groups[:5]])
