"""Bounded, independent ingestion, screening and Codex execution loops."""

import json
import threading
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict

import paper_auto
import paper_worker
import paper_validation
import paper_store
import research_memory
import paper_evidence
import research_recap
import research_brief
import research_hub
import research_codex as codex
import research_conditions as conditions
import research_leads as leads
import research_schedule as schedule
import research_positions as positions
import research_rotation as rotation
import research_store as store
import research_watch as watch
import research_watch_news as watch_news
import scan_feeds
import scan_priority
import scan_store

SCREEN_INTERVAL = store.SCREEN_INTERVAL
_OLDEST_SLOTS = 4
_EVENTS = {k: threading.Event() for k in ("ingest", "screen", "codex", "urgent", "paper",
                                           "watch", "watch_news", "schedule", "rotation", "samples", "paths")}
_ERRORS = set()
_CANCEL = threading.Event()
# Only preflight is serialized per lane. A slow quote must never block P0,
# and no network call or Codex process holds a research write transaction.
_PREFLIGHT = {"normal": threading.Lock(), "urgent": threading.Lock()}


def now():
    return int(time.time())


def wake(cancel=False):
    global _CANCEL
    if cancel:
        # A future dispatch must not clear the stop signal of a still running CLI.
        _CANCEL.set()
        _CANCEL = threading.Event()
    for event in _EVENTS.values():
        event.set()


def _permitted(item, scope):
    if item["kind"] == "manual":
        return True
    resumed = scope.get(item["market"])
    # News may be classified minutes after publication. Don't backfill a
    # disabled interval when a pending classification finishes after resume.
    at = item["stamp"] if item["kind"] == "news" else item["detected"]
    return resumed is not None and at >= resumed


def _prune_markets(db, ts):
    scope = scan_store.market_scope()
    for market in scan_store.ZONES:
        resumed = scope.get(market)
        if resumed == 0:
            continue
        # Manually requested research may share a job with automatic leads.
        # Keep that request and revalidate the individual leads at dispatch.
        store.drop(db, ts, "该市场已暂停自动盯盘",
                   """market=? AND (? IS NULL OR created<?) AND NOT EXISTS
                   (SELECT 1 FROM evidence WHERE job=jobs.id AND kind='manual')""",
                   (market, resumed, resumed))
    return scope


def markets_changed():
    with store.transaction(True) as db:
        _prune_markets(db, now())
    wake()


def _signals(since, ts):
    with scan_store.transaction() as db:
        if not scan_store.config(db)[1]["enabled"]:
            return []
        rows = db.execute("""SELECT * FROM signals WHERE stamp>=? AND detected BETWEEN ? AND ?
                              ORDER BY detected,id""", (since-max(scan_store.MAX_AGE.values()), since, ts))
        results = []
        for row in rows:
            data = dict(row)
            delta = data["change"]
            basis = "近 5 分钟" if data["rule"] == "move" else "较昨收"
            key = "price:{symbol}:{stamp}:{rule}".format(**data)
            results.append(dict(data, kind="market", key=key, title=f"{basis} {delta:+.2f}%"))
        return results


def ingest():
    ts = now()
    with store.transaction() as db:
        state = store.config(db)
    if not state["settings"]["enabled"]:
        return
    signals, news, held = [], [], set()
    try:
        signals = _signals(max(state["market_since"], ts-86400), ts)
        _ERRORS.discard("market")
    except Exception:
        _ERRORS.add("market")
    try:
        if any(item["priority"] for item in signals):
            held = {r["symbol"] for r in scan_priority.load_priority() if r["kind"] == "holding"}
        _ERRORS.discard("priority")
    except Exception:
        _ERRORS.add("priority")
    try:
        # checked is reserved *before* classification. Revisit the whole live
        # window and deduplicate by public edition, including delayed results.
        news = leads.news_leads(max(state["news_since"], ts-leads.NEWS_TTL), ts)
        _ERRORS.discard("news")
    except Exception:
        _ERRORS.add("news")
    with store.transaction(True) as db:
        if store.config(db)["revision"] != state["revision"]:
            return
        if state["last_clean"] < ts-86400:
            watch.clean(db, ts)
            db.execute("DELETE FROM jobs WHERE (status='dropped' AND finished<?) OR "
                       "(status IN ('done','failed') AND finished<?)",(ts-7*86400,ts-180*86400))
            db.execute("DELETE FROM batches WHERE started<?",(ts-7*86400,))
            db.execute("UPDATE control SET last_clean=?", (ts,))
        scope = _prune_markets(db, ts)
        store.drop(db, ts, store.EXPIRED, "expires<=?", (ts,))
        for item in signals:
            if not _permitted(item, scope):
                continue
            urgent = item["symbol"] in held and item["change"] < 0
            priority = "P0" if urgent else "P1" if item["priority"] else "P2"
            store.enqueue(db,item,priority,ts)
        for item in news:
            if _permitted(item, scope):
                store.enqueue(db,item,"P1",ts)
        if "market" not in _ERRORS:
            db.execute("UPDATE control SET market_since=max(market_since,?)",(ts-10,))
        store.drop(db, ts, store.EXPIRED, "expires<=?", (ts,))
        if not state["settings"]["screen"]:
            store.drop(db, ts, store.SCREEN_OFF, "priority='P2'")
    if signals or news:
        _EVENTS["urgent"].set()
        _EVENTS["codex"].set()
        _EVENTS["screen"].set()


