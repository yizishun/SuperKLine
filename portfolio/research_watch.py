"""Private AI observations. Only checked, completed research may propose new entries."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import time

import research_codex as codex
from research_leads import NEWS_TTL
import research_store as store
import research_watch_news as news
import scan_store

DEFAULTS = dict(enabled=True, capacity=30, related=2, days=7, maxDays=30, cooldown=120,
                blockDays=30, news=True, newsLimit=20, immediate=True)
_BOUNDS = dict(capacity=(1, 100), related=(0, 2), days=(1, 60), maxDays=(1, 60),
               cooldown=(1, 1440), blockDays=(1, 365), newsLimit=(1, 200))
SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_control(
 id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER DEFAULT 0, settings TEXT,
 since INTEGER DEFAULT 0, news_since INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS watches(
 id INTEGER PRIMARY KEY AUTOINCREMENT, version INTEGER DEFAULT 1,
 symbol TEXT NOT NULL, name TEXT, market TEXT, status TEXT, reason TEXT,
 sourceId INTEGER, sourceSymbol TEXT, created INTEGER, updated INTEGER, since INTEGER, until INTEGER,
 lastTrigger INTEGER DEFAULT 0, lastJob INTEGER DEFAULT 0, blockUntil INTEGER DEFAULT 0,
 message TEXT DEFAULT '', conditions TEXT, runtime TEXT DEFAULT '{}');
CREATE UNIQUE INDEX IF NOT EXISTS watch_active ON watches(symbol) WHERE status IN ('active','paused');
CREATE INDEX IF NOT EXISTS watch_recent ON watches(symbol, updated DESC);
CREATE TABLE IF NOT EXISTS watch_log(
 id INTEGER PRIMARY KEY, symbol TEXT, action TEXT, stamp INTEGER, source INTEGER, message TEXT);
CREATE INDEX IF NOT EXISTS watch_log_time ON watch_log(stamp);
CREATE INDEX IF NOT EXISTS watch_log_source ON watch_log(source);
"""


def config(db):
    row = dict(db.execute("SELECT * FROM watch_control").fetchone())
    row["settings"] = json.loads(row["settings"])
    return row


def deadline(market, ts, days, *, morning=False):
    """Nth subsequent local weekday. Use wall time, including across US DST."""
    day = datetime.fromtimestamp(ts, scan_store.ZONES[market]).replace(hour=0, minute=0, second=0, microsecond=0)
    while days > 0:
        day += timedelta(days=1)
        if day.weekday() < 5:
            days -= 1
    return int((day + timedelta(minutes=600 if morning else scan_store.HOURS[market][-1][1])).timestamp())


def label(c):
    kind, value = c["kind"], c["value"]
    return {
        "price_above": f"价格 ≥ {value:g}", "price_below": f"价格 ≤ {value:g}",
        "price_range": f"价格进入 {value:g} – {c['upper']:g}",
        "rise": f"较观察基准上涨 {value:g}%", "fall": f"较观察基准下跌 {value:g}%",
        "volume": f"当日成交量 ≥ 前 5 日均量的 {value:g} 倍",
        "time": f"{value:g} 个交易日后复核", "news": "新进展 · " + c["text"],
        "risk": "反面证据 · " + c["text"],
    }[kind]


def _log(db, symbol, action, ts, message, source=0):
    db.execute("INSERT INTO watch_log(symbol,action,stamp,source,message) VALUES(?,?,?,?,?)",
               (symbol, action, ts, source, message))


def _retire(db, row, action, ts, message, source=0, block=0):
    db.execute("""UPDATE watches SET status=?,version=version+1,updated=?,message=?,blockUntil=?
                  WHERE id=?""", (action, ts, message, block, row["id"]))
    _log(db, row["symbol"], action, ts, message, source)


def expire(db, ts):
    for row in db.execute("""SELECT * FROM watches WHERE status IN ('active','paused')
                             AND until<=?""", (ts,)).fetchall():
        _retire(db, row, "expired", row["until"], "观察期已结束")


def clean(db, ts):
    expire(db, ts)
    db.execute("DELETE FROM watch_log WHERE stamp<?", (ts-180*86400,))
    db.execute("""DELETE FROM watches WHERE status NOT IN ('active','paused')
                  AND blockUntil<=? AND updated<?""", (ts, ts-180*86400))


def _count(db):
    return db.execute("SELECT count(*) FROM watches WHERE status IN ('active','paused')").fetchone()[0]


