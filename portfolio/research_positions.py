"""Durable single-symbol alarms and exchange-time coverage for simulated positions."""

from datetime import datetime
from itertools import groupby
import json

import paper_plans as plans
import paper_records
import paper_store
import research_appointments as appointments
import research_calendar as calendar
import research_schedule as schedule
import research_store as store
import scan_store

PHASES = {"pre": "盘前", "noon": "午间", "late": "收盘前", "post": "盘后"}
BATCH = 8


def inventory(ts):
    if not paper_store.path().is_file():
        return None, []
    with paper_store.transaction(ts, read_only=True) as db:
        policy = paper_records.config(db)
        return policy, plans.positions(db)


def enabled(policy, row):
    return policy and policy["settings"]["enabled"] and policy["settings"]["accounts"].get(row["account"])


def group(ts):
    policy, rows = inventory(ts)
    groups = {}
    for r in rows:
        groups.setdefault(r["symbol"], [])
        if r["body"] and enabled(policy, r):
            r["plan"] = json.loads(r["body"])
            r["policyChanged"] = policy["changed"]
            groups[r["symbol"]].append(r)
    return groups


def decorate(w, rows):
    """Pool public market subscriptions across strategies, never account labels."""
    rules = []
    for r in rows:
        for item in r["plan"]["conditions"]:
            if item["kind"] in ("news", "risk", "volume") and item not in rules:
                rules.append(item)
    w["conditions"] = [dict(c, upper=0) for c in rules]
    w["since"] = max(w["since"], min(r["stamp"] for r in rows))
    w["management"] = rows


def _time(ts):
    return datetime.fromtimestamp(ts, scan_store.ZONES["CN"])


def _send(db, w, ts, row, label, trigger, token, **extra):
    if db.execute("SELECT 1 FROM jobs WHERE status='running' AND symbol=?", (w["symbol"],)).fetchone():
        return False
    title = f'{paper_records.ACCOUNTS[row["account"]]} · {label}'
    lead = dict(
        key=f'position:{row["version"]}:{token}',
        kind="position",
        trigger=trigger,
        symbol=w["symbol"],
        name=w["name"],
        market="CN",
        watch=w["id"],
        version=row["version"],
        stamp=ts,
        detected=ts,
        expires=scan_store.market_expiry("CN", extra["quoteAt"]) if trigger == "price" else ts + 1800,
        source="持仓管理",
        title=title,
        **extra,
    )
    if trigger == "time" and not appointments.prepare(
        db, w, lead, row["next_at"], ts, changed=row["policyChanged"]
    ):
        return False
    title = lead["title"]
    job = store.enqueue(db, lead, "P1", ts)
    if job:
        db.execute(
            "UPDATE watches SET lastJob=?,lastTrigger=?,message=? WHERE id=?",
            (job, ts, "已提交研究 · " + title, w["id"]),
        )
        # One count per job, even when several strategies fire on the same tick.
        if not db.execute("SELECT 1 FROM watch_log WHERE source=? AND action='triggered'", (job,)).fetchone():
            db.execute(
                "INSERT INTO watch_log(symbol,action,stamp,source,message) VALUES(?,?,?,?,?)",
                (w["symbol"], "triggered", ts, job, title),
            )
    return bool(job)


def permitted(db, lead, ts):
    if not store.config(db)["settings"]["enabled"] or "CN" not in scan_store.market_scope():
        return False
    import research_watch

    control = research_watch.config(db)
    if not control["settings"]["enabled"]:
        return False
    if (lead.get("retryOf") or lead.get("trigger") == "price") and control["since"] > lead["detected"]:
        return False
    if lead["kind"] == "portfolio":
        return bool(batch(db, lead, ts))
    if lead["trigger"] in ("price", "close"):
        with scan_store.transaction() as quotes:
            if not scan_store.price_enabled(quotes, "CN", lead["detected"]):
                return False
    if lead["trigger"] == "news" and not research_watch.config(db)["settings"]["news"]:
        return False
    return bool(
        db.execute(
            "SELECT 1 FROM watches WHERE id=? AND status='active' AND paper AND since<=?",
            (lead["watch"], lead["detected"]),
        ).fetchone()
    ) and any(
        r["version"] == lead["version"]
        and (not lead.get("retryOf") or r["policyChanged"] <= lead["detected"])
        for r in group(ts).get(lead["symbol"], [])
    )


def _covered_time(db, row, ts):
    """A whole-book check at this exact appointment already includes this holding."""
    for phase in phases(db, ts):
        at = phase["at"]
        if not phase["enabled"] or at != row["next_at"] or row["bought"] > at:
            continue
        pair = phase["key"], row["account"], row["symbol"], row["origin"]
        if db.execute(
            "SELECT 1 FROM review_slots WHERE slot=? AND account=? AND symbol=? AND origin=?", pair
        ).fetchone():
            return True
        # The schedule loop registers coverage independently of the price loop.
        if at <= ts < phase["end"] and (phase["phase"] == "late" or _scheduled(db, phase["phase"], ts)):
            return True
    return False


