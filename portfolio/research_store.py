"""Private research queue, evidence, reports and accounting for the panel."""

import json
import sqlite3
import statistics
import time
import uuid
from contextlib import closing, contextmanager

import holdings
from scan_feeds import market_for
from tools.fetch import _canonical_market_symbol

MAX_CODEX = 6
MAX_SCREEN = 2
DEFAULTS = dict(enabled=False, limit=30, reserve=6, screen=True, screenLimit=20,
                focusLimit=None, exploreLimit=None, codexConcurrency=3, screenConcurrency=2)
OPEN = ("screening", "queued")
SCREEN_BATCH = 12
SCREEN_INTERVAL = 300
SCREEN_FAST = 5
SCREEN_WAIT = 60
SCREEN_QUEUE = 20
REPLACED = "候选池优先级较低，已淘汰"
# A ten-point move already gets full price weight. Every four minutes of
# waiting adds one point, capped so a stronger new lead can still get in.
POOL_ORDER = """CASE WHEN priority='P2' AND expires<=? THEN expires END ASC NULLS LAST,
                CASE WHEN priority='P2' THEN min(score,10.0)+min(2.5,max(0,?-created)/240.0) END DESC"""
EXPIRED = "线索已过期"
TOO_LATE = "剩余时间不足，未启动研究"
TIME_BUFFER = 10
BUDGET = "普通研究额度已用完"
EXHAUSTED = "今日研究额度已用完"
FOCUS_LIMIT = "重点研究额度已用完"
EXPLORE_LIMIT = "全市场探索额度已用完"
EXPLORE_MORNING = "上午探索及机动额度已用完，13:00 开放下午额度"
SCREEN_MORNING = "上午初筛及机动额度已用完，13:00 开放下午额度"
SCREEN_LIMIT = "今日筛选额度已用完"
UNSELECTED = "DeepSeek 未选中"
SCREEN_OFF = "全市场筛选已关闭"
DISABLED = "自动研究已关闭"
SCHEMA = """
CREATE TABLE IF NOT EXISTS control (
 id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER DEFAULT 0, settings TEXT,
 market_since INTEGER DEFAULT 0, news_since INTEGER DEFAULT 0,
 next_screen INTEGER DEFAULT 0, backoff INTEGER DEFAULT 0, last_clean INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS jobs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, name TEXT, market TEXT,
 priority TEXT, kind TEXT, status TEXT, reason TEXT, message TEXT DEFAULT '',
 created INTEGER, ready INTEGER, started INTEGER DEFAULT 0, finished INTEGER DEFAULT 0,
 expires INTEGER, score REAL, conclusion TEXT DEFAULT '', summary TEXT DEFAULT '', report TEXT);
CREATE INDEX IF NOT EXISTS pending ON jobs(status, priority, ready);
CREATE INDEX IF NOT EXISTS recent ON jobs(symbol, created DESC);
CREATE INDEX IF NOT EXISTS calls ON jobs(started);
CREATE INDEX IF NOT EXISTS outcomes ON jobs(finished);
CREATE TABLE IF NOT EXISTS evidence (
 key TEXT PRIMARY KEY, job INTEGER REFERENCES jobs(id) ON DELETE CASCADE,
 kind TEXT, arrived INTEGER, merged INTEGER, data TEXT);
CREATE INDEX IF NOT EXISTS by_job ON evidence(job);
CREATE INDEX IF NOT EXISTS by_time ON evidence(arrived);
CREATE TABLE IF NOT EXISTS batches (
 id INTEGER PRIMARY KEY, started INTEGER, state TEXT, selected INTEGER DEFAULT 0, rejected INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS screening_jobs (
 job INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
 batch INTEGER REFERENCES batches(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS paper_queue (
 job INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dispatch_pauses (
 lane TEXT PRIMARY KEY, until_ts INTEGER NOT NULL, reason TEXT NOT NULL);
PRAGMA user_version=2;
"""
FIELDS = ("id,symbol,name,market,priority,kind,status,reason,message,created,started,finished,"
          "expires,conclusion,summary")


class Conflict(Exception):
    pass


