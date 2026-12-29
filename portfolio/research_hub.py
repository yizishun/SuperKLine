"""Private panel projection. No model, quote provider or order creation from a page view."""

from datetime import datetime, timedelta

import paper_plans as plans
import paper_records
import paper_store as paper
import research_calendar as calendar
import research_positions as reviews
import research_schedule as schedule
import research_store as store
import research_watch as watch
import scan_store


def _day(ts):
    return datetime.fromtimestamp(ts, scan_store.ZONES["CN"]).date()


def previous(day):
    for n in range(1, 32):
        test = day - timedelta(days=n)
        if calendar.window("CN", test, "post", "15:00")[1]:
            return test.isoformat()


def save_close(ts):
    """Capture only fully priced portfolios. Missing closes are not zero returns."""
    if not paper.path().is_file():
        return
    day = _day(ts)
    close, _, closed = calendar.window("CN", day, "post", "15:00")
    if closed or ts < close + 60:
        return
    with paper.transaction(ts) as db:
        for key in paper.ACCOUNTS:
            if db.execute(
                """SELECT 1 FROM positions p LEFT JOIN marks m USING(symbol)
                         WHERE account=? AND (m.stamp IS NULL OR m.stamp<? OR m.stamp>?)""",
                (key, close, close + 300),
            ).fetchone():
                continue
            equity = db.execute(
                """SELECT cash+coalesce((SELECT sum(qty*price) FROM positions
                            JOIN marks USING(symbol) WHERE account=?),0) FROM accounts WHERE id=?""",
                (key, key),
            ).fetchone()[0]
            db.execute(
                "INSERT OR IGNORE INTO equity_closes VALUES(?,?,?,?)", (day.isoformat(), key, equity, ts)
            )


def _ledger(ts):
    result = dict(positions=[], fills=[], totals=[], dayPnl=None, active=False)
    if not paper.path().is_file():
        return result
    start = store.day_start(ts)
    today = _day(ts)
    with paper.transaction(ts, read_only=True) as db:
        config = paper_records.config(db)
        result["active"] = config["settings"]["enabled"]
        totals = result["totals"]
        prev = previous(today)
        daily = []
        for key, name in paper.ACCOUNTS.items():
            summary, _ = paper._summary(db, key, False, today.isoformat())
            equity = db.execute(
                """SELECT cash+coalesce((SELECT sum(coalesce(price*qty,basis)) FROM positions
                LEFT JOIN marks USING(symbol) WHERE account=?),0) FROM accounts WHERE id=?""",
                (key, key),
            ).fetchone()[0]
            last = db.execute(
                "SELECT equity FROM equity_closes WHERE day=? AND account=?", (prev, key)
            ).fetchone()
            earlier = db.execute(
                "SELECT 1 FROM fills WHERE account=? AND stamp<? LIMIT 1", (key, start)
            ).fetchone()
            missing = db.execute(
                """SELECT 1 FROM positions LEFT JOIN marks USING(symbol)
                                 WHERE account=? AND price IS NULL""",
                (key,),
            ).fetchone()
            base = last[0] if last else None if earlier else paper.INITIAL
            amount = None if base is None or missing else equity - base
            if amount is not None:
                daily.append(amount)
            totals.append(
                dict(
                    name=name,
                    positions=summary["positions"],
                    equity=summary["equity"],
                    pending=summary["pending"],
                    dayPnl=paper._money(amount),
                    pnl=summary["pnl"],
                )
            )
        if len(daily) == len(totals):
            result["dayPnl"] = paper._money(sum(daily))
        result["fills"] = [
            dict(r)
            for r in db.execute(
                """SELECT f.account,f.name,f.symbol,f.qty,f.side,
              f.price,f.stamp,d.job FROM fills f LEFT JOIN decisions d ON d.order_id=f.order_id
              WHERE f.stamp>=? ORDER BY f.id DESC""",
                (start,),
            )
        ]
        for r in plans.positions(db):
            versions = []
            identity = r["version"]
            while identity:
                item = db.execute("SELECT * FROM plan_history WHERE id=?", (identity,)).fetchone()
                versions.append(plans.plan_view(item))
                identity = item["previous"]
            result["positions"].append(
                dict(
                    account=r["account"],
                    symbol=r["symbol"],
                    name=r["name"],
                    quantity=r["qty"],
                    price=r["price"],
                    quoteAt=r["quoteAt"],
                    original=r["original"],
                    invalid=r["invalid"],
                    origin=r["origin"],
                    since=r["bought"],
                    versions=versions,
                    enabled=reviews.enabled(config, r),
                )
            )
    return result