def timers(db, w, ts, articles):
    local = _time(ts)
    close, _, closed = calendar.window("CN", local.date(), "post", "15:00")
    opening = calendar.window("CN", local.date(), "pre", "09:30")[0]
    for r in w["management"]:
        at = r["next_at"]
        if not closed and opening <= ts <= close + 3600 and at <= ts and not _covered_time(db, r, ts):
            _send(db, w, ts, r, "定时复核 " + _time(at).strftime("%m-%d %H:%M"), "time", str(at))
        if articles and any(c["kind"] in ("news", "risk") for c in r["plan"]["conditions"]):
            for article in articles:
                if article["stamp"] <= r["stamp"]:
                    continue
                _send(db, w, ts, r, "新进展 · " + article["title"][:96], "news", article["key"])


def matches(condition, price, cost, high, volume=None):
    """Use the same plan thresholds at the crossing and on a new quote after lunch."""
    kind, value = condition["kind"], condition["value"]
    if kind in ("price_above", "close_above"):
        return price >= value
    if kind in ("price_below", "close_below"):
        return price <= value
    if kind == "rise":
        return price >= cost * (1 + value / 100)
    if kind == "fall":
        return price <= cost * (1 - value / 100)
    if kind == "drawdown":
        return price <= high * (1 - value / 100)
    return kind == "volume" and volume is not None and volume >= value


def prices(db, w, ts, price, stamp, volume=None, *, closing=False):
    """Latch each crossing, keeping a high-water mark through plan revisions."""
    if not price or stamp > ts or stamp < w["since"] or (not closing and stamp < w["quoteAt"]):
        return
    if closing:
        close, _, closed = calendar.window("CN", _time(ts).date(), "post", "15:00")
        if closed or not close <= stamp <= close + 300 or ts > close + 3600:
            return
    elif not scan_store.valid_time("CN", stamp, ts):
        return
    for r in w["management"]:
        if stamp < r["stamp"]:
            continue
        pair = r["account"], r["symbol"]
        prior = db.execute("SELECT * FROM position_state WHERE account=? AND symbol=?", pair).fetchone()
        if prior and prior["origin"] != r["origin"]:
            prior = None
        flags = json.loads(prior["flags"]) if prior else {}
        high = max(price, prior["high"] if prior else r["initial"] / 1000)
        cost = r["basis"] / r["qty"] / 1000
        hits = []
        for c in r["plan"]["conditions"]:
            kind, v = c["kind"], c["value"]
            if (
                kind in ("news", "risk")
                or closing != kind.startswith("close_")
                or (kind == "volume" and volume is None)
            ):
                continue
            key = f"{kind}:{v:g}"
            hit = matches(c, price, cost, high, volume)
            if hit and (not flags.get(key) or closing and flags[key] != _time(ts).date().isoformat()):
                hits.append((key, c))
            if not hit:
                flags.pop(key, None)
        if hits and _send(
            db,
            w,
            ts,
            r,
            "、".join(plans.label(c) for _, c in hits),
            "close" if closing else "price",
            f"quote:{stamp}",
            price=price,
            quoteAt=stamp,
            criteria=[dict(kind=c["kind"], value=c["value"]) for _, c in hits],
            cost=cost,
            high=high,
        ):
            flags.update(dict.fromkeys((k for k, _ in hits), _time(ts).date().isoformat()))
        db.execute(
            "INSERT OR REPLACE INTO position_state VALUES(?,?,?,?,?)",
            (*pair, r["origin"], high, json.dumps(flags)),
        )
    db.execute(
        "UPDATE watches SET quote=?,quoteAt=? WHERE id=? AND quoteAt<=?", (price, stamp, w["id"], stamp)
    )


def phases(db, ts):
    state = schedule.config(db)
    day = _time(ts).date()
    for phase, name in PHASES.items():
        late = phase == "late"
        wall = "14:30" if late else state["settings"]["times"]["CN"][phase]
        at, end, closed = calendar.window("CN", day, "post" if late else phase, wall)
        on = late or (state["settings"]["enabled"] and state["settings"]["phases"][phase])
        yield dict(
            key=f"{day}:{phase}",
            phase=phase,
            name=name,
            at=at,
            end=at + 25 * 60 if late and not closed else end,
            enabled=on,
            next=(
                at
                if not closed and ts < at
                else calendar.following("CN", day, "post" if late else phase, wall)
            ),
        )


def _eligible(db, policy, rows, ts):
    import research_watch

    if not (
        store.config(db)["settings"]["enabled"]
        and research_watch.config(db)["settings"]["enabled"]
        and "CN" in scan_store.market_scope()
    ):
        return []
    live = {r[0] for r in db.execute("SELECT symbol FROM watches WHERE paper AND status='active'")}
    return [r for r in rows if enabled(policy, r) and r["symbol"] in live]


