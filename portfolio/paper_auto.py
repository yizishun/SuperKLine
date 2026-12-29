"""Apply verified, local research results to independent SIMULATED accounts only.

The research outbox is committed with the report. The order, decision and
reservation are committed together in the paper database, then acknowledged
in research. A crash between commits can only replay a journaled decision.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import time

import paper_market as market
import paper_plans as plans
import paper_validation
import paper_evidence
import paper_messages
import paper_records as records
import paper_risk as risk
import paper_store as store
import research_store as research
import scan_store

_MAX_DELAY = 120
_RECHECK = 6
_COOLDOWN = 1800


def _status(settings):
    if not settings["enabled"]:
        return False, "自动模拟已关闭"
    if not research.overview()["enabled"]:
        return False, "已暂停，请先开启自动研究"
    if "CN" not in scan_store.market_scope():
        return False, "已暂停，请先在盯盘中开启 A 股"
    return True, "自动模拟已开启"


def handle(body, *, account="free"):
    data = store.handle(body, account=account)
    state = data["auto"]
    try:
        state["active"], state["status"] = _status(state["settings"])
        if state["active"] and not data["session"]["day"]:
            state.update(active=False, status="已暂停，请检查交易日历")
    except (OSError, sqlite3.Error, ValueError):
        state.update(active=False, status="无法核对研究状态")
    return data


def annotate(data, identity):
    """Add private projections to the panel only. Read-only MCP stays unchanged."""
    data["decisions" if identity else "paperActive"] = [] if identity else False
    if identity:
        with research.transaction() as db:
            row = db.execute("SELECT json_extract(payload,'$.resumeAt') FROM paper_queue WHERE job=?",
                             (identity,)).fetchone()
            data["paperPending"] = bool(row)
            data["resumeAt"] = (row[0] or 0) if row else 0
    if store.path().is_file():
        with store.transaction(data.get("now", int(time.time()))) as db:
            if identity:
                data["decisions"] = records.decisions(db, job=identity)
            else:
                settings = records.config(db)["settings"]
        if not identity:
            data["paperActive"] = _status(settings)[0]


def _equity(db, account, symbol="", last=0):
    return db.execute(
        """SELECT cash + coalesce((SELECT sum(CASE WHEN p.symbol=? THEN p.qty*?
               ELSE coalesce(m.price*p.qty,p.basis) END) FROM positions p LEFT JOIN marks m USING(symbol)
               WHERE p.account=a.id),0) FROM accounts a WHERE a.id=?""",
        (symbol, last, account),
    ).fetchone()[0]


def minimums(symbol, last, limit=None):
    """Local research helper. Return only percentages, never balances or holdings."""
    try:
        if market.normalize(symbol) != symbol or not store.path().is_file():
            return {}
        digits = market.instrument(symbol)["digits"]
        mark = market._milli(str(last), digits)
        price = mark if limit is None else market._milli(str(limit), digits)
        if not mark or not price or abs(price - mark) * 100 > mark * 3:
            return {}
        # Do not initialize, migrate or write to the simulation database from MCP.
        with closing(sqlite3.connect(store.path().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            policy = records.config(db)["settings"]
            if not policy["enabled"]:
                return {}
            return {
                key: risk.minimum_buy_pct(symbol, price, _equity(db, key, symbol, mark))
                for key in records.ACCOUNTS if policy["accounts"][key]
            }
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
        return {}


def _inventory(db, account, symbol, day, ts):
    # Manual securities are never listed for the model. A purchase made through
    # the manual ticket also ends management of a previously automatic position.
    managed = {r[0] for r in db.execute("SELECT symbol FROM managed WHERE account=?", (account,))}
    pending = {
        r[0]
        for r in db.execute(
            """SELECT d.symbol FROM decisions d JOIN orders o ON d.order_id=o.id
                            WHERE d.account=? AND o.status IN ('open','partial')""",
            (account,),
        )
    }
    codes = managed | pending
    if symbol:
        codes &= {symbol}
    result = []
    equity = _equity(db, account)
    for code in sorted(codes):
        available, _ = store._shares(db, account, code, day)
        row = db.execute(
            """SELECT coalesce(m.price*p.qty,p.basis) FROM positions p LEFT JOIN marks m USING(symbol)
                            WHERE p.account=? AND p.symbol=?""",
            (account, code),
        ).fetchone()
        weight = round(100 * row[0] / equity, 2) if row and equity else 0
        pos = dict(symbol=code, weightPct=weight, sellable=available > 0, pending=code in pending)
        if code in managed:
            thesis = db.execute(
                """SELECT d.* FROM decisions d JOIN orders o ON o.id=d.order_id
                WHERE d.account=? AND d.symbol=? AND d.action='buy' AND o.filled>0 ORDER BY d.id DESC LIMIT 1""",
                (account, code),
            ).fetchone()
            if thesis:
                left = thesis["days"] - (research.day_start(ts) - research.day_start(thesis["stamp"])) // 86400
                pos.update(thesis=thesis["reason"], invalidIf=thesis["invalid_if"], daysLeft=max(0, left))
        result.append(pos)
    return sorted(result, key=lambda p: p.get("daysLeft", 366))


def prepare(task, job, ts, revision, scope):
    """Called once before starting an already registered research job."""
    if task["market"] != "CN" or "CN" not in scope or not store.path().is_file():
        return None
    if task["symbol"]:
        try:
            if market.normalize(task["symbol"]) != task["symbol"]:
                return None
        except ValueError:
            return None
    with research.transaction() as queue:
        paused = {r[0] for r in queue.execute("SELECT symbol FROM watches WHERE paper AND status='paused'")}
    if task["symbol"] in paused:
        return None
    with store.transaction(ts) as db:
        state = records.config(db)
        policy = state["settings"]
        if not policy["enabled"] or job["created"] < max(scope["CN"], state["changed"]):
            return None
        day = market.session(ts)["day"]
        store.expire(db, ts)
        accounts, overview, current, versions = [], [], [], {}
        targets=task.get("review",{}).get("pairs")
        for key in records.ACCOUNTS:
            if not policy["accounts"][key]:
                continue
            inventory=[row for row in _inventory(db,key,"",day,ts) if row["symbol"] not in paused]
            cash,frozen=store._balance(db,key)
            overview.append(dict(id=key,availablePct=round(100*(cash-frozen)/max(1,_equity(db,key)),1),
                                 holdings=[dict(symbol=r["symbol"],weightPct=r["weightPct"]) for r in inventory]))
            positions=[]
            for row in inventory:
                code=row["symbol"]
                if task["symbol"] and task["symbol"]!=code or targets is not None and [key,code] not in targets:
                    continue
                positions.append(row)
                plan=plans.current(db,key,code)
                versions[key+"/"+code]=plan["id"] if plan else 0
                if plan:
                    current.append(dict(json.loads(plan["body"]),nextAt=plan["next_at"]))
            if positions or targets is None:
                accounts.append(dict(id=key,positions=positions,buysToday=records.buy_count(db,key,day)))
        if not accounts:
            return None
        task.update(manage=True,overview=overview,currentPlans=current)
        ledger = db.execute("SELECT coalesce(max(id),0) FROM ledger").fetchone()[0]
        task["paper"] = dict(
            accounts=accounts,
            maxBuyPct=policy["maxBuyPct"],
            maxPositionPct=policy["maxPositionPct"],
            dailyLimitEnabled=policy["dailyLimitEnabled"],
            dailyBuys=policy["dailyBuys"],
        )
        return dict(
            revision=state["revision"],
            research=revision,
            resumed=scope["CN"],
            day=day,
            ledger=ledger, versions=versions, paused=sorted(paused),
            policy=policy,
            version=records.STRATEGY_VERSION,
        )


def stage(db, identity, guard, report, stopped):
    """The browser can configure policy but cannot post an investment decision."""
    decisions = report.pop("decisions", [])
    rejected = report.pop("paperRejected", [])
    if not guard or not (decisions or rejected):
        return
    payload = dict(guard, stopped=stopped, decisions=decisions, rejected=rejected)
    db.execute(
        "INSERT INTO paper_queue(job,payload) VALUES(?,?)",
        (identity, json.dumps(payload, ensure_ascii=False, allow_nan=False)),
    )


def pending_symbols(db, ts):
    """A finished report may still be updating the plan in the serial ledger worker."""
    pending = db.execute("""SELECT q.payload FROM paper_queue q JOIN jobs j ON j.id=q.job
                            WHERE coalesce(json_extract(q.payload,'$.resumeAt'),j.finished)
                            BETWEEN ? AND ?""", (ts - _MAX_DELAY, ts))
    return {item["symbol"] for row in pending for item in json.loads(row[0])["decisions"]}


def _blocked(db, job, guard, ts):
    if job["market"] != "CN" or job["status"] != "done" or not 0 < job["started"] <= job["finished"] <= ts:
        return "没有可核验的已完成沪深研究任务"
    if guard["stopped"] or job["message"]:
        return "原研究已失效，仅保留研究记录"
    state = research.config(db)
    if not state["settings"]["enabled"] or state["policyRevision"] != guard["research"]:
        return "研究设置已经变化"
    if scan_store.market_scope().get("CN") != guard["resumed"]:
        return "A 股研究已暂停或重新开启"
    try:
        session = market.session(ts)
    except ValueError:
        return "无法核对委托交易日，不补单"
    due = job["finished"]
    if guard.get("resumeAt"):
        lunch, due = scan_store.lunch_window("CN", job["finished"])
        if due != guard["resumeAt"] or not (lunch <= job["finished"] < due <= ts and session["live"]):
            return "无法核对午后复核时段，不补单"
        with scan_store.transaction() as quotes:
            if not scan_store.price_enabled(quotes, "CN", job["created"]):
                return "行情盯盘已关闭或重新开启，不补单"
    # Exclude only the wait after the report, never the actual research time.
    delay = ts - due
    if (
        delay > _MAX_DELAY
        or job["finished"] - job["started"] + delay > 360
        or ts >= job["expires"]
        or guard["day"] != session["day"]
    ):
        return "研究已超时或跨委托交易日，不补单"
    report = json.loads(job["report"])
    if not (
        report.get("webSearches", 0) > 0
        and any(s.get("url", "").startswith("https://") for s in report.get("sources", []))
    ):
        return "缺少本次联网查证记录或公开原文来源"
    return ""


def _book(code, now):
    try:
        book = store._fetch(code)
        ts = int(now())
        if book["halted"] is False and risk.lunch_close(book["stamp"], ts, market.session(ts)):
            book["morning_close"] = market.fetch_morning_close(code)
        return book
    except ValueError:
        return None


def _place(db, job, guard, proposal, book, ts, limit):
    account, code, action = proposal["account"], proposal["symbol"], proposal["action"]
    policy = guard["policy"]
    if job["symbol"] and code != job["symbol"] or not job["symbol"] and job["kind"] not in ("scheduled","portfolio"):
        raise ValueError("标的超出研究范围")
    if not policy["accounts"][account]:
        raise ValueError("该策略未开启")
    if db.execute(
        """SELECT 1 FROM ledger WHERE id>? AND account=? AND symbol=?""", (guard["ledger"], account, code)
    ).fetchone():
        raise ValueError("研究期间该标的的委托或持仓已变化")
    if db.execute(
        """SELECT 1 FROM orders WHERE account=? AND symbol=? AND status IN ('open','partial')""", (account, code)
    ).fetchone():
        raise ValueError("该标的已有未结委托")
    holding = db.execute(
        """SELECT p.qty,m.account managed FROM positions p LEFT JOIN managed m USING(account,symbol)
                            WHERE p.account=? AND p.symbol=?""",
        (account, code),
    ).fetchone()
    if holding and not holding["managed"]:
        raise ValueError("该持仓包含手动买入，由你管理")
    held = holding["qty"] if holding else 0
    day = guard["day"]
    if action == "buy":
        if policy["dailyLimitEnabled"] and records.buy_count(db, account, day) >= policy["dailyBuys"]:
            raise ValueError("委托日自动买入笔数已达上限")
        if db.execute(
            """SELECT 1 FROM decisions d JOIN orders o ON o.id=d.order_id
                        WHERE d.action='buy' AND d.account=? AND d.symbol=? AND o.created>?""",
            (account, code, ts - _COOLDOWN),
        ).fetchone():
            raise ValueError("同一标的自动买入间隔不足 30 分钟")
    if not book or book["symbol"] != code:
        raise ValueError("未取得该标的可核对的盘口")
    reference_stamp = risk.check_book(book, ts, limit)
    if reference_stamp != book["stamp"]:
        # Keep the original snapshot clock in the decision journal. Only the
        # verified close, without executable depth, may become a valuation.
        book = dict(book, stamp=reference_stamp, bids=[], asks=[])
    # A different worker may have advanced the price while we fetched the book.
    mark = db.execute("SELECT price,stamp FROM marks WHERE symbol=?", (code,)).fetchone()
    if mark and mark["stamp"] >= book["stamp"] and abs(mark["price"] - book["last"]) * 100 > book["last"] * 3:
        raise ValueError("最新价已偏离本次决策参考价超过 3%")
    cash, frozen = store._balance(db, account)
    sellable, _ = store._shares(db, account, code, day)
    qty = risk.quantity(
        code,
        action,
        limit,
        proposal["sizePct"],
        equity=_equity(db, account, code, book["last"]),
        cash=cash - frozen,
        held=held,
        sellable=sellable,
        last=book["last"],
        max_buy_pct=records.buy_limit(policy, account, held),
        max_position_pct=policy["maxPositionPct"],
    )
    # The colon-separated internal namespace cannot be supplied by a manual order.
    req = dict(
        account=account,
        symbol=code,
        side=action,
        price=limit,
        qty=qty,
        day=day,
        request=f"codex:{job['id']}:{account}:{code}",
        fingerprint="internal",
    )
    deadline = risk.deadline(job["finished"])
    if ts >= deadline:
        raise ValueError("已超过自动委托有效期")
    order = store._place(db, req, book, ts, deadline=deadline)
    operation = ("加仓" if held else "买入") if action == "buy" else ("卖出" if qty == held else "减仓")
    return order, operation


def _record(db, job, guard, proposal, book, ts, blocked):
    code, account = proposal["symbol"], proposal["account"]
    if db.execute(
        "SELECT 1 FROM decisions WHERE job=? AND account=? AND symbol=?", (job["id"], account, code)
    ).fetchone():
        return
    plan=proposal.get("management")
    action = proposal.get("action", "blocked")
    original_block=blocked
    if plan:
        previous=plans.current(db,account,code)
        if ((previous["id"] if previous else 0)!=guard.get("versions",{}).get(account+"/"+code,0)
                or db.execute("SELECT 1 FROM ledger WHERE id>? AND account=? AND symbol=?",
                              (guard["ledger"],account,code)).fetchone()):
            blocked=original_block="研究期间计划或持仓已变化"
        if (plan["account"],plan["symbol"])!=(account,code):
            blocked=original_block="计划与决策不匹配"
    order = price = None
    operation = {"buy": "买入", "sell": "卖出"}.get(action, "已拦截")
    if action == "hold":
        operation, blocked = "观望", (original_block if plan else "")
    elif action == "blocked":
        blocked = proposal["reason"]
    else:
        try:
            limit = store._parse_price(code, str(proposal["limit"]))
            price = store._price(code, limit)
            if not blocked:
                order, operation = _place(db, job, guard, proposal, book, ts, limit)
        except ValueError as exc:
            blocked = str(exc)
    db.execute(
        """INSERT INTO decisions(job,account,symbol,action,operation,size_pct,price,days,reason,invalid_if,
               stamp,note,reference,quote_stamp,version,policy,order_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            job["id"],
            account,
            code,
            action,
            operation,
            proposal.get("sizePct", 0),
            price,
            proposal.get("days", 0),
            proposal["reason"] if action != "blocked" else "",
            proposal.get("invalidIf", ""),
            job["finished"],
            blocked,
            store._price(code, book["last"]) if book else None,
            book["stamp"] if book else None,
            guard["version"],
            json.dumps(guard["policy"]),
            order,
        ),
    )

    if plan and not original_block:
        if order and action=="buy" and not db.execute(
                "SELECT 1 FROM managed WHERE account=? AND symbol=?",(account,code)).fetchone():
            db.execute("INSERT INTO plan_drafts VALUES(?,?,?)",
                       (order,job["id"],json.dumps(plan,ensure_ascii=False)))
        else:
            plans.save(db,plan,job["id"],ts,"持仓复核",started=job["started"])


