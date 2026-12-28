"""Local simulated-order inbox. Replies are append-only observations, never orders."""

import json
import sqlite3
import time

import paper_market as market
import paper_records as records
import paper_risk as risk
import paper_store as store
import research_store as research

SNOOZE = 300


def record(db, job):
    """Publish once in the same commit as the accepted orders, before any fills."""
    rows = db.execute(
        """SELECT d.symbol,o.name,o.created,o.closes,d.reference,d.quote_stamp,
                  max(d.action='buy') has_buy
           FROM decisions d JOIN orders o ON o.id=d.order_id WHERE d.job=?
           GROUP BY d.symbol""",
        (job["id"],),
    ).fetchall()
    if not rows:
        return
    report = json.loads(job["report"])
    for row in rows:
        # Only accepted orders reach the inbox. A restamped lunch snapshot
        # has passed the close check, so show the bar time, not the feed clock.
        created = row["created"]
        close = risk.lunch_close(row["quote_stamp"], created, market.session(created))
        db.execute(
            """INSERT INTO message_inbox(job,symbol,name,stamp,expires,has_buy,reference,quote_stamp,summary,risks)
               VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job,symbol) DO NOTHING""",
            (
                job["id"],
                row["symbol"],
                row["name"],
                row["created"],
                row["closes"],
                row["has_buy"],
                store._parse_price(row["symbol"], row["reference"]),
                close or row["quote_stamp"],
                report["summary"],
                report["risks"],
            ),
        )


# Keep status derived from the orders and the latest reply. Reading the inbox
# never expires, matches, cancels or refreshes any order.
_SELECT = """
 SELECT m.*,r.choice,r.stamp replied,coalesce(r.revision,0) revision,
        q.price,q.stamp as_of,
        EXISTS(SELECT 1 FROM decisions d JOIN orders o ON o.id=d.order_id
               WHERE d.job=m.job AND d.symbol=m.symbol AND d.action='buy'
                 AND o.status!='cancelled') not_cancelled
 FROM message_inbox m LEFT JOIN marks q ON q.symbol=m.symbol
 LEFT JOIN message_replies r ON r.message=m.id AND r.revision=(
   SELECT max(revision) FROM message_replies WHERE message=m.id)
"""


def _state(row, now):
    choice = row["choice"] or ""
    due = row["replied"] + SNOOZE if choice == "later" else 0
    note = ""
    if not row["has_buy"]:
        status = "info"
    elif row["invalidated"]:
        status, note = "cancelled", "最新价曾偏离参考价超过 3%，本次机会已失效。"
    elif not row["not_cancelled"]:
        status, note = "cancelled", "相关模拟买入委托均已撤销。"
    elif now >= row["expires"]:
        status, note = "expired", "已超过原模拟委托的有效期。"
    else:
        status = "snoozed" if due > now else "pending"
    active = status in ("pending", "snoozed")
    if choice in ("yes", "no"):
        status = "answered"
    return dict(
        status=status,
        note=note,
        active=active,
        choice=choice,
        revision=row["revision"],
        remindAt=due if active else 0,
        reminded=status == "pending" and bool(due),
        canSnooze=status == "pending" and not choice and now + SNOOZE < row["expires"],
    )


def _badge(rows, now):
    pending = reminder = latest = 0
    for row in rows:
        state = _state(row, now)
        if state["status"] == "pending":
            pending += 1
            latest = max(latest, row["id"])
            if state["reminded"]:
                reminder = max(reminder, state["remindAt"])
    return dict(now=now, pending=pending, latestId=latest, reminder=reminder)


def badge(ts=None):
    now = int(time.time()) if ts is None else ts
    if not store.path().is_file():
        return _badge([], now)
    with store.transaction(now, read_only=True) as db:
        rows = db.execute(_SELECT + " WHERE m.has_buy AND m.expires>? AND NOT m.invalidated", (now,))
        return _badge(rows, now)


def _mark(row, now):
    stamp = row["as_of"]
    if stamp and stamp <= now:
        try:
            risk.check_reference_time(stamp, now, market.session(now))
            return row["price"], stamp
        except ValueError:
            pass
    return None, 0


def _validate(body):
    if (
        not isinstance(body, dict)
        or set(body) != {"op", "id", "revision", "choice"}
        or body["op"] != "reply"
        or body["choice"] not in ("yes", "no", "later")
        or type(body["id"]) is not int
        or not 0 < body["id"] < 2**63
        or type(body["revision"]) is not int
        or not 0 <= body["revision"] < 2**63 - 1
    ):
        raise ValueError("请核对消息和回复选项。")