@contextmanager
def transaction(write=False):
    path = holdings.HOME / "research.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if db.execute("PRAGMA user_version").fetchone()[0] < 6:
            import research_schedule
            import research_watch
            import research_watch_news
            db.executescript("BEGIN IMMEDIATE;" + SCHEMA + research_watch.SCHEMA
                             + research_watch_news.SCHEMA + research_schedule.SCHEMA + "PRAGMA user_version=6;")
            # Preserve a previous service outage, but don't carry a single job's
            # five-minute timeout penalty into the new independent workers.
            db.execute("""INSERT OR IGNORE INTO dispatch_pauses
                SELECT 'all',backoff,'上次 Codex 调用异常' FROM control WHERE backoff>0
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE status='failed' AND finished=backoff-300
                                AND message LIKE '研究超过%')""")
            db.execute("UPDATE control SET backoff=0 WHERE backoff>0")
            db.execute("INSERT OR IGNORE INTO control(id,settings) VALUES(1,?)", (json.dumps(DEFAULTS),))
            db.execute("INSERT OR IGNORE INTO watch_control(id,settings) VALUES(1,?)",
                       (json.dumps(research_watch.DEFAULTS),))
            db.execute("INSERT OR IGNORE INTO schedule_control(id,settings) VALUES(1,?)",
                       (json.dumps(research_schedule.DEFAULTS),))
            db.commit()
        if db.execute("PRAGMA user_version").fetchone()[0] < 7:
            import research_watch
            db.execute("BEGIN IMMEDIATE")
            research_watch.upgrade(db)
            db.commit()
        if db.execute("PRAGMA user_version").fetchone()[0] < 8:
            db.executescript("""BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS position_state(
                    account TEXT,symbol TEXT,origin INTEGER,high REAL,flags TEXT,
                    PRIMARY KEY(account,symbol));
                CREATE TABLE IF NOT EXISTS review_slots(
                    slot TEXT,account TEXT,symbol TEXT,origin INTEGER,stamp INTEGER,job INTEGER DEFAULT 0,
                    status TEXT,PRIMARY KEY(slot,account,symbol,origin));
                CREATE INDEX IF NOT EXISTS by_slot_time ON review_slots(stamp);
                PRAGMA user_version=8; COMMIT;""")
        if db.execute("PRAGMA user_version").fetchone()[0] < 9:
            import research_recap
            db.executescript("BEGIN IMMEDIATE;" + research_recap.SCHEMA + "COMMIT;")
        if db.execute("PRAGMA user_version").fetchone()[0] < 10:
            import research_memory
            db.executescript("BEGIN IMMEDIATE;" + research_memory.SCHEMA)
            if not db.execute("SELECT 1 FROM strategy_memory LIMIT 1").fetchone():
                research_memory.upgrade(db)
            db.commit()
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def config(db):
    row = dict(db.execute("SELECT * FROM control").fetchone())
    row["settings"] = {**DEFAULTS, **json.loads(row["settings"])}
    # Concurrency edits conflict with stale forms but need not invalidate an
    # already-authorized report or its simulated-account checks.
    row["policyRevision"] = row["settings"].pop("_policyRevision", row["revision"])
    return row


def symbol(value):
    code = _canonical_market_symbol(value) if isinstance(value, str) and value.isascii() else ""
    if not market_for(code):
        raise ValueError("请使用带市场后缀的代码，如 600000.XSHG、00700.HK 或 AAPL.US。")
    return code


def day_start(now):
    return (now + 28800) // 86400 * 86400 - 28800