def _screen_room(db, state, ts):
    settings = state["settings"]
    pace = store.screen_pace(db, ts)
    # Store the ordinary deadline, then allow an early batch only for an
    # actual backlog. A failed batch retains the normal backoff.
    due = state["next_screen"] - SCREEN_INTERVAL + pace["interval"]
    if pace["inFlight"] >= settings["screenConcurrency"] or ts < due:
        return "", 0
    counts = store.budget(db, settings, ts)
    start = store.day_start(ts)
    used = db.execute("SELECT count(*) FROM batches WHERE started>=? AND started<?",
                      (start, start+86400)).fetchone()[0]
    screen = store.screen_budget(settings, used, ts)
    reason = store.no_budget(counts, "P2") or screen["reason"]
    available = store.budget(db, settings, ts, reserve_pending=True)["exploreRemaining"]
    # A full pool may still admit better arrivals. When only a few calls
    # remain, don't pay for more batches than can feed them.
    if available < store.SCREEN_QUEUE:
        available -= pace["pending"] + 2 * pace["inFlight"]
    return reason, max(0, min(2, available))


def _skip_unavailable(db, ts, reason, where):
    # Keep a lead that could still be valid at the next release. Revalidate
    # price and expiry at dispatch as usual, even after the lunch break.
    if reason in (store.EXPLORE_MORNING, store.SCREEN_MORNING):
        store.drop(db, ts, reason, where + " AND expires<=?", (store.day_start(ts)+13*3600,))
    else:
        store.drop(db, ts, reason, where)


def _screen_batch(db, ts):
    # Keep the strongest candidates first, then fill four slots by waiting
    # time. Only internal numeric IDs leave these queries.
    query = """SELECT id FROM jobs WHERE status='screening' AND expires>?
               AND id NOT IN (SELECT job FROM screening_jobs) ORDER BY """
    strongest = [r[0] for r in db.execute(query + "score DESC,created,id LIMIT ?", (ts, store.SCREEN_BATCH))]
    if len(strongest) < store.SCREEN_BATCH:
        return strongest
    oldest = [r[0] for r in db.execute(query + "created,id LIMIT ?", (ts, store.SCREEN_BATCH))]
    top = strongest[:store.SCREEN_BATCH - _OLDEST_SLOTS]
    return list(dict.fromkeys(top + oldest))[:store.SCREEN_BATCH]