def snapshot(ts):
    result = _ledger(ts)
    timetable = []
    conditions = []
    alerts = []
    control = schedule.snapshot(ts)
    venues = control["markets"]
    for slot in control["slots"]:
        if slot["market"] not in venues or not slot["next"]:
            continue
        name = schedule.MARKETS[slot["market"]] + " · " + schedule.PHASES[slot["phase"]]
        timetable.append(
            dict(
                at=slot["next"],
                name=name,
                source="主动研究",
                why=(
                    "市场研究与模拟持仓复核"
                    if slot["market"] == "CN" and any(r["enabled"] for r in result["positions"])
                    else "市场研究"
                ),
            )
        )
    with store.transaction() as db:
        parent = store.config(db)
        state = watch.config(db)
        start = store.day_start(ts)
        result.update(
            time=ts,
            accounts=paper_records.ACCOUNTS,
            markets=venues,
            research=parent["settings"]["enabled"],
            watch=state["settings"]["enabled"],
            news=state["settings"]["news"],
        )
        active = {w["symbol"]: w for w in watch.active(db, ts)}
        live = [w for w in active.values() if not w["paper"]]
        result["watchCount"] = len(live)
        for w in live:
            for c in w["conditions"]:
                if c["kind"] == "time":
                    at = watch.deadline(w["market"], w["updated"], c["value"], morning=True)
                    end = watch.deadline(w["market"], w["updated"], c["value"])
                    if end > ts and w["since"] <= at and w["lastTrigger"] < at:
                        timetable.append(
                            dict(
                                at=at,
                                name=w["name"],
                                symbol=w["symbol"],
                                source="AI 观察",
                                why=watch.label(c),
                            )
                        )
                else:
                    conditions.append(
                        dict(
                            name=w["name"],
                            source="AI 观察",
                            symbol=w["symbol"],
                            kind=c["kind"],
                            rule=watch.label(c),
                        )
                    )
        result["checks"] = [
            dict(r)
            for r in db.execute(
                """SELECT stamp,status,count(*) n,job,group_concat(account||'/'||symbol) pairs FROM review_slots
                        WHERE stamp>=? GROUP BY stamp,status,job ORDER BY stamp DESC""",
                (start,),
            )
        ]
        missed = {}
        names = {r["symbol"]: r["name"] for r in result["positions"]}
        for check in result["checks"]:
            affected = []
            for pair in check.pop("pairs").split(","):
                account, symbol = pair.split("/")
                if check["status"] in ("漏检", "待补查"):
                    missed.setdefault((account, symbol), check["stamp"])
                affected.append(names.get(symbol, symbol) + " · " + paper_records.ACCOUNTS[account])
            check["items"] = "、".join(affected)
            if check["status"] in ("漏检", "待补查"):
                alerts.append(f'{check["status"]} · {check["items"]}，请检查额度及研究记录')
        result["recent"] = [
            dict(r)
            for r in db.execute(
                """SELECT id,name,symbol,kind,status,created,message FROM jobs
           WHERE kind IN ('portfolio','position','planning','scheduled','watch') OR id IN
           (SELECT job FROM evidence WHERE kind IN ('position','watch')) ORDER BY id DESC LIMIT 20"""
            )
        ]
        for r in result["positions"]:
            code = r["symbol"]
            switch = db.execute(
                """SELECT id,version,status FROM watches WHERE symbol=? AND paper
                              AND status IN ('active','paused')""",
                (code,),
            ).fetchone()
            r["watch"] = dict(switch) if switch else None
            r["enabled"] = bool(r["enabled"] and code in active)
            name = paper_records.ACCOUNTS[r["account"]]
            r["strategy"] = name
            if not r["versions"]:
                alerts.append(r["name"] + " · " + name + " 缺少计划")
                continue
            entry = r["versions"][0]
            r["due"] = entry["nextAt"]
            latest = db.execute(
                """SELECT j.status,j.id, EXISTS(SELECT 1 FROM paper_queue q WHERE q.job=j.id) pending FROM evidence e JOIN jobs j ON j.id=e.job
                 WHERE e.kind='position' AND j.symbol=? AND j.created>=?
                 AND json_extract(e.data,'$.version')=? ORDER BY j.id DESC LIMIT 1""",
                (code, entry["stamp"], entry["version"]),
            ).fetchone()
            r["state"] = "监控中"
            if not r["enabled"]:
                r["state"] = "暂停中"
            elif latest and (latest["status"] in ("queued", "running") or latest["pending"]):
                r["state"] = "排队中" if latest["status"] == "queued" else "复核中"
            elif missed.get((r["account"], code), -1) >= entry["stamp"]:
                r["state"] = "待补查"
            elif latest or ts > r["due"] + 300:
                r["state"] = "待补查"
                alerts.append(r["name"] + " · " + name + " 复核未完成")
            if not r["enabled"]:
                continue
            timetable.append(dict(at=r["due"], name=r["name"], source=name, why="持仓定时复核", symbol=code))
            for c, label in zip(entry["conditions"], entry["rules"]):
                conditions.append(dict(name=r["name"], source=name, symbol=code, kind=c["kind"], rule=label))
        if any(r["enabled"] for r in result["positions"]):
            late = next(p for p in reviews.phases(db, ts) if p["phase"] == "late")
            if late["next"]:
                timetable.append(
                    dict(at=late["next"], name="收盘前", source="持仓管理", why="全部受管模拟仓位")
                )
        if not store.budget(db, parent["settings"], ts)["focusRemaining"]:
            alerts.append("今日重点额度已用完")
    with scan_store.transaction() as scanner:
        result["monitor"] = scan_store.config(scanner)[1]["enabled"]
    for condition in conditions:
        if not result["news" if condition["kind"] in ("news", "risk") else "monitor"]:
            condition["rule"] += " · 已暂停"
    result.update(calendar=sorted(timetable, key=lambda r: r["at"]), conditions=conditions, alerts=alerts)
    return result