def _parse(row):
    w = dict(row)
    for key in ("conditions", "runtime"):
        w[key] = json.loads(w[key])
    return w


def active(db, ts, *, articles=False):
    state, parent = config(db), store.config(db)
    s = state["settings"]
    if not parent["settings"]["enabled"] or not s["enabled"] or (articles and not s["news"]):
        return []
    rows = db.execute("SELECT * FROM watches WHERE status='active' AND until>? ORDER BY id", (ts,)).fetchall()
    if not rows:
        return []
    scope = scan_store.market_scope()
    result = []
    for row in rows:
        if row["market"] not in scope:
            continue
        w = _parse(row)
        w["since"] = max(w["since"], state["since"], parent["news_since"], scope[w["market"]])
        if articles:
            w["conditions"] = [c for c in w["conditions"] if c["kind"] in ("news", "risk")]
            if not w["conditions"]:
                continue
            w["since"] = max(w["since"], state["news_since"])
        result.append(w)
    return result


def eligible(db, ts):
    return active(db, ts, articles=True)


def change(db, body, ts):
    state = config(db)
    settings = state["settings"]
    expire(db, ts)
    if body.keys() == {"op", "revision", "settings"} and body["op"] == "watchSettings":
        s = body["settings"]
        if (type(body["revision"]) is not int or not isinstance(s, dict) or s.keys() != DEFAULTS.keys()
                or any(type(s[k]) is not bool for k in ("enabled", "news", "immediate"))
                or any(type(s[k]) is not int or not lo <= s[k] <= hi for k, (lo, hi) in _BOUNDS.items())
                or s["days"] > s["maxDays"]):
            raise ValueError("请检查观察数量、期限、冷却时间和每日新闻上限。")
        if state["revision"] != body["revision"]:
            raise store.Conflict()
        if s == settings:
            return
        if s["capacity"] < _count(db):
            raise ValueError("观察上限不能低于当前名单数量，请先移除部分标的。")
        db.execute("""UPDATE watch_control SET revision=revision+1,settings=?,since=?,news_since=?""",
                   (json.dumps(s), ts if s["enabled"] != settings["enabled"] else state["since"],
                    ts if s["news"] != settings["news"] else state["news_since"]))
    elif (body.keys() == {"op", "id", "version", "action"} and body["op"] == "watchAction"
          and all(type(body[k]) is int and 0 < body[k] < 2**63 for k in ("id", "version"))):
        row = db.execute("SELECT * FROM watches WHERE id=? AND version=?",
                         (body["id"], body["version"])).fetchone()
        if not row or row["status"] not in ("active", "paused"):
            raise store.Conflict()
        action = body["action"]
        if action == "remove":
            _retire(db, row, "removed", ts, "已手动移除", block=ts+86400*settings["blockDays"])
        elif (row["status"], action) in (("active", "pause"), ("paused", "resume")):
            db.execute("""UPDATE watches SET status=?,version=version+1,since=?,runtime='{}',
                          message=? WHERE id=?""", ("active" if action == "resume" else "paused", ts,
                                                   "已恢复观察" if action == "resume" else "已暂停", row["id"]))
        else:
            raise ValueError("当前无法执行此操作。")
    else:
        raise ValueError("请检查观察设置。")
    prune(db, ts)


def snapshot(ts=None):
    ts = int(time.time()) if ts is None else ts
    with store.transaction() as db:
        state = config(db)
        parent = store.config(db)["settings"]
        start = store.day_start(ts)
        stats = dict.fromkeys(("added", "triggered", "stopped", "expired", "removed"), 0)
        for key, n in db.execute("SELECT action,count(*) FROM watch_log WHERE stamp>=? GROUP BY action", (start,)):
            if key in stats:
                stats[key] = n
        stats.update(active=_count(db), newsCalls=news.stats(db, ts),
                     normalRemaining=store.budget(db, parent, ts)["normalRemaining"])
        items = []
        for row in db.execute("""SELECT w.*,j.status AS jobStatus,j.message AS jobMessage
                                 FROM watches w LEFT JOIN jobs j ON w.lastJob=j.id
                                 ORDER BY (w.status IN ('active','paused')) DESC,
                                 max(w.updated,w.lastTrigger) DESC,w.id DESC LIMIT 200"""):
            w = _parse(row)
            status, message = w.pop("jobStatus"), w.pop("jobMessage")
            if not status:
                w["lastJob"] = 0
            if w["message"].startswith("已提交研究") and status not in ("queued", "screening"):
                w["message"] = {"running":"正在研究", "done":"复核已完成", "dropped":"复核已放弃",
                                "failed":"复核失败"}.get(status, "复核记录已清理")
                if message:
                    w["message"] += " · " + message
            w["latestNews"] = news.latest(db, w)
            base = w.pop("runtime").get("base")
            for c in w["conditions"]:
                c["label"] = label(c)
                if c["kind"] in ("rise", "fall"):
                    c["label"] += f"（{base:g}）" if base else "（等待首笔报价）"
            items.append(w)
    with scan_store.transaction() as conn:
        monitor = scan_store.config(conn)[1]
    return dict(now=ts, revision=state["revision"], settings=state["settings"],
                researchEnabled=parent["enabled"], monitorEnabled=monitor["enabled"],
                markets=[k for k,v in monitor["markets"].items() if v], stats=stats, items=items)