def screen():
    ts = now()
    with store.transaction(True) as db:
        state = store.config(db)
        settings = state["settings"]
        if not settings["enabled"] or not settings["screen"]:
            return
        _prune_markets(db, ts)
        if not db.execute("SELECT 1 FROM jobs WHERE status='screening' LIMIT 1").fetchone():
            return
        reason, room = _screen_room(db, state, ts)
        if reason:
            # The other worker may be using the last paid batch. Its jobs are
            # still 'screening' until its response is committed.
            _skip_unavailable(db, ts, reason,
                              "status='screening' AND id NOT IN (SELECT job FROM screening_jobs)")
            return
        if not room:
            return
        _prune_late(db, ts, "screening")
        ids = _screen_batch(db, ts)
        if not ids:
            return
        batch = {i:max(store.evidence(db,i),key=lambda e:e["stamp"]) for i in ids}

    batch_id = None
    reservation_declined = False

    def reserve():
        nonlocal batch_id, reservation_declined
        start = now()
        with store.transaction(True) as db:
            current = store.config(db)
            scope = _prune_markets(db, start)
            if (current["revision"] != state["revision"]
                    or any(x["expires"] <= start or not _permitted(x,scope) for x in batch.values())):
                reservation_declined = True
                return False
            blocked, left = _screen_room(db, current, start)
            if blocked or left < min(room, 2):
                reservation_declined = True
                return False
            if start != ts:
                # Gathering headline context may have used up the remaining margin.
                _prune_late(db, start, "screening")
            for identity in batch:
                if not db.execute("""SELECT 1 FROM jobs WHERE id=? AND status='screening'
                        AND id NOT IN (SELECT job FROM screening_jobs)""",(identity,)).fetchone():
                    reservation_declined = True
                    return False
            batch_id = db.execute("INSERT INTO batches(started,state) VALUES(?,'running')",(start,)).lastrowid
            db.executemany("INSERT INTO screening_jobs VALUES(?,?)",[(i,batch_id) for i in batch])
            db.execute("UPDATE control SET next_screen=?", (start+SCREEN_INTERVAL,))
            return True

    failed = False
    try:
        selected = leads.screen(list(batch.values()),limit=min(room,2),before_call=reserve,now=ts)
    except Exception:
        if not batch_id:
            # A permission change before the request is not a failed model call.
            if reservation_declined:
                return
            raise
        selected, failed = {}, True
    if not batch_id:
        return
    ended = now()
    with store.transaction(True) as db:
        current = store.config(db)
        _prune_markets(db, ended)
        kept = rejected = 0
        for identity, lead in batch.items():
            item = db.execute("SELECT status FROM jobs WHERE id=?", (identity,)).fetchone()
            if not item or item["status"] != "screening":
                continue  # An incoming event or manual request may already have promoted this job.
            if lead["expires"] <= ended:
                store.drop(db,ended,store.EXPIRED,"id=?",(identity,))
            elif failed:
                store.drop(db,ended,"DeepSeek 筛选失败","id=?",(identity,))
            elif lead["key"] not in selected:
                rejected += 1
                store.drop(db,ended,store.UNSELECTED,"id=?",(identity,))
            elif current["settings"]["enabled"] and current["settings"]["screen"]:
                kept += 1
                db.execute("UPDATE jobs SET status='queued',message=? WHERE id=?",
                           (selected[lead["key"]],identity))
        db.execute("UPDATE batches SET state=?,selected=?,rejected=? WHERE id=?",
                   ("failed" if failed else "done",kept,rejected,batch_id))
        db.execute("DELETE FROM screening_jobs WHERE batch=?", (batch_id,))
        if kept:
            urgent_until = _prune_late(db, ended, "queued")
            store.rebalance(db, ended, urgent_until)
    _EVENTS["codex"].set()


def _price_lead(item):
    return item["kind"] == "market" or (
        item["kind"] in ("watch", "position") and item.get("trigger") == "price")


def _prune_late(db, ts, status):
    """Save model calls for viable price leads. Never preempt emergency,
    manual, news, or portfolio reviews based on an estimated duration."""
    needed = store.estimated_seconds(db, ts) + store.TIME_BUFFER
    threshold = ts + needed
    # A regular lunch is resumable. A closing auction or early end of trading
    # cannot be followed by a valid same-day quote.
    closing = [market for market in scan_store.HOURS
               if ts < scan_store.day_close(market, ts) <= threshold]
    places = ",".join("?" for _ in closing) or "NULL"
    store.drop(db, ts, store.TOO_LATE, """status=? AND kind='market' AND priority<>'P0'
        AND expires>? AND (expires<=? OR market IN (""" + places + """))
        AND id NOT IN (SELECT job FROM screening_jobs)""", (status, ts, threshold, *closing))
    # With time for only one more study, prioritize impending deadlines.
    return ts + 2 * needed


