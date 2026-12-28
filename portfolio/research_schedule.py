"""One independent, time-bounded study per exchange, local date and phase."""
from datetime import datetime
import json
import re
import time

import research_recap
import research_calendar as calendar
import research_store as store
import scan_store

MARKETS = {"CN": "A 股", "HK": "港股", "US": "美股"}
PHASES = {"pre": "盘前", "noon": "午间", "post": "盘后"}
DEFAULTS = dict(enabled=True, phases=dict.fromkeys(PHASES, True), times={
    "CN": dict(pre="08:45", noon="12:00", post="15:30"),
    "HK": dict(pre="09:00", noon="12:15", post="16:30"),
    "US": dict(pre="09:00", noon="12:00", post="16:30"),
})
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_control(
 id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER DEFAULT 0,
 settings TEXT NOT NULL, changed TEXT DEFAULT '{}');
CREATE INDEX IF NOT EXISTS research_by_kind ON jobs(kind,id);
"""
CHANGED = "主动研究设置已变化"
MISSED = "已错过主动研究时段"


def config(db):
    row = dict(db.execute("SELECT * FROM schedule_control").fetchone())
    row["settings"] = json.loads(row["settings"])
    row["changed"] = json.loads(row["changed"])
    return row


def _valid(s):
    if (not isinstance(s, dict) or s.keys() != DEFAULTS.keys() or type(s["enabled"]) is not bool
            or not isinstance(s["phases"], dict) or s["phases"].keys() != PHASES.keys()
            or any(type(x) is not bool for x in s["phases"].values())
            or not isinstance(s["times"], dict) or s["times"].keys() != MARKETS.keys()):
        return False
    for market, values in s["times"].items():
        if not isinstance(values, dict) or values.keys() != PHASES.keys():
            return False
        for phase, wall in values.items():
            lo, hi = calendar.RANGES[market][phase]
            if not isinstance(wall, str) or not re.fullmatch(r"[0-9]{2}:[0-5][0-9]", wall) or not lo <= wall <= hi:
                return False
    return True


def change(db, body, ts):
    if (body.keys() != {"op","revision","settings"} or body["op"] != "scheduleSettings"
            or type(body["revision"]) is not int or not _valid(body["settings"])):
        raise ValueError("请核对主动研究的开关和各市场当地时间。")
    state = config(db)
    if body["revision"] != state["revision"]:
        raise store.Conflict()
    old, new = state["settings"], body["settings"]
    if old == new:
        return
    changes = state["changed"]
    for market in MARKETS:
        for phase in PHASES:
            if (old["enabled"] != new["enabled"] or old["phases"][phase] != new["phases"][phase]
                    or old["times"][market][phase] != new["times"][market][phase]):
                changes[market+phase] = [ts, state["revision"] + 1]
    db.execute("UPDATE schedule_control SET revision=revision+1,settings=?,changed=?",
               (json.dumps(new), json.dumps(changes)))
    for row in db.execute("SELECT id FROM jobs WHERE status='queued' AND kind='scheduled'").fetchall():
        lead, = store.evidence(db, row["id"])
        if _version(changes, lead["market"], lead["phase"]) != lead["version"]:
            store.drop(db, ts, CHANGED, "id=?", (row["id"],))


def _version(changes, market, phase):
    return changes.get(market+phase, [0,0])[1]


def _key(market, day, phase):
    return f"schedule:{market}:{day}:{phase}"


def _disabled(settings, parent, scope, market, phase):
    if not parent["settings"]["enabled"]:
        return store.DISABLED
    if not settings["enabled"]:
        return "主动研究已关闭"
    if market not in scope:
        return "该市场已关闭"
    if not settings["phases"][phase]:
        return "该时段已关闭"
    return ""


def _since(state, parent, scope, market, phase):
    return max(scope.get(market, 0), parent["news_since"],
               state["changed"].get(market+phase, [0,0])[0])


def permitted(db, lead, ts, *, finishing=False):
    """A previously sent request may finish, but a changed policy revokes follow-ups."""
    state, parent, scope = config(db), store.config(db), scan_store.market_scope()
    m, p = lead["market"], lead["phase"]
    return (not _disabled(state["settings"], parent, scope, m, p)
            and _version(state["changed"], m, p) == lead["version"]
            and _since(state, parent, scope, m, p) <= lead["stamp"] <= ts
            and (finishing or ts < lead["expires"]))


def _slot(db, ts, state, parent, scope, market, phase, *, preview):
    s = state["settings"]
    wall = s["times"][market][phase]
    day = datetime.fromtimestamp(ts, scan_store.ZONES[market]).date()
    key = _key(market, day, phase)
    at, end, closed = calendar.window(market, day, phase, wall)
    off = _disabled(s, parent, scope, market, phase)
    if not preview and (off or closed or not at <= ts < end):
        return None
    job = db.execute("""SELECT j.id,j.status,j.message,e.data FROM evidence e
                        JOIN jobs j ON j.id=e.job WHERE e.key=?""", (key,)).fetchone()
    if job:
        status, message = job["status"], job["message"]
        at = json.loads(job["data"])["stamp"]
    elif off:
        status, message = "off", off
    elif closed:
        status, message = "closed", closed
    elif at < _since(state, parent, scope, market, phase):
        status, message = "missed", "启用或改时前的时段不补跑"
    elif ts >= end:
        status, message = "missed", MISSED
    else:
        status, message = "pending", "等待调度" if ts >= at else "等待开始"
    if not preview:
        if status != "pending":
            return None
        return dict(key=key, kind="scheduled", market=market, phase=phase, day=day.isoformat(),
                    version=_version(state["changed"], market, phase), source="主动研究",
                    title=f"{MARKETS[market]} · {PHASES[phase]}研究", stamp=at, detected=ts, expires=end)
    next_at = 0
    if not off:
        next_at = at if status == "pending" else calendar.following(market, day, phase, wall)
    return dict(market=market, phase=phase, day=day.isoformat(), at=at, next=next_at, status=status,
                message=message, job=job["id"] if job else 0)


def poll(ts):
    """Claim once under BEGIN IMMEDIATE, including across restarts and concurrent panel workers."""
    queued = False
    with store.transaction(True) as db:
        state, parent = config(db), store.config(db)
        if not state["settings"]["enabled"] or not parent["settings"]["enabled"]:
            return False
        scope = scan_store.market_scope()
        for market in scope:
            for phase in PHASES:
                lead = _slot(db, ts, state, parent, scope, market, phase, preview=False)
                if not lead:
                    continue
                # A market report has no stock. Never run it through single-stock merging.
                identity = db.execute("""INSERT INTO jobs
                    (symbol,name,market,priority,kind,status,reason,created,ready,expires,score)
                    VALUES('',?,?,'P1','scheduled','queued',?,?,?,?,0)""",
                    (lead["title"], market, lead["title"], ts, ts, lead["expires"])).lastrowid
                db.execute("INSERT INTO evidence VALUES(?,?,'scheduled',?,0,?)",
                           (lead["key"], identity, ts, json.dumps(lead, ensure_ascii=False)))
                reason = store.no_budget(store.budget(db, parent["settings"], ts), "P1")
                if reason:
                    store.drop(db, ts, reason, "id=?", (identity,))
                else:
                    queued = True
    return queued


def snapshot(ts=None):
    ts = int(time.time()) if ts is None else ts
    with store.transaction() as db:
        state, parent, scope = config(db), store.config(db), scan_store.market_scope()
        slots = [_slot(db, ts, state, parent, scope, m, p, preview=True) for m in MARKETS for p in PHASES]
        items = [dict(r) for r in db.execute("SELECT "+store.FIELDS+" FROM jobs "
                                             "WHERE kind='scheduled' ORDER BY id DESC LIMIT 30")]
        start = store.day_start(ts)
        stats = dict(db.execute("""SELECT
            count(*) FILTER(WHERE started>=:start AND started<:end) calls,
            count(*) FILTER(WHERE finished>=:start AND finished<:end AND status='done') success,
            count(*) FILTER(WHERE finished>=:start AND finished<:end AND status='failed') failed,
            count(*) FILTER(WHERE finished>=:start AND finished<:end AND status='dropped') dropped
            FROM jobs WHERE kind='scheduled'""", dict(start=start,end=start+86400)).fetchone())
        stats["normalRemaining"] = store.budget(db, parent["settings"], ts)["focusRemaining"]
        unknown = [MARKETS[m] for m in scope if any(slot["market"] == m and slot["message"] == "请更新交易日历"
                                                   for slot in slots)]
        warning = "、".join(unknown)+"交易日历需更新，主动研究已暂停。" if unknown else ""
        return dict(now=ts,revision=state["revision"],settings=state["settings"],
                    researchEnabled=parent["settings"]["enabled"],markets=list(scope),
                    stats=stats,slots=slots,items=items,error=warning,recaps=research_recap.history(db))