@dataclass(frozen=True)
class Guard:
    revision: int
    parent_revision: int
    symbol: str
    scope: dict
    current: tuple | None


def prepare(db, task, ts):
    """Carry public context only. A child job cannot start another chain of immediate studies."""
    state = config(db)
    s = state["settings"]
    scope = scan_store.market_scope()
    code = task["symbol"]
    if not s["enabled"] or task["market"] not in scope:
        return None
    w = next((w for w in active(db, ts) if w["symbol"] == code), None)
    if w:
        task["observation"] = {k:w[k] for k in ("symbol","reason","sourceSymbol","conditions","until")}
    child = any(x.get("trigger") == "immediate" for x in task["leads"])
    markets = [task["market"]] if "schedule" in task else list(scope)
    task["watchLimits"] = dict(markets=markets, related=0 if child else s["related"],
                               days=s["days"], maxDays=s["maxDays"], news=s["news"],
                               immediate=s["immediate"] and not child)
    return Guard(state["revision"], store.config(db)["revision"], code, scope,
                 (w["id"], w["version"]) if w else None)


def queue(db, w, ts, trigger, key, title, *, stamp=None, **facts):
    """Book one follow-up through the normal Codex queue, never through the emergency reserve."""
    s = config(db)["settings"]
    if w["lastTrigger"] and ts-w["lastTrigger"] < s["cooldown"]*60:
        return 0
    if db.execute("SELECT 1 FROM jobs WHERE symbol=? AND status='running'", (w["symbol"],)).fetchone():
        return 0
    expiry = min(w["until"], ts+1800)
    if trigger == "news":
        expiry = min(expiry, stamp+NEWS_TTL)
    elif trigger == "price":
        expiry = min(expiry, stamp+scan_store.TTL)
    if expiry <= ts:
        return 0
    lead = dict(key=key, kind="watch", symbol=w["symbol"], name=w["name"], market=w["market"],
                watch=w["id"], version=w["version"], trigger=trigger, stamp=stamp or ts,
                detected=ts, expires=expiry, title=title, source="AI 观察", **facts)
    identity = store.enqueue(db, lead, "P1", ts)
    if identity:
        db.execute("UPDATE watches SET lastTrigger=?,lastJob=?,message=? WHERE id=?",
                   (ts, identity, "已提交研究 · " + title, w["id"]))
        _log(db, w["symbol"], "triggered", ts, title)
    return identity