def _refresh(item, ts):
    """Require a fresh, still material price signal. News can stand on its own."""
    if item["kind"] == "manual":
        return True
    if item["kind"]=="recap":
        return True
    if item["kind"] in ("position","portfolio"):
        with store.transaction() as db:
            if not positions.permitted(db,item,ts):
                return False
        close, _ = scan_store.lunch_window(item["market"], ts)
        if (_price_lead(item) and close
                and item.get("quoteAt", item["stamp"]) <= close <= ts):
            return bool(item.get("criteria")) and conditions.price_trigger(item, ts, now)
        return True
    if item["kind"] == "rotation":
        with store.transaction() as db:
            return rotation.permitted(db, item, ts)
    if item["kind"] == "scheduled":
        with store.transaction() as db:
            return schedule.permitted(db, item, ts)
    if item["kind"] == "watch":
        return conditions.refresh(item, ts)
    if item["kind"] == "news":
        return leads.news_active(item, now=ts)
    with scan_store.transaction() as db:
        if not scan_store.price_enabled(db, item["market"], item["detected"]):
            return False
    q = conditions.research_quote(item, ts, now)
    if not q:
        return False
    return conditions.matches_price(item, q["price"])


def _active(items, ts):
    valid = []
    unavailable = False
    scope = scan_store.market_scope()
    for item in items:
        try:
            if item["expires"] > ts and _permitted(item, scope) and _refresh(item,ts):
                valid.append(item)
        except Exception:
            unavailable = True
    if unavailable and not valid:
        raise OSError("Cannot confirm current evidence")
    return valid


def _recheck(items, ts):
    """A slow morning-bar request may span the reopening. Re-read in that case."""
    valid = _active(items, ts)
    checked = now()
    if checked != ts and any(_price_lead(item) and
                             ts < scan_store.lunch_window(item["market"], ts)[1] <= checked
                             for item in items):
        valid = _active(items, checked)
        checked = now()
    return valid, checked


def _next(db, ts, lane=None):
    """Choose again under the write lock after the network preflight."""
    state = store.config(db)
    if not state["settings"]["enabled"]:
        return None
    _prune_markets(db, ts)
    counts = store.budget(db,state["settings"],ts)
    store.drop(db,ts,store.EXPIRED,"expires<=?",(ts,))
    if not counts["remaining"]:
        store.drop(db,ts,store.EXHAUSTED,"1")
        return None
    for priority in ("P1", "P2"):
        reason = store.no_budget(counts, priority)
        if reason:
            _skip_unavailable(db, ts, reason, "priority='" + priority + "'")
    urgent_until = _prune_late(db, ts, "queued")
    # A claimed job reserves one call until Popen succeeds. A failed launch
    # releases the reservation without charging or dropping any waiting jobs.
    running = db.execute("SELECT * FROM jobs WHERE status='running'").fetchall()
    available = store.budget(db, state["settings"], ts, reserve_pending=True)
    slots = available["remaining"]
    if slots <= 0:
        return None
    limit = state["settings"]["codexConcurrency"]
    normal = [r for r in running if r["priority"] != "P0"]
    busy = {"urgent": len(normal) < len(running), "normal": len(normal) >= limit}
    # When both kinds have work, keep one worker for P1 and let the others
    # explore. Idle workers may take either type.
    prefer_explore = (limit > 1 and any(r["priority"] == "P1" for r in normal)
                      and sum(r["priority"] == "P2" for r in normal) < limit - 1)
    occupied = paper_auto.pending_symbols(db, ts).union(*(_symbols(db, r) for r in running))
    for kind in ("urgent", "normal"):
        # If just one call remains, a ready P0 gets first refusal even when
        # both workers wake together. Never run two reports for one symbol.
        if busy[kind] or (lane and kind != lane and slots > 1):
            continue
        rows = db.execute("""SELECT * FROM jobs WHERE status='queued' AND ready<=?
            AND (priority='P0')=? AND (priority!='P2' OR ?) AND (priority!='P1' OR ?)
            AND (NOT EXISTS(SELECT 1 FROM dispatch_pauses WHERE lane IN ('all',?) AND until_ts>?)
                 OR EXISTS(SELECT 1 FROM evidence WHERE job=jobs.id AND kind='manual'))
            ORDER BY (priority='P2')=? DESC,kind NOT IN ('position','portfolio'),
                     """ + store.POOL_ORDER + ",ready,id",
            (ts, kind=="urgent", available["exploreRemaining"], available["focusRemaining"],
             kind, ts, prefer_explore, urgent_until, ts))
        for row in rows:
            if occupied.intersection(_symbols(db, row)):
                continue
            return row if lane is None or lane == kind else None
    return None


