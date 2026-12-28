"""Local evidence for later comparisons. Never submit orders or touch live marks."""

import json
import time
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import market_indices
import paper_market as market
import research_calendar as calendar
from scan_store import ZONES

SCHEMA = """
CREATE TABLE IF NOT EXISTS study_cases (
 job INTEGER NOT NULL, symbol TEXT NOT NULL, stamp INTEGER NOT NULL, day TEXT NOT NULL,
 context TEXT NOT NULL, PRIMARY KEY(job,symbol));
CREATE INDEX IF NOT EXISTS cases_by_day ON study_cases(day);
CREATE TABLE IF NOT EXISTS study_books (
 job INTEGER, symbol TEXT, minutes INTEGER, due INTEGER NOT NULL,
 status TEXT NOT NULL, captured INTEGER, quote_stamp INTEGER, book TEXT,
 PRIMARY KEY(job,symbol,minutes), FOREIGN KEY(job,symbol) REFERENCES study_cases);
CREATE INDEX IF NOT EXISTS books_pending ON study_books(status,due);
CREATE TABLE IF NOT EXISTS study_prices (
 symbol TEXT,day TEXT, source TEXT, captured INTEGER, details TEXT,
 PRIMARY KEY(symbol,day));
CREATE INDEX IF NOT EXISTS decision_time ON decisions(stamp);
PRAGMA user_version=6;
"""
INDEXES = [(c, n) for _, n, c in market_indices._INDICES[:7]]
ZONE = ZONES["CN"]


def close_at(day):
    return calendar.window("CN", day, "post", "15:00")


def sessions(start, end):
    while start <= end:
        if close_at(start)[1]:
            yield start.isoformat()
        start += timedelta(days=1)


def _save(db, job, code, delay, due, book, ts):
    if (
        book
        and book.get("symbol") == code
        and due <= book["stamp"] <= due + 30
        and ts <= due + 30
        and market.valid(book, ts)
    ):
        snapshot = {k: book[k] for k in ("last", "bids", "asks", "band", "halted") if k in book}
        db.execute(
            """UPDATE study_books SET status='sample',captured=?,quote_stamp=?,book=?
              WHERE job=? AND symbol=? AND minutes=? AND status='pending'""",
            (ts, book["stamp"], json.dumps(snapshot), job, code, delay),
        )


def register(db, job, code, stamp, context, ts, book=None):
    if not db.execute(
        "INSERT OR IGNORE INTO study_cases VALUES(?,?,?,?,?)",
        (job, code, stamp, market.day(stamp), json.dumps(context, ensure_ascii=False)),
    ).rowcount:
        return
    for delay in (0, 1, 5, 15):
        due = stamp + delay * 60
        try:
            status = ("pending" if ts <= due + 30 else "missing") if market.session(due)["live"] else "closed"
        except ValueError:
            status = "unknown"
        db.execute(
            "INSERT INTO study_books(job,symbol,minutes,due,status) VALUES(?,?,?,?,?)",
            (job, code, delay, due, status),
        )
        if not delay and status == "pending":
            _save(db, job, code, delay, due, book, ts)


def _context(job, leads):
    report = json.loads(job["report"] or "{}")
    context = {k: job[k] for k in ("kind", "market", "created", "started", "conclusion", "summary")}
    context.update(
        model=report.get("model"),
        effort=report.get("reasoningEffort"),
        triggers=[
            {k: r[k] for k in ("kind", "rule", "stamp", "price", "base", "change", "detected") if k in r}
            for r in leads
        ],
        plans=report.get("plans", []),
    )
    return context


def capture(db, job, leads, guard, books, ts):
    context = _context(job, leads)
    for code in {r["symbol"] for r in guard["decisions"] + guard["rejected"]}:
        register(db, job["id"], code, job["finished"], context, ts, books.get(code))


def backfill(db, ts):
    # Old decisions retain their original reference quotes. Do not reconstruct depth.
    for job, code, stamp in db.execute("SELECT job,symbol,min(stamp) FROM decisions GROUP BY job,symbol"):
        register(db, job, code, stamp, {"legacy": True}, ts)


def restore_context(ts):
    """Link pre-upgrade decisions only to surviving original jobs. Never rerun a model."""
    import paper_store as paper
    import research_store as research

    if not paper.path().is_file():
        return False
    with paper.transaction(ts, read_only=True) as db:
        rows = db.execute(
            """SELECT DISTINCT job,stamp FROM study_cases
            WHERE context=? LIMIT 100""",
            (json.dumps({"legacy": True}),),
        ).fetchall()
    if not rows:
        return False
    batch = []
    with research.transaction() as db:
        for job, stamp in rows:
            old = db.execute(
                "SELECT * FROM jobs WHERE id=? AND finished=? AND status='done'", (job, stamp)
            ).fetchone()
            extra = _context(old, research.evidence(db, job)) if old else dict(unavailable=True)
            batch.append((json.dumps(dict(legacy=True, **extra), ensure_ascii=False), job, stamp))
    with paper.transaction(ts) as db:
        db.executemany("UPDATE study_cases SET context=? WHERE job=? AND stamp=?", batch)
    return len(batch) == 100


