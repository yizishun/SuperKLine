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
SCHEMA = """
CREATE TABLE IF NOT EXISTS message_exit_alerts (
 message INTEGER PRIMARY KEY REFERENCES message_inbox(id) ON DELETE CASCADE,
 sources TEXT NOT NULL, read_at INTEGER);
CREATE INDEX IF NOT EXISTS unread_exits ON message_exit_alerts(message) WHERE read_at IS NULL;
CREATE INDEX IF NOT EXISTS fills_by_position ON fills(symbol,account,id);
CREATE INDEX IF NOT EXISTS fills_order_stamp ON fills(order_id,stamp);
PRAGMA user_version=8;
"""


def _followed_exits(db, job, symbol):
    """Match accepted sells to opted-in buy fills in the same continuous holding.

    An intention belongs to its buy message. The latest reply on that message
    wins. Partial sales keep the link until a fill takes this strategy flat.
    """
    rows = db.execute(
        """WITH flow AS (
            SELECT f.id,f.account,f.order_id,f.side,
                   sum(CASE f.side WHEN 'buy' THEN f.qty ELSE -f.qty END)
                       OVER (PARTITION BY f.account ORDER BY f.id) balance
              FROM fills f JOIN managed h USING(account,symbol)
             WHERE f.symbol=:code AND f.account IN (
                SELECT account FROM decisions WHERE job=:job AND symbol=:code
                       AND action='sell' AND order_id IS NOT NULL)
        ), flat AS (
            SELECT account,max(id) last_id FROM flow WHERE balance=0 GROUP BY account
        )
        SELECT f.account,m.id,m.job FROM flow f
         LEFT JOIN flat USING(account)
         JOIN decisions d ON d.order_id=f.order_id
         JOIN message_inbox m ON m.job=d.job AND m.symbol=:code
         WHERE f.side='buy' AND f.id>coalesce(flat.last_id,0)
           AND (SELECT choice FROM message_replies WHERE message=m.id
                ORDER BY revision DESC LIMIT 1)='yes'
         ORDER BY f.id""",
        dict(job=job, code=symbol),
    )
    # Several filled buy orders or split fills can map to the same strategy.
    linked = {r["account"]: dict(account=r["account"], messageId=r["id"], jobId=r["job"]) for r in rows}
    return [linked[key] for key in records.ACCOUNTS if key in linked]


def record(db, job):
    """Publish once in the same commit as the accepted orders, before any fills."""
    rows = db.execute(
        """SELECT d.symbol,o.name,o.created,o.closes,d.reference,d.quote_stamp,
                  max(d.action='buy') has_buy,max(d.action='sell') has_sell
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
        inserted = db.execute(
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
        # Never promote an old sell on replay or re-arm an acknowledged alert.
        if inserted.rowcount and row["has_sell"]:
            sources = _followed_exits(db, job["id"], row["symbol"])
            if sources:
                db.execute("INSERT INTO message_exit_alerts(message,sources) VALUES(?,?)",
                           (inserted.lastrowid, json.dumps(sources)))


# Keep status derived from the orders and the latest reply. Reading the inbox
# never expires, matches, cancels or refreshes any order.
_SELECT = """
 SELECT m.*,r.choice,r.stamp replied,coalesce(r.revision,0) revision,
        q.price,q.stamp as_of,x.sources exit_sources,x.read_at,
        EXISTS(SELECT 1 FROM decisions d JOIN orders o ON o.id=d.order_id
               WHERE d.job=m.job AND d.symbol=m.symbol AND d.action='buy'
                 AND o.status!='cancelled') not_cancelled
 FROM message_inbox m LEFT JOIN marks q ON q.symbol=m.symbol
 LEFT JOIN message_exit_alerts x ON x.message=m.id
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


def _badge(rows, now, db=None):
    pending = reminder = latest = pending_exits = 0
    for row in rows:
        state = _state(row, now)
        if state["status"] == "pending":
            pending += 1
            if row["exit_sources"] and row["read_at"] is None:
                pending_exits += 1
            latest = max(latest, row["id"])
            if state["reminded"]:
                reminder = max(reminder, state["remindAt"])
    unread = latest_exit = 0
    if db is not None:
        unread, latest_exit = db.execute(
            "SELECT count(*),coalesce(max(message),0) FROM message_exit_alerts WHERE read_at IS NULL"
        ).fetchone()
    return dict(now=now, pending=pending, latestId=latest, reminder=reminder,
                exitUnread=unread, exitLatestId=latest_exit, pendingExits=pending_exits)


def badge(ts=None):
    now = int(time.time()) if ts is None else ts
    if not store.path().is_file():
        return _badge([], now)
    with store.transaction(now, read_only=True) as db:
        rows = db.execute(_SELECT + " WHERE m.has_buy AND m.expires>? AND NOT m.invalidated", (now,))
        return _badge(rows, now, db)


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
    if not isinstance(body, dict) or type(body.get("id")) is not int or not 0 < body["id"] < 2**63:
        raise ValueError("请核对消息编号。")
    if set(body) == {"op", "id"} and body["op"] == "readExit":
        return
    if (
        set(body) != {"op", "id", "revision", "choice"}
        or body["op"] != "reply"
        or body["choice"] not in ("yes", "no", "later")
        or type(body["revision"]) is not int
        or not 0 <= body["revision"] < 2**63 - 1
    ):
        raise ValueError("请核对消息和回复选项。")


def _read_exit(db, identity, now):
    updated = db.execute("UPDATE message_exit_alerts SET read_at=coalesce(read_at,?) WHERE message=?",
                         (now, identity))
    if not updated.rowcount:
        raise store.Conflict("未找到这条卖出提醒，请刷新后重试。")
    return "卖出提醒已读。"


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
    alert = None
    if row["exit_sources"]:
        sources = json.loads(row["exit_sources"])
        alert = dict(unread=row["read_at"] is None, readAt=row["read_at"] or 0,
                     accounts=[s["account"] for s in sources], sources=sources)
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
        exitAlert=alert,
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
        message = ""
        if body is not None:
            message = _read_exit(db, body["id"], now) if body["op"] == "readExit" else _reply(db, body, now)
        rows = db.execute(
            _SELECT
            + """ WHERE (x.message IS NOT NULL AND x.read_at IS NULL)
                         OR m.expires>? OR m.id IN
                         (SELECT id FROM message_inbox ORDER BY id DESC LIMIT 100)
                         ORDER BY (x.message IS NOT NULL AND x.read_at IS NULL) DESC,m.id DESC""",
            (now,),
        ).fetchall()
        summary = _badge(rows, now, db)
        items = [_item(db, row, now, by_job) for row in rows]
    available = _reports(by_job)
    for item in items:
        item["reportAvailable"] = item["jobId"] in available
    return dict(summary, items=items, message=message, error="")