def batch(db, lead, ts):
    policy, rows = inventory(ts)
    if (
        not policy
        or policy["revision"] != lead["policy"]
        or schedule.config(db)["revision"] != lead["scheduleRev"]
    ):
        return []
    return [
        [r["account"], r["symbol"]]
        for r in _eligible(db, policy, rows, ts)
        if [r["account"], r["symbol"], r["origin"]] in lead["targets"] and (r["stamp"] or 0) < lead["stamp"]
    ]


def _scheduled(db, phase, ts):
    if phase == "late":
        return None
    key = schedule._key("CN", _time(ts).date(), phase)
    return db.execute(
        """SELECT j.* FROM jobs j JOIN evidence e ON e.job=j.id WHERE e.key=?""", (key,)
    ).fetchone()


def _chunks(rows):
    """Input is sorted by symbol, so each stock belongs to exactly one batch."""
    chunk = []
    for _, same in groupby(rows, lambda r: r["symbol"]):
        same = list(same)
        if chunk and len(chunk) + len(same) > BATCH:
            yield chunk
            chunk = []
        chunk.extend(same)
    if chunk:
        yield chunk


def coverage(ts):
    """Reuse market reports. Check actual per-strategy plan revisions, not just a completed job."""
    if not paper_store.path().is_file():
        return False
    with store.transaction(True) as db:
        db.execute("DELETE FROM review_slots WHERE stamp<?", (ts - 180 * 86400,))
        policy, rows = inventory(ts)
        eligible = _eligible(db, policy, rows, ts)
        if not eligible:
            return False
        parent = store.config(db)
        resumed = max(scan_store.market_scope().get("CN", 0), parent["news_since"], policy["changed"])
        for phase in phases(db, ts):
            at = phase["at"]
            if not phase["enabled"] or not resumed <= at <= ts or not phase["end"]:
                continue
            job = _scheduled(db, phase["phase"], ts)
            if phase["phase"] != "late" and not job:
                continue
            wait = job and (
                job["status"] in ("queued", "running")
                or db.execute("SELECT 1 FROM paper_queue WHERE job=?", (job["id"],)).fetchone()
            )
            missing = []
            for r in eligible:
                if r["bought"] > at or r["source"] == "补录" and r["stamp"] >= at:
                    continue
                key = (phase["key"], r["account"], r["symbol"], r["origin"])
                last = db.execute(
                    "SELECT * FROM review_slots WHERE slot=? AND account=? AND symbol=? AND origin=?", key
                ).fetchone()
                if last and last["status"] == "完成":
                    continue
                ref = last["job"] if last else 0
                if (r["stamp"] or 0) >= at and (r["stamp"] or 0) < phase["end"] + 300:
                    status, ref = "完成", r["job"]
                elif ref:
                    task = db.execute("SELECT status FROM jobs WHERE id=?", (ref,)).fetchone()
                    pending = db.execute("SELECT 1 FROM paper_queue WHERE job=?", (ref,)).fetchone()
                    status = "复核中" if pending or task and task[0] in ("queued", "running") else "漏检"
                elif ts >= phase["end"]:
                    status = "漏检"
                elif wait:
                    status = "主动研究中"
                else:
                    status = "待补查"
                    missing.append(r)
                db.execute(
                    "INSERT OR REPLACE INTO review_slots VALUES(?,?,?,?,?,?,?)", (*key, at, ref, status)
                )
            if missing and not store.no_budget(store.budget(db, parent["settings"], ts), "P1"):
                for chunk in _chunks(missing):
                    title = f'模拟持仓 · {phase["name"]}复核'
                    targets = [[r["account"], r["symbol"], r["origin"]] for r in chunk]
                    lead = dict(
                        kind="portfolio",
                        symbol="",
                        source="持仓管理",
                        market="CN",
                        title=title,
                        key="holdings:"
                        + phase["key"]
                        + ":"
                        + str(chunk[0]["version"])
                        + ":"
                        + str(chunk[0]["account"])
                        + chunk[0]["symbol"],
                        stamp=at,
                        detected=ts,
                        expires=phase["end"],
                        policy=policy["revision"],
                        scheduleRev=schedule.config(db)["revision"],
                        targets=targets,
                        phase=phase["phase"],
                    )
                    identity = db.execute(
                        """INSERT INTO jobs(symbol,name,market,priority,kind,status,reason,created,ready,expires,score)
                        VALUES('',?,'CN','P1','portfolio','queued',?,?,?,?,0)""",
                        (title, title, ts, ts, lead["expires"]),
                    ).lastrowid
                    db.execute(
                        "INSERT INTO evidence VALUES(?,?,'portfolio',?,0,?)",
                        (lead["key"], identity, ts, json.dumps(lead, ensure_ascii=False)),
                    )
                    db.executemany(
                        """UPDATE review_slots SET job=?,status='复核中'
                                    WHERE slot=? AND account=? AND symbol=? AND origin=?""",
                        [(identity, phase["key"], *t) for t in targets],
                    )
                return True
    return False