def _plan(db, plan, main, source, ts, state, guard, limits):
    code, action = plan["symbol"], plan["action"]
    market = store.market_for(code)
    s = state["settings"]
    scope = scan_store.market_scope()
    if not market or market not in scope or scope[market] != guard.scope.get(market):
        return "该市场未启用或设置已变化"
    prior = db.execute("SELECT * FROM watches WHERE symbol=? ORDER BY id DESC LIMIT 1", (code,)).fetchone()
    row = prior if prior and prior["status"] in ("active", "paused") else None
    if prior and prior["blockUntil"] > ts:
        return "手动移除保护期内，未重新加入"
    if row and row["status"] == "paused":
        return "已手动暂停，保留原设置"
    if main and guard.current != ((row["id"],row["version"]) if row else None):
        return "观察状态已变化，未覆盖"
    if not main and row:
        return "已在观察名单，保留原条件"
    if action == "stop":
        if not main or not row:
            return "未在观察中"
        _retire(db, row, "stopped", ts, "Codex 结束观察 · " + plan["reason"], source)
        return None
    if not row and _count(db) >= s["capacity"]:
        return "观察名单已满"
    duration = min(plan["days"] or s["days"], s["maxDays"])
    created = row["created"] if row else ts
    until = min(deadline(market, created, s["maxDays"]), deadline(market, ts, duration))
    conditions = []
    for c in plan["conditions"]:
        if c["kind"] in ("news","risk") and not s["news"]:
            continue
        if c["kind"] == "time" and deadline(market, ts, c["value"], morning=True) >= until:
            continue
        conditions.append(c)
    if not conditions or until <= ts:
        return "没有在有效期内可执行的条件"
    values = (plan["name"], plan["reason"], json.dumps(conditions, ensure_ascii=False), ts, ts, until)
    if row:
        db.execute("""UPDATE watches SET name=?,reason=?,conditions=?,updated=?,since=?,until=?,
                      version=version+1,runtime='{}',message='已更新观察条件',lastJob=? WHERE id=?""",
                   (*values, source, row["id"]))
        _log(db, code, "updated", ts, "已更新观察条件", source)
        return None
    identity = db.execute("""INSERT INTO watches(name,reason,conditions,updated,since,until,
        symbol,market,created,sourceId,sourceSymbol,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,'active')""",
                          (*values, code, market, ts, source, guard.symbol)).lastrowid
    message = "已加入 AI 观察"
    if action == "research" and limits["immediate"] and not main:
        w = dict(db.execute("SELECT * FROM watches WHERE id=?", (identity,)).fetchone())
        recent = db.execute("""SELECT 1 FROM jobs WHERE symbol=? AND
            (status='running' OR started>?)""", (code, ts-s["cooldown"]*60)).fetchone()
        if recent:
            message += "，近期已研究或正在研究"
        elif not store.budget(db, store.config(db)["settings"], ts)["normalRemaining"]:
            message += "，普通额度不足"
        elif queue(db, w, ts, "immediate", f"peer:{identity}", "关联股初研 · " + plan["reason"]):
            message += "，已提交关联股初研"
    _log(db, code, "added", ts, message, source)
    return None


def apply(db, task, source, report, ts, guard):
    """Recheck permissions after model I/O. Do not replace a user's intervening decision."""
    plans = report.get("plans")
    if not guard or not isinstance(plans, list) or not plans:
        return
    state = config(db)
    code, limits = task["symbol"], task["watchLimits"]
    scope = scan_store.market_scope()
    if (state["revision"] != guard.revision or store.config(db)["revision"] != guard.parent_revision
            or scope.get(task["market"]) != guard.scope.get(task["market"])):
        _log(db, code, "ignored", ts, "研究期间设置已变化，未改动观察名单", source)
        return
    expire(db, ts)
    seen = set()
    for raw in plans[:3]:
        try:
            plan = codex.validate_plan(raw)
        except codex.ResearchError:
            _log(db, code, "ignored", ts, "观察条件未通过校验", source)
            continue
        target = plan["symbol"]
        if store.market_for(target) not in limits["markets"]:
            _log(db, target, "ignored", ts, "不在本次研究范围内", source)
            continue
        main = target == code
        if (target in seen or (main and plan["action"] == "research")
                or (not main and (plan["action"] == "stop" or len(seen - {code}) >= limits["related"]))):
            continue
        seen.add(target)
        reason = _plan(db, plan, main, source, ts, state, guard, limits)
        if reason:
            _log(db, target, "ignored", ts, reason, source)
    prune(db, ts)


def allowed(db, lead, ts):
    if lead["kind"] != "watch":
        return True
    s = config(db)["settings"]
    if lead["trigger"] == "immediate" and not s["immediate"]:
        return False
    article = lead["trigger"] == "news"
    if lead["trigger"] == "price":
        with scan_store.transaction() as conn:
            if not scan_store.config(conn)[1]["enabled"]:
                return False
    return any(w["id"] == lead["watch"] and w["version"] == lead["version"]
               and w["symbol"] == lead["symbol"] and w["since"] <= lead["stamp"]
               for w in active(db, ts, articles=article))


def prune(db, ts):
    for row in db.execute("SELECT id FROM jobs WHERE status='queued' AND kind='watch'").fetchall():
        if not any(allowed(db, e, ts) for e in store.evidence(db, row["id"])):
            store.drop(db, ts, "观察已暂停或条件已变化", "id=?", (row["id"],))