def _book(code):
    try:
        return market.fetch(code)
    except (OSError, ValueError):
        return None


def sample(ts, clock=time.time):
    import paper_store as paper

    if not paper.path().is_file():
        return
    with paper.transaction(ts, read_only=True) as db:
        rows = db.execute(
            """SELECT * FROM study_books WHERE status='pending' AND due<=?
                         ORDER BY due LIMIT 80""",
            (ts,),
        ).fetchall()
    if not rows:
        return
    codes = list(dict.fromkeys(r["symbol"] for r in rows if r["due"] >= ts - 30))[:6]
    with ThreadPoolExecutor(max_workers=4) as pool:
        snapshots = dict(zip(codes, pool.map(_book, codes)))
    now = int(clock())
    with paper.transaction(now) as db:
        db.execute("UPDATE study_books SET status='missing' WHERE status='pending' AND due<?", (now - 30,))
        for r in rows:
            _save(db, r["job"], r["symbol"], r["minutes"], r["due"], snapshots.get(r["symbol"]), now)


@lru_cache(maxsize=256)
def history(code, bucket):
    now = datetime.fromtimestamp(bucket * 60 + 59, ZONE)
    if code in dict(INDEXES):
        bars, quote = market_indices._history(code, now)
        levels = {d.isoformat(): dict(close=v) for d, v in bars}
        if quote and quote[0].date() == now.date():
            levels[now.date().isoformat()] = dict(close=quote[1])
        return levels
    market.normalize(code)
    ticker = ("sh" if code.endswith(".XSHG") else "sz") + code[:6]
    data = market_indices._tencent(f"fqkline/get?param={ticker},day,,,80,", ticker)
    if data["qt"][ticker][2] != ticker[2:]:
        raise ValueError()
    result = {}
    for item in data["day"]:
        day = date.fromisoformat(item[0])
        if day > now.date() or len(item) < 5:
            raise ValueError()
        op, cl, hi, lo = map(market_indices._price, item[1:5])
        if lo <= min(op, cl) <= max(op, cl) <= hi:
            result[day.isoformat()] = dict(open=op, close=cl, high=hi, low=lo)
    return result


def fetch(codes, ts):
    def one(code):
        try:
            return history(code, ts // 60)
        except market_indices._ERRORS:
            return {}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(codes, pool.map(one, codes)))


def collect_close(ts, attempts=None):
    """Cache unadjusted daily paths through D+20. Idempotent after downtime."""
    import paper_store as paper

    if not paper.path().is_file():
        return False
    now = datetime.fromtimestamp(ts, ZONE)
    last = now.date() - timedelta(days=int(ts < close_at(now.date())[0] + 60))
    days = list(sessions(last - timedelta(days=80), last))
    if not days:
        return False
    needs = {}
    with paper.transaction(ts, read_only=True) as db:
        if not db.execute("SELECT 1 FROM study_cases LIMIT 1").fetchone():
            return False
        for symbol, day in db.execute(
            """SELECT DISTINCT symbol,day FROM study_cases WHERE day>=?
                             UNION SELECT o.symbol,o.day FROM orders o JOIN decisions d
                             ON d.order_id=o.id WHERE o.day>=?
                             UNION SELECT symbol,? FROM managed""",
            (days[0], days[0], days[-1]),
        ):
            path = [d for d in days if d >= day][:21]
            if path:
                needs.setdefault(symbol, set()).update(path)
        for code, _ in INDEXES:
            needs[code] = set(days)
        for code, day in db.execute("SELECT symbol,day FROM study_prices WHERE day>=?", (days[0],)):
            if code in needs:
                needs[code].discard(day)
    if attempts is None:
        attempts = {}
    pending = [s for s, missing in needs.items() if missing and attempts.get(s, 0) <= ts]
    if not pending:
        return False
    # A halted security or a missing bar must not cause continuous retries.
    batch = pending[:8]
    attempts.update({s: ts + 1800 for s in batch})
    results = fetch(batch, ts)
    with paper.transaction(ts) as db:
        db.executemany(
            """INSERT OR IGNORE INTO study_prices VALUES(?,?,'tencent-day',?,?)""",
            [
                (code, d, ts, json.dumps(data[d]))
                for code, data in results.items()
                for d in needs[code]
                if d in data
            ],
        )
    return len(pending) > 8
