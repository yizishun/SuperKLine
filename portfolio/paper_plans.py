"""Per-strategy management plans. Only the simulated ledger owns plan history."""

from datetime import datetime, timedelta
import json
import re

import paper_records
import research_calendar as calendar
import scan_store

SCHEMA = """
CREATE TABLE IF NOT EXISTS plan_drafts(
 order_id INTEGER PRIMARY KEY REFERENCES orders, job INTEGER, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plan_history(
 id INTEGER PRIMARY KEY AUTOINCREMENT,account TEXT,symbol TEXT,job INTEGER,previous INTEGER,
 stamp INTEGER,next_at INTEGER,body TEXT,source TEXT,UNIQUE(account,symbol,job));
CREATE INDEX IF NOT EXISTS plan_by_job ON plan_history(job);
CREATE TABLE IF NOT EXISTS plan_active(
 account TEXT,symbol TEXT,version INTEGER REFERENCES plan_history,PRIMARY KEY(account,symbol),
 FOREIGN KEY(account,symbol) REFERENCES managed(account,symbol) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS equity_closes(
 day TEXT,account TEXT,equity INTEGER,stamp INTEGER,PRIMARY KEY(day,account));
PRAGMA user_version=5;
"""
KINDS = (
    "price_above",
    "price_below",
    "close_above",
    "close_below",
    "rise",
    "fall",
    "drawdown",
    "volume",
    "news",
    "risk",
)
FIELDS = ("thesis", "target", "invalidIf", "profit", "change")
INSTRUCTIONS = """management 独立于普通 plans。每个已持有且本次评估的策略与证券组合、每项新增买入各给一份完整计划。
即使 hold、拟卖出或暂不可卖也要给出计划。按每个策略独立设定，保留仍有效的原条件，不得为掩饰错误而放宽条件。
thesis 写买入假设，target 写预期和观察期限，invalidIf 写具体反证，profit 写盈利回撤或兑现时如何复核，
change 解释这次维持或变更的依据，特别是触发后仍持有、或推迟原检查的原因。各项中文纯文本最多 120 字。
nextDays 是相对本次研究日的交易日偏移 0 至 10，nextTime 是北京时间 HH:MM，选 09:30–11:30、
13:00–15:00 或 15:30，过时自动顺延。优先保留未到的最近复核节点。conditions 给 1 至 6 个结构化条件，
至少一个具体价格或量价阈值。price_above/price_below 盘中达到上/下界，close_above/close_below 收盘确认，
rise/fall 相对本策略实际持仓均价涨跌的正百分数，drawdown 从持有期记录高位回落的正百分数，
volume 为前五日均量倍数。上述 value 填正数、text 空串、keywords 空数组。news/risk 用于事件或风险，
value 填 0，text 为待核实的公开事项，keywords 为 1 至 3 个短语（每个 2 至 24 个汉字或字母，无标点）。
复合条件拆为可唤醒的阈值与定时节点，收复、持续性、同行强弱等由复核时判断。条件只触发复核，绝不直接买卖。
"""


def schema():
    import research_codex as c

    fields = dict(
        account=dict(type="string", enum=list(paper_records.ACCOUNTS)),
        symbol=c._TEXT,
        nextDays=dict(type="integer"),
        nextTime=c._TEXT,
        **dict.fromkeys(FIELDS, c._TEXT),
    )
    condition = c._object(
        kind=dict(type="string", enum=list(KINDS)),
        value=dict(type="number"),
        text=c._TEXT,
        keywords=dict(type="array", items=c._TEXT),
    )
    return dict(type="array", items=c._object(**fields, conditions=dict(type="array", items=condition)))


def next_time(ts, days, wall):
    if (
        type(days) is not int
        or not 0 <= days <= 10
        or not isinstance(wall, str)
        or not re.fullmatch(r"[0-2]\d:[0-5]\d", wall)
        or not ("09:30" <= wall <= "11:30" or "13:00" <= wall <= "15:00" or wall == "15:30")
    ):
        raise ValueError("复核时间无效")
    day = datetime.fromtimestamp(ts, scan_store.ZONES["CN"]).date()
    for n in range(40):
        at, _, closed = calendar.window("CN", day + timedelta(days=n), "post", wall)
        if closed:
            continue
        if n and days:
            days -= 1
        if not days and at > ts:
            return at
    raise ValueError("复核日超出交易日历")