def _symbols(db, job):
    if job["kind"] == "portfolio":
        return {target[1] for item in store.evidence(db, job["id"]) for target in item["targets"]}
    if job["kind"] == "scheduled" and job["market"] == "CN":
        # CN scheduled research can review every managed position.
        return {""} | {row[0] for row in db.execute("SELECT symbol FROM watches WHERE paper=1 AND status='active'")}
    return {job["symbol"]}


def dispatch(stop, lane=None):
    with _PREFLIGHT.get(lane, nullcontext()):
        claim = _claim(stop, lane)
    if isinstance(claim, bool):
        return claim
    return _execute(stop, lane, **claim)


def _claim(stop, lane):
    if stop.is_set():
        return False
    ts = now()
    with store.transaction(True) as db:
        row = _next(db,ts,lane)
        if not row:
            return False
        identity = row["id"]
        revision = store.config(db)["policyRevision"]
        original = store.evidence(db,identity)
        standalone = row["kind"] == "recap"
        scheduled = row["kind"] == "scheduled"
        rotating = row["kind"] == "rotation"
        grouped = row["kind"] == "portfolio"
    try:
        items, ts = _recheck(original, ts)
        if items and all(e.get("retryOf") for e in items):
            conditions.check_retry_quote(items[0], ts)
        if scheduled and items:
            brief = research_brief.context(row["market"], ts)
    except Exception:
        # Temporary source failure: defer this symbol and let others proceed.
        close, resume = scan_store.lunch_window(row["market"], ts)
        wait_for_open = close <= ts < resume and all(
            _price_lead(e) or e.get("retryOf") for e in original)
        due = resume if wait_for_open else ts + (10 if resume and resume <= ts < resume+120 else 60)
        note = "待复市核验行情" if wait_for_open else "数据源暂不可用，稍后复核"
        with store.transaction(True) as db:
            if original == store.evidence(db,identity):
                db.execute("""UPDATE jobs SET ready=?,message=?
                              WHERE id=? AND priority=? AND status='queued'""",
                           (due,note,identity,row["priority"]))
        return False
    ts = now()
    with store.transaction(True) as db:
        if stop.is_set() or store.config(db)["policyRevision"] != revision:
            return False
        check = _next(db,ts,lane)
        if not check or check["id"] != identity or original != store.evidence(db,identity):
            return False
        scope = scan_store.market_scope()
        items = [e for e in items if e["expires"]>ts and _permitted(e,scope) and watch.allowed(db,e,ts)]
        items = [e for e in items if e["kind"] not in ("portfolio","position") or positions.permitted(db,e,ts)]
        if scheduled and items and not schedule.permitted(db, items[0], ts):
            items = []
        if not items:
            store.drop(db,ts,"触发条件已失效","id=?",(identity,))
            return True
        # A stale negative move must not let a routine story spend the
        # emergency reserve. A withdrawn story cannot bypass screening.
        tier = min(e.get("tier", row["priority"]) for e in items)
        if tier == "P0" and row["priority"] != "P0":
            db.execute("UPDATE jobs SET priority='P0',reason=? WHERE id=?",
                       (next(e["title"] for e in items if e.get("tier")=="P0"),identity))
            _EVENTS["urgent"].set()
            return True
        if tier > row["priority"]:
            settings = store.config(db)["settings"]
            reason = store.no_budget(store.budget(db, settings, ts),tier)
            if reason or tier == "P2":
                store.drop(db,ts,reason or "优先线索已失效","id=?",(identity,))
                return True
            db.execute("UPDATE jobs SET priority=?,reason=? WHERE id=?", (tier,items[0]["title"],identity))
            if lane == "urgent":
                _EVENTS["codex"].set()
                return True
        history = [dict(h) for h in db.execute("""SELECT finished time,summary,conclusion FROM jobs
            WHERE symbol=? AND market=? AND status='done' AND kind NOT IN ('rotation','portfolio','planning','recap') ORDER BY finished DESC,id DESC LIMIT ?""",
            (row["symbol"],row["market"],2 if scheduled else 3))]
        task = dict(symbol=row["symbol"],name=row["name"],market=row["market"],reason=row["reason"],
                    leads=[] if scheduled or rotating else items,history=history)
        if scheduled:
            lead = items[0]
            task["schedule"] = dict(brief, phase=lead["phase"], day=lead["day"], at=lead["stamp"])
            if row["market"]=="CN" and lead["phase"] in ("pre","post"):
                task["previousDaily"]=research_recap.previous(db,lead["day"])
        if standalone:
            guard=None
            task["standalone"]=True
        elif grouped:
            guard=None
            task["review"]=dict(pairs=positions.batch(db,items[0],ts),phase=items[0]["phase"])
        elif rotating:
            guard = rotation.prepare(db, task, items[0], ts)
            if not guard:
                store.drop(db,ts,"名单比较条件已变化","id=?",(identity,))
                return True
        else:
            guard = watch.prepare(db, task, ts)
        # Reserve the call only after the final checks, count after Popen.
        db.execute("UPDATE jobs SET status='running',message='' WHERE id=?",(identity,))
        cancel = _CANCEL
        retry_pauses = []
        if any(e["kind"] == "manual" for e in items):
            retry_pauses = db.execute("""SELECT lane,until_ts FROM dispatch_pauses
                WHERE lane IN ('all',?) AND until_ts>?""", ("urgent" if tier=="P0" else "normal",ts)).fetchall()

    return dict(row=row, revision=revision, items=items, task=task, guard=guard, scope=scope,
                ts=ts, cancel=cancel, retry_pauses=retry_pauses, tier=tier)


