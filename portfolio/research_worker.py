"""Bounded, independent ingestion, screening and Codex execution loops."""

import json
import threading
import time
from contextlib import asynccontextmanager

import paper_auto
import paper_worker
import research_brief
import research_codex as codex
import research_conditions as conditions
import research_leads as leads
import research_schedule as schedule
import research_store as store
import research_watch as watch
import research_watch_news as watch_news
import scan_feeds
import scan_priority
import scan_store

SCREEN_INTERVAL = 300
_EVENTS = {k: threading.Event() for k in ("ingest", "screen", "codex", "watch", "watch_news", "schedule")}
_ERRORS = set()
_CANCEL = threading.Event()


def now():
    return int(time.time())


def wake(cancel=False):
    if cancel:
        _CANCEL.set()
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
        _EVENTS["codex"].set()


def _exploration_room(db, settings, ts):
    room = store.budget(db, settings, ts)["normalRemaining"]
    # Protect at least half of the ordinary budget for events, manual research
    # and priority securities even on a broad market rally.
    cap = max(1, (settings["limit"] - settings["reserve"]) // 2)
    spent = db.execute("SELECT count(*) FROM jobs WHERE priority='P2' AND started>=?",
                       (store.day_start(ts),)).fetchone()[0]
    return min(room, max(0, cap - spent))


def screen():
    ts = now()
    with store.transaction(True) as db:
        state = store.config(db)
        settings = state["settings"]
        if (not settings["enabled"] or not settings["screen"] or state["next_screen"] > ts
                or state["backoff"] > ts):
            return
        _prune_markets(db, ts)
        rows = db.execute("""SELECT id,market FROM jobs WHERE status='screening'
            AND expires>? ORDER BY score DESC,created DESC LIMIT 12""", (ts,)).fetchall()
        if not rows:
            return
        reason = ""
        used = db.execute("SELECT count(*) FROM batches WHERE started>=?",(store.day_start(ts),)).fetchone()[0]
        if used >= settings["screenLimit"]:
            reason = store.SCREEN_LIMIT
        room = _exploration_room(db, settings, ts)
        if not room:
            reason = store.no_budget(store.budget(db,settings,ts),"P2") or "全市场探索额度已用完"
        batch = {r["id"]:max(store.evidence(db,r["id"]),key=lambda e:e["stamp"]) for r in rows}
    if reason:
        with store.transaction(True) as db:
            if store.config(db)["revision"] == state["revision"]:
                store.drop(db,ts,reason,"status='screening'")
        return

    batch_id = None
    reservation_declined = False

    def reserve():
        nonlocal batch_id, reservation_declined
        start = now()
        with store.transaction(True) as db:
            current = store.config(db)
            scope = _prune_markets(db, start)
            if (current["revision"] != state["revision"] or current["next_screen"] > start
                    or any(x["expires"] <= start or not _permitted(x,scope) for x in batch.values())):
                reservation_declined = True
                return False
            for identity in batch:
                if not db.execute("SELECT 1 FROM jobs WHERE id=? AND status='screening'",(identity,)).fetchone():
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
    _EVENTS["codex"].set()


def _refresh(item, ts):
    """Require a fresh, still material price signal. News can stand on its own."""
    if item["kind"] == "manual":
        return True
    if item["kind"] == "scheduled":
        with store.transaction() as db:
            return schedule.permitted(db, item, ts)
    if item["kind"] == "watch":
        return conditions.refresh(item, ts)
    if item["kind"] == "news":
        return leads.news_active(item, now=ts)
    with scan_store.transaction() as db:
        if not scan_store.config(db)[1]["enabled"]:
            return False
    market, code = item["market"], item["symbol"]
    if not scan_store.window(market,ts)[0]:
        return False
    q = scan_feeds.quotes(market,[code]).get(code)
    if not q or q["stamp"] < item["stamp"] or not scan_store.valid_time(market,q["stamp"],now()):
        return False
    delta = round((q["price"]/item["base"]-1)*100,8)
    return delta * item["change"] > 0 and abs(delta) >= item["threshold"]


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


def _next(db, ts):
    state = store.config(db)
    if not state["settings"]["enabled"]:
        return None
    _prune_markets(db, ts)
    if db.execute("SELECT 1 FROM jobs WHERE status='running'").fetchone():
        return None
    counts = store.budget(db,state["settings"],ts)
    store.drop(db,ts,store.EXPIRED,"expires<=?",(ts,))
    if not counts["remaining"]:
        store.drop(db,ts,store.EXHAUSTED,"1")
        return None
    if not counts["normalRemaining"]:
        store.drop(db,ts,store.BUDGET,"priority!='P0'")
    if not _exploration_room(db, state["settings"], ts):
        store.drop(db,ts,"全市场探索额度已用完","priority='P2'")
    return db.execute("""SELECT * FROM jobs WHERE status='queued' AND ready<=?
        AND (?<=? OR EXISTS(SELECT 1 FROM evidence WHERE job=jobs.id AND kind='manual'))
        ORDER BY priority,ready,id LIMIT 1""",(ts,state["backoff"],ts)).fetchone()


def dispatch(stop):
    ts = now()
    with store.transaction(True) as db:
        row = _next(db,ts)
        if not row:
            return False
        identity = row["id"]
        revision = store.config(db)["revision"]
        original = store.evidence(db,identity)
        scheduled = row["kind"] == "scheduled"
    try:
        items = _active(original,ts)
        if scheduled and items:
            brief = research_brief.context(row["market"], ts)
    except Exception:
        # Temporary source failure: defer this symbol and let others proceed.
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET ready=?,message='数据源暂不可用，稍后复核' WHERE id=? AND status='queued'",
                       (ts+60,identity))
        return False
    ts = now()
    with store.transaction(True) as db:
        if stop.is_set() or store.config(db)["revision"] != revision:
            return False
        check = _next(db,ts)
        if not check or check["id"] != identity or original != store.evidence(db,identity):
            return False
        scope = scan_store.market_scope()
        items = [e for e in items if e["expires"]>ts and _permitted(e,scope) and watch.allowed(db,e,ts)]
        if scheduled and items and not schedule.permitted(db, items[0], ts):
            items = []
        if not items:
            store.drop(db,ts,"触发条件已失效","id=?",(identity,))
            return True
        # A stale negative move must not let a routine story spend the
        # emergency reserve. A withdrawn story cannot bypass screening.
        tier = min(e.get("tier", row["priority"]) for e in items)
        if tier > row["priority"]:
            settings = store.config(db)["settings"]
            reason = store.no_budget(store.budget(db, settings, ts),tier)
            if reason or tier == "P2":
                store.drop(db,ts,reason or "优先线索已失效","id=?",(identity,))
                return True
            db.execute("UPDATE jobs SET priority=?,reason=? WHERE id=?", (tier,items[0]["title"],identity))
        # A call remains reserved across external I/O. Count only after Popen.
        db.execute("UPDATE jobs SET status='running',message='' WHERE id=?",(identity,))
        history = [dict(h) for h in db.execute("""SELECT finished time,summary,conclusion FROM jobs
            WHERE symbol=? AND market=? AND status='done' ORDER BY finished DESC,id DESC LIMIT ?""",
            (row["symbol"],row["market"],2 if scheduled else 3))]
        task = dict(symbol=row["symbol"],name=row["name"],market=row["market"],reason=row["reason"],
                    leads=[] if scheduled else items,history=history)
        if scheduled:
            lead = items[0]
            task["schedule"] = dict(brief, phase=lead["phase"], day=lead["day"], at=lead["stamp"])
        guard = watch.prepare(db, task, ts)
        _CANCEL.clear()

    # Research remains usable if the experimental paper store is offline.
    try:
        paper = paper_auto.prepare(task,row,ts,revision,scope)
        _ERRORS.discard("paperContext")
    except Exception:
        paper = None
        task.pop("paper",None)
        _ERRORS.add("paperContext")

    def started():
        with store.transaction(True) as db:
            db.execute("UPDATE jobs SET started=? WHERE id=? AND started=0",(now(),identity))

    report = None
    backoff = 0
    try:
        report = codex.run(task,stop=_CANCEL,on_started=started)
        try:
            message = "" if scheduled or _active(items, now()) else "研究期间线索已失效，仅供回顾"
        except Exception:
            message = "完成时行情无法复核，仅供回顾"
    except codex.ResearchError as exc:
        message = exc.message
        backoff = 1800 if exc.code in ("missing","start","auth","limit","config") else 300
    except Exception:
        message = "未取得完整结果，未重复提交。"
        backoff = 300
    finished = now()
    with store.transaction(True) as db:
        if report:
            if scheduled and not schedule.permitted(db, items[0], finished, finishing=True):
                message = "研究期间设置已变化，仅供回顾"
            paper_auto.stage(db,identity,paper,report,stop.is_set() or _CANCEL.is_set())
            db.execute("UPDATE control SET backoff=0")
            db.execute("""UPDATE jobs SET status='done',message=?,finished=?,summary=?,conclusion=?,report=?
                          WHERE id=?""", (message,finished,report["summary"],report["conclusion"],
                                          json.dumps(report,ensure_ascii=False),identity))
            if not message and not stop.is_set() and not _CANCEL.is_set():
                db.execute("SAVEPOINT follow_up")
                try:
                    watch.apply(db, task, identity, report, finished, guard)
                except Exception:
                    db.execute("ROLLBACK TO follow_up")
                    db.execute("UPDATE jobs SET message='已保存报告，观察条件未能应用' WHERE id=?", (identity,))
                finally:
                    db.execute("RELEASE follow_up")
        else:
            db.execute("UPDATE jobs SET status='failed',message=?,finished=? WHERE id=?",
                       (message,finished,identity))
            if store.config(db)["revision"] == revision:
                db.execute("UPDATE control SET backoff=?", (finished+backoff,))
    if report and report.get("plans"):
        _EVENTS["watch"].set()
        _EVENTS["watch_news"].set()
    return True