def _resumed_trigger(db, active, book, resume, ts):
    """Return None for lagging data, False for a current book that invalidates the signal."""
    from research_conditions import matches_price

    if not market.valid(book, ts) or book["stamp"] < resume:
        return None
    if book["stamp"] < max(item["_resumeCheck"]["stamp"] for item in active):
        return None
    # The matcher may have seen a newer book while the outbox was fetching its own.
    mark = db.execute("SELECT price,stamp FROM marks WHERE symbol=?", (book["symbol"],)).fetchone()
    if mark and (mark["stamp"] > book["stamp"]
                 or (mark["stamp"] == book["stamp"] and mark["price"] != book["last"])):
        return None
    return any(matches_price(item, book["last"] / 1000, item["_resumeCheck"].get("ratio"))
               for item in active)


def drain(now=time.time):
    """Retry persisted work after restart. Never reinterpret earlier free-text reports."""
    ts = int(now())
    with research.transaction() as db:
        job = db.execute(
            """SELECT j.*,q.payload FROM paper_queue q JOIN jobs j ON j.id=q.job
               WHERE coalesce(json_extract(q.payload,'$.retryAt'),
                              json_extract(q.payload,'$.resumeAt'),0)<=?
               ORDER BY q.job LIMIT 1""", (ts,)
        ).fetchone()
        if not job:
            return False
        guard = json.loads(job["payload"])
        blocked = _blocked(db, job, guard, ts)
        resume = guard.get("resumeAt")
        if resume and not blocked:
            keys = set(guard.get("signalKeys", []))
            items = [dict(e, _resumeCheck={}) for e in research.evidence(db, job["id"]) if e["key"] in keys]
    # Do not hold either file open for writes while waiting for external quotes.
    retry = ""
    if resume and not blocked:
        import research_worker

        try:
            active = research_worker._active(items, ts) if items else []
            if not active:
                blocked = "午后复核时原行情条件已失效，不补单"
        except OSError:
            retry = "午后未取得可核对的行情，不补单"
    codes = {p["symbol"] for p in guard["decisions"] if p["action"] in ("buy", "sell")}
    books = {}
    if codes and not blocked and not retry:
        with ThreadPoolExecutor(max_workers=4) as pool:
            books = dict(zip(sorted(codes), pool.map(lambda code: _book(code, now), sorted(codes))))
    # Always take the research lock before the simulation lock.
    with research.transaction(True) as db:
        if not db.execute("SELECT 1 FROM paper_queue WHERE job=? AND payload=?",
                          (job["id"], job["payload"])).fetchone():
            return False
        if resume and not blocked and not retry:
            # Conditions can expire or be withdrawn during the book request.
            ts = int(now())
            active = [
                item for item in active if item["expires"] > ts
                and item.get("_resumeCheck", {}).get("stamp", 0) >= resume
                and research_worker.watch.allowed(db, item, ts)
                and (item["kind"] != "position" or research_worker.positions.permitted(db, item, ts))
            ]
            if not active:
                blocked = "午后复核时原行情条件已失效，不补单"
        with store.transaction(int(now())) as ledger:
            ts = int(now())
            store.expire(ledger, ts)
            state = records.config(ledger)
            blocked = blocked or _blocked(db, job, guard, ts)
            if (
                state["revision"] != guard["revision"]
                or not records.valid_limits(guard["policy"])
                or state["settings"] != guard["policy"]
                or not guard["policy"]["enabled"]
                or guard["version"] != records.STRATEGY_VERSION
            ):
                blocked = "自动模拟设置已变化"
            paused = set(guard.get("paused", []))
            paused.update(r[0] for r in db.execute(
                "SELECT symbol FROM watches WHERE paper AND (status='paused' OR since>?)", (job["started"],)))
            if resume and not blocked:
                if job["symbol"] in paused:
                    blocked = "该股复核已暂停或设置已变化"
                elif codes and not retry:
                    matched = _resumed_trigger(ledger, active, books.get(job["symbol"]), resume, ts)
                    if matched is None:
                        retry = "午后未取得有效盘口，不补单"
                    elif not matched:
                        blocked = "午后盘口已不满足原行情条件，不补单"
                if retry and not blocked:
                    # Give the opening feed time to catch up without delaying other reports.
                    until = min(job["expires"], resume + _MAX_DELAY,
                                resume + 360 - (job["finished"] - job["started"]))
                    if ts < until:
                        db.execute("UPDATE paper_queue SET payload=json_set(payload,'$.retryAt',?) WHERE job=?",
                                   (min(ts + _RECHECK, until), job["id"]))
                        return True
                    blocked = retry
                    books = {}
            for proposal in guard["decisions"] + guard["rejected"]:
                reason = "该股复核已暂停或设置已变化" if proposal["symbol"] in paused else blocked
                _record(ledger, job, guard, proposal, books.get(proposal["symbol"]), ts, reason)
            paper_validation.freeze(ledger,job)
            paper_messages.record(ledger, job)
            paper_evidence.capture(ledger,job,research.evidence(db,job["id"]),guard,books,ts)
        if resume and not blocked and guard.get("pendingWatch"):
            research_worker.apply_resumed_watch(db, job, guard, ts)
        db.execute("DELETE FROM paper_queue WHERE job=?", (job["id"],))
    return True