def _execute(stop, lane, *, row, revision, items, task, guard, scope, ts, cancel, retry_pauses, tier):
    identity = row["id"]
    standalone = row["kind"] == "recap"
    scheduled = row["kind"] == "scheduled"
    rotating = row["kind"] == "rotation"
    grouped = row["kind"] == "portfolio"
    # Research remains usable if the experimental paper store is offline.
    try:
        paper = None if rotating or standalone else paper_auto.prepare(task,row,ts,revision,scope)
        _ERRORS.discard("paperContext")
    except Exception:
        paper = None
        task.pop("paper",None)
        _ERRORS.add("paperContext")

    if not paper:
        task.pop("previousDaily",None)
    if standalone or (scheduled and paper and items[0]["phase"]=="post"):
        try:
            facts=research_recap.facts(items[0]["day"],ts)
        except Exception:
            facts=None
        if facts:
            task["dailyFacts"]=facts
        elif standalone:
            with store.transaction(True) as db:
                db.execute("UPDATE jobs SET status='failed',message='模拟账本或收盘记录不可用',finished=? WHERE id=?",
                           (now(),identity))
            return True

    if paper:
        try:
            with store.transaction() as db:
                research_memory.context(db,task,ts)
                items_read=[x for entries in task.get("memory",{}).values() for x in entries]
                links=research_memory.links(db,[x["id"] for x in items_read]) if task.get("dailyFacts") else []
            if task.get("memory") and task.get("dailyFacts"):
                with paper_store.transaction(ts,read_only=True) as ledger:
                    facts=paper_validation.feedback(ledger,ts)
                task["validation"]={k:v for k,v in facts.items() if k in task["memory"]}
                paper_validation.associate(links,items_read,ts)
            _ERRORS.discard("memory")
        except Exception:
            _ERRORS.add("memory")
            task.pop("memory",None)

    if grouped and not paper:
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET status='dropped',message='没有可复核的模拟仓位',finished=? WHERE id=?",
                       (now(),identity))
        return True

    def started():
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET started=? WHERE id=? AND started=0",(now(),identity))

    report = None
    pause = None
    finished = 0
    unavailable = False
    try:
        report = codex.run(task,stop=cancel,on_started=started)
        try:
            if not (standalone or rotating or scheduled):
                items, finished = _recheck(items, now())
            message = "" if items else "研究期间线索已失效，仅供回顾"
        except OSError:
            unavailable = True
            message = "完成时行情无法复核，仅供回顾"
    except codex.ResearchError as exc:
        message = exc.message
        if exc.code in ("missing","start","auth","limit","config"):
            pause = ("all", 1800)
        elif not standalone and not rotating and exc.code not in ("timeout","stopped"):
            pause = ("urgent" if tier == "P0" else "normal", 300)
    except Exception:
        message = "未取得完整结果，未重复提交。"
        pause = ("urgent" if tier == "P0" else "normal", 300)
    finished = finished or now()
    resume_at = 0
    if report and (not message or unavailable) and paper and items and all(_price_lead(e) for e in items):
        close, resume = scan_store.lunch_window(row["market"], finished)
        if close <= finished < resume and (report.get("decisions") or report.get("paperRejected")):
            # An outage at completion permits only a pending review. The
            # original triggers must pass on fresh quotes before any action.
            message = ""
            resume_at = resume
            paper.update(resumeAt=resume, signalKeys=[e["key"] for e in items])
            if guard and report.get("plans"):
                paper["pendingWatch"] = dict(symbol=task["symbol"], market=task["market"],
                                             watchLimits=task["watchLimits"], guard=asdict(guard))
    with store.transaction(True) as db:
        if report:
            daily=report.pop("daily",None)
            if daily and "dailyFacts" in task:
                research_recap.save(db,identity,task["dailyFacts"],daily,finished)
            if scheduled and not schedule.permitted(db, items[0], finished, finishing=True):
                message = "研究期间设置已变化，仅供回顾"
            learning=report.pop("learning",[])
            if task.get("memory"):
                # Memory must never become a precondition for a valid order or research report.
                db.execute("SAVEPOINT memory")
                try:
                    allowed=bool(daily and scheduled and not message and not stop.is_set() and not cancel.is_set())
                    if allowed:
                        with paper_store.transaction(finished,read_only=True) as ledger:
                            allowed=paper_store.records.config(ledger)["revision"]==paper["revision"]
                    research_memory.save(db,identity,task,learning,finished,allowed)
                except Exception:
                    db.execute("ROLLBACK TO memory")
                    _ERRORS.add("memory")
                finally:
                    db.execute("RELEASE memory")
            if rotating:
                changes = report.pop("changes", [])
                if report.pop("ignored", False):
                    message = "调整未通过校验，未执行"
                elif stop.is_set() or cancel.is_set():
                    message = "研究已停止，未调整"
            elif not standalone:
                paper_auto.stage(db,identity,paper,report,stop.is_set() or cancel.is_set())
            # Only an explicit successful retry can clear a pre-existing
            # pause. A concurrent completion can't erase another lane's error.
            db.executemany("DELETE FROM dispatch_pauses WHERE lane=? AND until_ts=?",retry_pauses)
            db.execute("""UPDATE jobs SET status='done',message=?,finished=?,summary=?,conclusion=?,report=?
                          WHERE id=?""", (message,finished,report["summary"],report["conclusion"],
                                          json.dumps(report,ensure_ascii=False),identity))
            if not standalone and not resume_at and not message and not stop.is_set() and not cancel.is_set():
                db.execute("SAVEPOINT follow_up")
                try:
                    if rotating:
                        message = rotation.apply(db,items[0],identity,changes,finished,guard)
                        if message:
                            db.execute("UPDATE jobs SET message=? WHERE id=?", (message,identity))
                    else:
                        watch.apply(db, task, identity, report, finished, guard)
                except Exception:
                    db.execute("ROLLBACK TO follow_up")
                    db.execute("UPDATE jobs SET message='已保存报告，观察条件未能应用' WHERE id=?", (identity,))
                finally:
                    db.execute("RELEASE follow_up")
        else:
            db.execute("UPDATE jobs SET status='failed',message=?,finished=? WHERE id=?",
                       (message,finished,identity))
            if pause and store.config(db)["policyRevision"] == revision:
                target, seconds = pause
                db.execute("""INSERT INTO dispatch_pauses(lane,until_ts,reason) VALUES(?,?,?)
                    ON CONFLICT(lane) DO UPDATE SET until_ts=excluded.until_ts,reason=excluded.reason
                    WHERE excluded.until_ts>=dispatch_pauses.until_ts""", (target,finished+seconds,message))
    if report and not rotating and not standalone:
        _EVENTS["paper"].set()
    _EVENTS["codex" if lane == "urgent" else "urgent"].set()
    if report and (rotating or report.get("plans")):
        _EVENTS["watch"].set()
        _EVENTS["watch_news"].set()
    return True