def _poll(name, stop):
    event = _EVENTS[name]
    while not stop.is_set():
        event.clear()
        if stop.is_set():
            break
        try:
            if name == "codex":
                # Only entries committed with a new report can reach the ledger.
                try:
                    while not stop.is_set() and paper_auto.drain(now):
                        paper_worker.wake_from_thread()
                    _ERRORS.discard("paper")
                except Exception:
                    _ERRORS.add("paper")
                delay = 1 if dispatch(stop) else 6
            elif name == "ingest":
                ingest()
                delay = 10
            elif name == "watch":
                conditions.poll(stop)
                delay = 30
            elif name == "schedule":
                if schedule.poll(now()):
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
                delay = 15
            _ERRORS.discard(name)
        except Exception:
            _ERRORS.add(name)
            delay = 30
        event.wait(delay)


def health():
    warnings = {"ingest":"接收线索","news":"读取新闻","priority":"读取重点名单","market":"读取行情",
                "screen":"全市场筛选","codex":"调度 Codex","watch":"复核观察条件","watch_news":"追踪观察新闻",
                "schedule":"主动研究调度","paperContext":"模拟账户读取","paper":"模拟决策登记"}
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
    workers = {key:threading.Thread(target=_poll,args=(key,stop),daemon=True,name="research-"+key)
               for key in _EVENTS}
    for worker in workers.values():
        worker.start()
    try:
        yield
    finally:
        stop.set()
        wake(cancel=True)
        workers["codex"].join(timeout=2.5)