def _reply(db, body, now):
    row = db.execute(_SELECT + " WHERE m.id=?", (body["id"],)).fetchone()
    if row is None:
        raise store.Conflict("未找到这条消息，请刷新后重试。")
    state = _state(row, now)
    choice = body["choice"]
    # A lost response may be retried after expiry. A superseded revision
    # must never displace a newer answer, even across browser windows.
    if row["revision"] == body["revision"] + 1 and row["choice"] == choice:
        return "已记录该选择。"
    if row["revision"] != body["revision"]:
        raise store.Conflict("这条消息已在其他页面更新，请核对当前选择。")
    if not state["active"]:
        raise store.Conflict(state["note"] or "这条消息无需回复。")
    if choice == "later" and not state["canSnooze"]:
        raise store.Conflict("仅可提醒一次，且剩余有效期需超过 5 分钟。")
    if row["choice"] == choice:
        return "已记录该选择。"
    price, stamp = _mark(row, now)
    db.execute(
        """INSERT INTO message_replies(message,revision,choice,stamp,price,quote_stamp) VALUES(?,?,?,?,?,?)""",
        (row["id"], row["revision"] + 1, choice, now, price, stamp),
    )
    return (
        "5 分钟后仍有效时，将在本面板提醒一次。"
        if choice == "later"
        else "已记录意向，不影响模拟委托和真实账户。"
    )


def _item(db, row, now, by_job):
    import paper_validation
    code, job = row["symbol"], row["job"]
    if job not in by_job:
        by_job[job] = records.decisions(db, job=job)
    decisions = [d for d in by_job[job] if d["orderId"] and d["symbol"] == code]
    for d in decisions:
        if d["status"] in store.OPEN and d["expires"] <= now:
            d.update(status="expired", note="委托已到期")
    price, stamp = _mark(row, now)
    history = [
        dict(choice=r["choice"], stamp=r["stamp"], price=store._price(code, r["price"]), asOf=r["quote_stamp"])
        for r in db.execute("SELECT * FROM message_replies WHERE message=? ORDER BY revision", (row["id"],))
    ]
    return dict(
        id=row["id"],
        jobId=job,
        symbol=code,
        name=row["name"],
        stamp=row["stamp"],
        expires=row["expires"],
        reference=store._price(code, row["reference"]),
        quoteStamp=row["quote_stamp"],
        latest=store._price(code, price),
        asOf=stamp,
        summary=row["summary"],
        risks=row["risks"],
        decisions=decisions,
        estimates=paper_validation.message_estimates(db,job,code),
        history=history,
        **_state(row, now),
    )


def _reports(by_job):
    # Never open the research DB under the simulation lock. Pruned reports
    # and transient research failures do not affect the intent journal.
    available = set()
    jobs = list(by_job)
    try:
        if jobs:
            with research.transaction() as db:
                for start in range(0, len(jobs), 500):
                    batch = jobs[start : start + 500]
                    query = (
                        "SELECT id FROM jobs WHERE status='done' AND report IS NOT NULL AND id IN ("
                        + ",".join("?" for _ in batch)
                        + ")"
                    )
                    available.update(r[0] for r in db.execute(query, batch))
    except (sqlite3.Error, OSError):
        pass
    return available


def handle(body=None, ts=None):
    if body is not None:
        _validate(body)
    now = int(time.time()) if ts is None else ts
    if not store.path().is_file():
        if body is not None:
            raise store.Conflict("未找到这条消息，请刷新后重试。")
        return dict(_badge([], now), items=[], message="", error="")
    by_job = {}
    with store.transaction(now, read_only=body is None) as db:
        if ts is None:
            now = int(time.time())
        message = _reply(db, body, now) if body is not None else ""
        rows = db.execute(
            _SELECT
            + """ WHERE m.expires>? OR m.id IN
                         (SELECT id FROM message_inbox ORDER BY id DESC LIMIT 100)
                         ORDER BY m.id DESC""",
            (now,),
        ).fetchall()
        summary = _badge(rows, now)
        items = [_item(db, row, now, by_job) for row in rows]
    available = _reports(by_job)
    for item in items:
        item["reportAvailable"] = item["jobId"] in available
    return dict(summary, items=items, message=message, error="")