def apply_resumed_watch(db, job, guard, ts):
    """Reapply the same watch-version guard after the deferred decision has been checked."""
    db.execute("SAVEPOINT resumed_watch")
    try:
        task = guard["pendingWatch"]
        saved = dict(task["guard"])
        if saved["current"] is not None:
            saved["current"] = tuple(saved["current"])
        watch.apply(db, task, job["id"], json.loads(job["report"]), ts, watch.Guard(**saved))
    except Exception:
        db.execute("ROLLBACK TO resumed_watch")
        db.execute("UPDATE jobs SET message='已保存报告，观察条件未能应用' WHERE id=?", (job["id"],))
    finally:
        db.execute("RELEASE resumed_watch")


def _poll(name, stop, slot=0):
    event = _EVENTS[name]
    attempts = {}
    pending_context = True
    next_validation = 0
    while not stop.is_set():
        event.clear()
        if stop.is_set():
            break
        try:
            if slot:
                key = "codexConcurrency" if name == "codex" else "screenConcurrency"
                with store.transaction() as db:
                    settings = store.config(db)["settings"]
                if not settings["enabled"] or slot >= settings[key]:
                    event.wait(15)
                    continue
            if name=="samples":
                if "CN" in scan_store.market_scope():
                    paper_evidence.sample(now())
                delay=5
            elif name=="paths":
                if pending_context:
                    pending_context=paper_evidence.restore_context(now())
                enabled="CN" in scan_store.market_scope()
                more=enabled and paper_evidence.collect_close(now(),attempts)
                if enabled and now()>=next_validation:
                    paper_validation.refresh(now())
                    next_validation=now()+600
                delay=10 if more or pending_context else 900
            elif name == "paper":
                # Only entries committed with a new report can reach the ledger.
                while not stop.is_set() and paper_auto.drain(now):
                    paper_worker.wake_from_thread()
                    _EVENTS["samples"].set()
                delay = 6
            elif name in ("codex","urgent"):
                lane = "urgent" if name == "urgent" else "normal"
                delay = 1 if dispatch(stop,lane) else 6
            elif name == "ingest":
                ingest()
                delay = 10
            elif name == "watch":
                conditions.poll(stop)
                delay = 30
            elif name == "rotation":
                if rotation.poll(now()):
                    _EVENTS["codex"].set()
                delay = 30
            elif name == "schedule":
                if schedule.poll(now()):
                    _EVENTS["codex"].set()
                research_hub.save_close(now())
                if positions.coverage(now()):
                    _EVENTS["codex"].set()
                delay = 15
            elif name == "watch_news":
                if not watch_news.run_due(stop):
                    _ERRORS.add(name)
                    event.wait(60)
                    continue
                delay = 60
            else:
                screen()
                delay = 2
            _ERRORS.discard(name)
        except Exception:
            _ERRORS.add(name)
            delay = 30
        event.wait(delay)