def validate(row):
    import research_codex as c

    if not isinstance(row, dict) or row.keys() != schema()["items"]["properties"].keys():
        raise ValueError
    if (
        row["account"] not in paper_records.ACCOUNTS
        or c.paper_market.normalize(row["symbol"]) != row["symbol"]
    ):
        raise ValueError
    clean = {k: c._public(row[k], 300) for k in FIELDS}
    if not all(re.search(r"[\u4e00-\u9fff]", t) for t in clean.values()):
        raise ValueError
    rules = row["conditions"]
    if not isinstance(rules, list) or not 1 <= len(rules) <= 6:
        raise ValueError
    normalized = []
    for rule in rules:
        if (
            not isinstance(rule, dict)
            or rule.keys() != {"kind", "value", "text", "keywords"}
            or rule["kind"] not in KINDS
        ):
            raise ValueError
        kind = rule["kind"]
        alias = {"close_above": "price_above", "close_below": "price_below", "drawdown": "fall"}.get(
            kind, kind
        )
        condition = c._condition(dict(rule, kind=alias, upper=0))
        if "above" in kind or "below" in kind:
            value = condition["value"]
            if round(value, c.paper_market.instrument(row["symbol"])["digits"]) != value:
                raise ValueError
        condition.pop("upper")
        condition["kind"] = kind
        if condition not in normalized:
            normalized.append(condition)
    if not any(c["kind"] not in ("news", "risk") for c in normalized):
        raise ValueError
    return dict(row, **clean, conditions=normalized)


def parse(rows, allowed, ts):
    import research_codex as c

    good, seen = {}, set()
    for row in rows if isinstance(rows, list) else ():
        try:
            pair = row["account"], row["symbol"]
            if pair in seen:
                good.pop(pair, None)
                continue
            seen.add(pair)
            if pair not in allowed:
                continue
            next_time(ts, row["nextDays"], row["nextTime"])
            good[pair] = validate(row)
        except (TypeError, KeyError, ValueError, c.ResearchError):
            continue
    return good


def label(rule):
    v = rule["value"]
    return {
        "price_above": f"盘中 ≥ {v:g}",
        "price_below": f"盘中 ≤ {v:g}",
        "close_above": f"收盘 ≥ {v:g}",
        "close_below": f"收盘 ≤ {v:g}",
        "rise": f"较成本上涨 {v:g}%",
        "fall": f"较成本下跌 {v:g}%",
        "drawdown": f"较记录高点回撤 {v:g}%",
        "volume": f"成交量达五日均量 {v:g} 倍",
        "news": "进展 · " + rule["text"],
        "risk": "风险 · " + rule["text"],
    }[rule["kind"]]


def current(db, account, symbol):
    return db.execute(
        """SELECT h.* FROM plan_active a JOIN plan_history h ON h.id=a.version
                       WHERE a.account=? AND a.symbol=?""",
        (account, symbol),
    ).fetchone()


def save(db, plan, job, ts, source, *, started=None):
    """An immutable revision chain per holding cycle. Closing drops only the pointer."""
    pair = plan["account"], plan["symbol"]
    if not db.execute("SELECT 1 FROM managed WHERE account=? AND symbol=?", pair).fetchone():
        return False
    old = current(db, *pair)
    at = next_time(ts, plan["nextDays"], plan["nextTime"])
    # A routine or intraday check cannot silently remove an outstanding earlier appointment.
    if old and (started or ts) < old["next_at"] < at:
        at = old["next_at"]
    insert = db.execute(
        """INSERT OR IGNORE INTO plan_history(account,symbol,job,previous,stamp,next_at,body,source)
        VALUES(?,?,?,?,?,?,?,?)""",
        (*pair, job, old["id"] if old else 0, ts, at, json.dumps(plan, ensure_ascii=False), source),
    )
    if not insert.rowcount:
        return False
    db.execute("INSERT OR REPLACE INTO plan_active VALUES(?,?,?)", (*pair, insert.lastrowid))
    return True


def fill(db, order, ts):
    draft = db.execute("SELECT job,body FROM plan_drafts WHERE order_id=?", (order["id"],)).fetchone()
    if draft:
        save(db, json.loads(draft["body"]), draft["job"], ts, "模拟成交")
        db.execute("DELETE FROM plan_drafts WHERE order_id=?", (order["id"],))


def positions(db):
    """No manual lots, private broker data, or orders without a first fill."""
    return [
        dict(r)
        for r in db.execute(
            """WITH flow AS (
        SELECT f.*,sum(CASE WHEN side='buy' THEN qty ELSE -qty END)
            OVER (PARTITION BY account,symbol ORDER BY id) balance
        FROM fills f JOIN managed USING(account,symbol))
        SELECT p.account,p.symbol,p.name,p.qty,p.basis,m.price,m.stamp quoteAt,
               h.id version,h.body,h.next_at,h.stamp,h.job,h.source,
               d.job origin,d.reason original,d.invalid_if invalid,d.days horizon,f.stamp bought,f.price initial
          FROM managed a JOIN positions p USING(account,symbol)
          LEFT JOIN marks m USING(symbol) LEFT JOIN plan_active v USING(account,symbol)
          LEFT JOIN plan_history h ON h.id=v.version
          JOIN fills f ON f.id=(SELECT max(id) FROM flow WHERE account=p.account AND symbol=p.symbol
                                 AND side='buy' AND qty=balance)
          JOIN decisions d ON d.order_id=f.order_id
          ORDER BY p.symbol,p.account"""
        )
    ]


def plan_view(row):
    data = json.loads(row["body"])
    return {
        **data,
        "nextAt": row["next_at"],
        "version": row["id"],
        "stamp": row["stamp"],
        "job": row["job"],
        "source": row["source"],
        "rules": [label(c) for c in data["conditions"]],
    }