def limits(settings):
    # Missing caps come from old settings. Resolve without changing the stored
    # revision, usage or other switches when opening an upgraded panel.
    regular = settings["limit"] - settings["reserve"]
    focus, explore = settings.get("focusLimit"), settings.get("exploreLimit")
    return dict(focusLimit=regular if focus is None else focus,
                exploreLimit=max(1, regular // 2) if explore is None else explore)


def split(limit, used, now):
    """Protect the afternoon tranche until 13:00 Beijing time, then carry all unused calls."""
    # Round whole calls, leaving a one-call budget usable immediately.
    flexible = (limit * 10 + 50) // 100
    afternoon = (limit * 45 + 50) // 100
    morning = limit - afternoon - flexible
    release = day_start(now) + 13 * 3600
    unlocked = morning + flexible if now < release else limit
    return dict(limit=limit, used=used, morning=morning, afternoon=afternoon, flexible=flexible,
                unlocked=unlocked, available=max(0, unlocked-used), remaining=max(0, limit-used),
                releaseAt=release if now < release and afternoon and used < limit else 0)


def budget(db, settings, now, *, reserve_pending=False):
    start = day_start(now)
    calls, urgent, explored = db.execute("""SELECT count(*),count(*) FILTER (WHERE priority='P0'),
        count(*) FILTER (WHERE priority='P2') FROM jobs WHERE started>=? AND started<?""",
        (start, start+86400)).fetchone()
    if reserve_pending:
        # A worker has claimed a slot but Popen has not yet confirmed the
        # charge. Do not publish these as calls or drop other jobs for them.
        held = [row[0] for row in db.execute(
            "SELECT priority FROM jobs WHERE status='running' AND started=0")]
        calls += len(held)
        urgent += held.count("P0")
        explored += held.count("P2")
    remaining = max(0, settings["limit"] - calls)
    regular = min(remaining, max(0, settings["limit"] - settings["reserve"] - (calls - urgent)))
    caps = limits(settings)
    focus = calls - urgent - explored
    exploration = split(caps["exploreLimit"], explored, now)
    return dict(calls=calls, urgentCalls=urgent, normalCalls=calls-urgent, remaining=remaining,
                normalRemaining=regular, focusCalls=focus, focusRemaining=min(regular, max(0, caps["focusLimit"]-focus)),
                explore=exploration, exploreRemaining=min(regular, exploration["available"]))


def no_budget(counts, priority):
    if not counts["remaining"]:
        return EXHAUSTED
    if priority != "P0" and not counts["normalRemaining"]:
        return BUDGET
    if priority == "P1" and not counts["focusRemaining"]:
        return FOCUS_LIMIT
    if priority == "P2" and not counts["exploreRemaining"]:
        return EXPLORE_MORNING if counts["explore"]["releaseAt"] else EXPLORE_LIMIT
    return ""


def screen_budget(settings, used, now):
    result = split(settings["screenLimit"], used, now)
    result["reason"] = "" if result["available"] else SCREEN_MORNING if result["releaseAt"] else SCREEN_LIMIT
    return result


def estimated_seconds(db, now):
    """Recent wall time of completed single-symbol studies, without queueing or preflight."""
    samples = [row[0] for row in db.execute(
        """SELECT finished-started FROM jobs WHERE status='done' AND symbol<>'' AND started>0
           AND finished BETWEEN ? AND ? AND finished-started BETWEEN 1 AND 240
           ORDER BY finished DESC,id DESC LIMIT 30""", (now - 14*86400, now))]
    return max(60, min(240, round(statistics.median(samples)))) if len(samples) >= 5 else 120


def drop(db, now, reason, where, args=()):
    db.execute("""UPDATE jobs SET status='dropped',finished=?,message=?
        WHERE status IN ('screening','queued') AND """ + where, (now, reason, *args))


def change(db, body, now):
    if not isinstance(body, dict):
        raise ValueError()
    state = config(db)
    if set(body) == {"op","symbol"} and body["op"] == "run":
        code = symbol(body["symbol"])
        if not state["settings"]["enabled"]:
            raise ValueError("请先开启自动研究并保存。")
        active = db.execute("""SELECT id FROM jobs WHERE symbol=? AND status='running'""", (code,)).fetchone()
        if active:
            return active[0]
        reason = no_budget(budget(db, state["settings"], now), "P1")
        if reason:
            raise ValueError(reason)
        lead = dict(key="manual-" + uuid.uuid4().hex, kind="manual", market=market_for(code), symbol=code,
                    name=code, source="手动研究", title="手动发起研究", stamp=now, detected=now, expires=now+1800)
        return enqueue(db, lead, "P1", now)
    s = body.get("settings")
    # An already open pre-upgrade client cannot silently reset custom caps.
    caps = ("focusLimit", "exploreLimit")
    if isinstance(s, dict) and not s.keys() & set(caps):
        s = dict(s, **{key: state["settings"][key] for key in caps})
    if isinstance(s, dict):
        s = dict(s)
        for key, maximum in (("codexConcurrency", MAX_CODEX), ("screenConcurrency", MAX_SCREEN)):
            s.setdefault(key, state["settings"][key])
            if type(s[key]) is not int or not 1 <= s[key] <= maximum:
                raise ValueError(f"并发数须为 1 至 {maximum} 的整数。")
    if (set(body) != {"op","settings","revision"} or body["op"] != "settings"
            or type(body["revision"]) is not int or not isinstance(s, dict) or s.keys() != DEFAULTS.keys()
            or any(type(s[k]) is not bool for k in ("enabled", "screen"))
            or any(type(s[k]) is not int for k in ("limit", "reserve", "screenLimit"))
            or not (1 <= s["limit"] <= 200 and 0 <= s["reserve"] < s["limit"] and 1 <= s["screenLimit"] <= 200)):
        raise ValueError("请检查每日上限和紧急预留次数。")
    if any(s[k] is not None and (type(s[k]) is not int or not 0 <= s[k] <= s["limit"] - s["reserve"])
           for k in caps):
        raise ValueError("重点和探索上限须为非负整数，且各自不能超过扣除紧急预留后的普通额度。")
    if body["revision"] != state["revision"]:
        raise Conflict()
    if state["settings"] == s:
        return 0
    def policy(settings):
        return {k:v for k,v in dict(settings, **limits(settings)).items()
                if k not in ("codexConcurrency", "screenConcurrency")}
    if policy(state["settings"]) == policy(s):
        s["_policyRevision"] = state["policyRevision"]
    db.execute("UPDATE control SET settings=?,revision=revision+1", (json.dumps(s),))
    if state["settings"]["enabled"] != s["enabled"]:
        # No retroactive dispatch of signals from before opt-in or while paused.
        db.execute("UPDATE control SET market_since=?,news_since=?,next_screen=0", (now, now))
        db.execute("DELETE FROM dispatch_pauses")
    if not s["enabled"]:
        drop(db,now,DISABLED,"1")
    elif not s["screen"]:
        drop(db,now,SCREEN_OFF,"priority='P2'")
    return 0


def evidence(db, identity):
    return [json.loads(row[0]) for row in db.execute(
        "SELECT data FROM evidence WHERE job=? ORDER BY arrived,rowid", (identity,))]


def enqueue(db, lead, priority, now):
    """Idempotent across polls. Merge pending work, keep material new evidence after dispatch."""
    if db.execute("SELECT 1 FROM evidence WHERE key=?", (lead["key"],)).fetchone():
        return 0
    code, kind = lead["symbol"], lead["kind"]
    assert market_for(code) == lead["market"]
    score = abs(lead.get("change", 0))
    ready = now + (15 if priority == "P1" and kind != "manual" else 0)
    status = "screening" if priority == "P2" else "queued"
    row = db.execute("""SELECT * FROM jobs WHERE symbol=? AND status IN ('queued','screening')
                         AND expires>? ORDER BY id DESC LIMIT 1""", (code,now)).fetchone()
    if row:
        identity = row["id"]
        mixed = kind if kind == row["kind"] else "mixed"
        stronger = priority < row["priority"]
        db.execute("""UPDATE jobs SET priority=min(priority,?),status=?,ready=min(ready,?),kind=?,
            expires=max(expires,?),score=max(score,?),reason=? WHERE id=?""",
            (priority, status if stronger else row["status"], ready, mixed, lead["expires"], score,
             lead["title"] if stronger else row["reason"], identity))
    else:
        # Rapid overlapping price rules share one study. An adverse escalation
        # or a new article always warrants its own check after dispatch.
        if kind == "market":
            row = db.execute("""SELECT id FROM jobs WHERE symbol=? AND status IN ('running','done')
                AND started>=? AND priority<=? AND kind IN ('market','mixed')
                ORDER BY id DESC LIMIT 1""", (code, now-900, priority)).fetchone()
        if row:
            identity = row["id"]
        else:
            identity = db.execute("""INSERT INTO jobs(symbol,name,market,priority,kind,status,reason,
                created,ready,expires,score) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (code,lead["name"],lead["market"],priority,kind,status,lead["title"],now,ready,
                 lead["expires"],score)).lastrowid
    data = json.dumps(dict(lead,tier=priority),ensure_ascii=False)
    db.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?)",
               (lead["key"],identity,kind,now,int(row is not None),data))
    return identity


def recover(db, now):
    # Never run a possibly billed job twice after a service restart.
    db.execute("""UPDATE jobs SET status='failed',finished=?,message='服务重启中断，未重复提交'
                  WHERE status='running'""", (now,))
    drop(db,now,"筛选中断，未重复提交",
         "status='screening' AND id IN (SELECT job FROM screening_jobs)")
    db.execute("DELETE FROM screening_jobs")
    db.execute("UPDATE batches SET state='failed' WHERE state='running'")
    db.execute("DELETE FROM dispatch_pauses WHERE until_ts<=?", (now,))
    drop(db, now, EXPIRED, "expires<=?", (now,))


def rebalance(db, now, urgent_until):
    """Only compete for unclaimed exploration slots. Never evict P0/P1 or a running study."""
    drop(db, now, EXPIRED, "priority='P2' AND expires<=?", (now,))
    drop(db, now, REPLACED, """id IN (
        SELECT id FROM jobs WHERE priority='P2' AND status='queued'
        ORDER BY """ + POOL_ORDER + ",created,id LIMIT -1 OFFSET ?)", (urgent_until, now, SCREEN_QUEUE))


def screen_pace(db, now):
    """Re-evaluate new arrivals during cooldown, including after a restart."""
    count, oldest, pending = db.execute("""SELECT
        count(*) FILTER(WHERE status='screening' AND batch IS NULL),
        min(created) FILTER(WHERE status='screening' AND batch IS NULL),
        count(*) FILTER(WHERE priority='P2' AND status='queued')
        FROM jobs LEFT JOIN screening_jobs ON jobs.id=screening_jobs.job
        WHERE status IN ('screening','queued') AND expires>?""", (now,)).fetchone()
    waited = max(0, now - oldest) if count else 0
    inflight, failures = db.execute("""SELECT count(*) FILTER(WHERE state='running'),
        count(*) FILTER(WHERE state='failed' AND started>?) FROM batches""",
        (now-SCREEN_INTERVAL,)).fetchone()
    interval = SCREEN_FAST if count >= SCREEN_BATCH * 2 else 10
    if failures or (count < SCREEN_BATCH and waited < SCREEN_WAIT):
        interval = SCREEN_INTERVAL
    return dict(waited=waited, interval=interval, pending=pending, capacity=SCREEN_QUEUE,
                full=pending >= SCREEN_QUEUE, inFlight=inflight, busy=bool(inflight))


def stats(db, settings, now):
    start = day_start(now)
    out = budget(db,settings,now)
    out.update(dict(db.execute("""SELECT
        count(*) FILTER(WHERE kind='market') signals, count(*) FILTER(WHERE kind='news') news,
        coalesce(sum(merged),0) merged FROM evidence WHERE arrived>=?""", (start,)).fetchone()))
    out.update(dict(db.execute("""SELECT count(*) FILTER(WHERE status='done') success,
        count(*) FILTER(WHERE status='failed') failed,
        count(*) FILTER(WHERE status='dropped') dropped,
        count(*) FILTER(WHERE status='dropped' AND message=?) expired,
        count(*) FILTER(WHERE conclusion='watch') watch,count(*) FILTER(WHERE conclusion='skip') skip,
        count(*) FILTER(WHERE conclusion='review') review FROM jobs WHERE finished>=?""",
                               (EXPIRED,start)).fetchone()))
    out.update(dict(db.execute("""SELECT count(*) FILTER(WHERE status='screening') screening,
        count(*) FILTER(WHERE status='queued') queued,
        count(*) FILTER(WHERE status='queued' AND priority='P0') queuedUrgent,
        count(*) FILTER(WHERE status='running' AND priority='P0') runningUrgent,
        count(*) FILTER(WHERE status='running') running FROM jobs WHERE status IN
        ('running','queued','screening')""").fetchone()))
    out["pauses"] = [dict(r) for r in db.execute("""SELECT lane,until_ts AS resumeAt,reason
        FROM dispatch_pauses WHERE until_ts>? ORDER BY lane""", (now,))]
    out.update(dict(db.execute("""SELECT count(*) screenCalls,coalesce(sum(selected),0) screenSelected,
        coalesce(sum(rejected),0) screenRejected,count(*) FILTER(WHERE state='failed') screenFailed
        FROM batches WHERE started>=? AND started<?""", (start,start+86400)).fetchone()))
    out["screen"] = screen_budget(settings, out["screenCalls"], now)
    out["screenPace"] = screen_pace(db, now)
    out["focusReason"] = no_budget(out, "P1")
    out["exploreReason"] = no_budget(out, "P2")
    out["dropReasons"] = [dict(row) for row in db.execute("""SELECT message reason,count(*) count
        FROM jobs WHERE status='dropped' AND finished>=? GROUP BY message ORDER BY count(*) DESC""",(start,))]
    out["poolReplaced"] = sum(row["count"] for row in out["dropReasons"] if row["reason"] == REPLACED)
    out["tooLate"] = sum(row["count"] for row in out["dropReasons"] if row["reason"] == TOO_LATE)
    out["estimatedSeconds"] = estimated_seconds(db, now)
    out["awaitingReopen"] = db.execute(
        "SELECT count(*) FROM paper_queue WHERE json_extract(payload,'$.resumeAt')>?", (now,)
    ).fetchone()[0]
    return out


def snapshot(now=None, *, code="", identity=0, selected=0, status="", kind=""):
    now = int(time.time()) if now is None else now
    with transaction() as db:
        if identity:
            row = db.execute("SELECT "+FIELDS+",report FROM jobs WHERE id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("未找到这条研究记录。")
            item = dict(row)
            report = json.loads(item.pop("report") or "null")
            leads = [{k:l[k] for k in ("kind","stamp","title","source","change","price","base","rule") if k in l}
                     for l in evidence(db,identity)]
            outcomes = [dict(r) for r in db.execute(
                "SELECT symbol,message FROM watch_log WHERE source=? ORDER BY id", (identity,))]
            return dict(now=now,item=item,report=report,leads=leads,outcomes=outcomes)
        state = config(db)
        settings = state["settings"]
        data = stats(db, settings, now)
        if status and status not in ("queued","screening","running","done","failed","dropped"):
            raise ValueError("不支持的任务状态。")
        if kind and kind not in ("manual","news","market","mixed","watch","scheduled","rotation","portfolio","position","planning","recap"):
            raise ValueError("不支持的触发来源。")
        filters = {k:v for k,v in (("symbol",symbol(code) if code else ""),("status",status),("kind",kind)) if v}
        where = " WHERE " + " AND ".join(k+"=?" for k in filters) if filters else ""
        args = tuple(filters.values())
        items = [dict(row) for row in db.execute("SELECT "+FIELDS+" FROM jobs"+where+
            """ ORDER BY (status='running') DESC,(status='queued') DESC,
                (status IN ('running','queued') AND priority='P0') DESC,id DESC LIMIT 100""",args)]
        status = ("已关闭" if not settings["enabled"] else "自动调用暂停" if any(
                  p["lane"]=="all" for p in data["pauses"]) else "部分调用暂停" if data["pauses"]
                  else "今日上限已达" if not data["remaining"] else "正在研究" if data["running"] else "已开启")
        return dict(now=now,revision=state["revision"],settings=dict(settings, **limits(settings)),stats=data,status=status,error="",
                    items=items,selectedId=selected)


def has_job(identity, code):
    if not identity or not identity.isdecimal() or len(identity) > 18:
        return False
    with transaction() as db:
        return bool(db.execute("SELECT 1 FROM jobs WHERE id=? AND symbol=?", (identity, code)).fetchone())


def overview():
    with transaction() as db:
        settings = config(db)["settings"]
        totals = stats(db, settings, int(time.time()))
        recent = db.execute("SELECT id,symbol,status,name,kind FROM jobs WHERE status IN ('running','done','queued') "
                            "ORDER BY (status='running') DESC,(status='running' AND priority='P0') DESC,id DESC LIMIT 1").fetchone()
        return dict(enabled=settings["enabled"], limit=settings["limit"],recent=dict(recent) if recent else None,
                    **{k:totals[k] for k in ("calls","screening","queued","running","queuedUrgent",
                                             "runningUrgent","pauses","dropped","failed")})