def health():
    warnings = {"memory":"读写策略记忆","samples":"模拟盘口留档","paths":"模拟日线留档","ingest":"接收线索","news":"读取新闻","priority":"读取重点名单","market":"读取行情",
                "screen":"全市场筛选","codex":"调度普通研究","urgent":"调度紧急研究","watch":"复核观察条件","watch_news":"追踪观察新闻",
                "rotation":"观察名单调整","schedule":"主动研究调度","paperContext":"模拟账户读取","paper":"模拟决策登记"}
    parts = [label for key,label in warnings.items() if key in _ERRORS]
    return "、".join(parts) + "暂时异常，正在重试。" if parts else ""


@asynccontextmanager
async def lifespan(_app):
    stop = threading.Event()
    try:
        with store.transaction(True) as db:
            store.recover(db,now())
    except Exception:
        # Local research storage must not block access to the portfolio panel.
        _ERRORS.add("ingest")
    sizes = {"codex": store.MAX_CODEX, "screen": store.MAX_SCREEN}
    workers = [(key, threading.Thread(target=_poll, args=(key,stop,slot), daemon=True,
                                      name=f"research-{key}-{slot}"))
               for key in _EVENTS for slot in range(sizes.get(key, 1))]
    for _, worker in workers:
        worker.start()
    try:
        yield
    finally:
        stop.set()
        wake(cancel=True)
        deadline = time.monotonic() + 5
        for key, worker in workers:
            if key in ("codex","urgent","paper"):
                worker.join(timeout=max(0, deadline-time.monotonic()))
