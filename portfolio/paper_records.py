"""Local-only strategy policy, decision journal and panel projections."""

import json

ACCOUNTS = {"free": "Codex 自由投资", "event": "事件驱动", "value": "中长期投资",
            "trend": "趋势投资", "probe": "进攻试仓"}
PROBE_ENTRY_PCT = 5
DEFAULTS = dict(
    enabled=False, accounts={key: key != "probe" for key in ACCOUNTS},
    maxBuyPct=10, maxPositionPct=25, dailyBuys=6
)
STRATEGY_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_control (
 id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL DEFAULT 0,
 settings TEXT NOT NULL, changed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS decisions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL, account TEXT NOT NULL REFERENCES accounts,
 symbol TEXT NOT NULL, action TEXT NOT NULL, operation TEXT NOT NULL,
 size_pct INTEGER NOT NULL, price TEXT, days INTEGER NOT NULL, reason TEXT, invalid_if TEXT,
 stamp INTEGER NOT NULL, note TEXT NOT NULL, reference TEXT, quote_stamp INTEGER,
 version INTEGER NOT NULL, policy TEXT NOT NULL, order_id INTEGER UNIQUE REFERENCES orders,
 UNIQUE(job,account,symbol));
CREATE INDEX IF NOT EXISTS decisions_account ON decisions(account,id);
CREATE INDEX IF NOT EXISTS decisions_buys ON decisions(account,action,symbol,stamp);
CREATE TABLE IF NOT EXISTS managed (
 account TEXT, symbol TEXT, PRIMARY KEY(account,symbol),
 FOREIGN KEY(account,symbol) REFERENCES positions(account,symbol) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS message_inbox (
 id INTEGER PRIMARY KEY, job INTEGER NOT NULL, symbol TEXT NOT NULL, name TEXT NOT NULL,
 stamp INTEGER NOT NULL, expires INTEGER NOT NULL, has_buy INTEGER NOT NULL,
 reference INTEGER NOT NULL, quote_stamp INTEGER NOT NULL, invalidated INTEGER NOT NULL DEFAULT 0,
 summary TEXT NOT NULL, risks TEXT NOT NULL, UNIQUE(job,symbol));
CREATE INDEX IF NOT EXISTS message_deadlines ON message_inbox(expires);
CREATE INDEX IF NOT EXISTS message_quotes ON message_inbox(symbol,expires);
CREATE TABLE IF NOT EXISTS message_replies (
 message INTEGER NOT NULL REFERENCES message_inbox, revision INTEGER NOT NULL,
 choice TEXT NOT NULL CHECK(choice IN ('yes','no','later')), stamp INTEGER NOT NULL,
 price INTEGER, quote_stamp INTEGER NOT NULL, PRIMARY KEY(message,revision));
PRAGMA user_version=4;
"""


def config(db):
    row = db.execute("SELECT * FROM auto_control WHERE id=1").fetchone()
    settings = json.loads(row["settings"])
    # Opening a pre-v4 ledger must not opt another strategy into automation.
    settings["accounts"].setdefault("probe", False)
    return dict(revision=row["revision"], settings=settings, changed=row["changed"])


def buy_limit(policy, account, held):
    cap = policy["maxBuyPct"]
    return min(cap, PROBE_ENTRY_PCT) if account == "probe" and not held else cap


def valid_limits(settings):
    return (
        isinstance(settings, dict)
        and all(type(settings.get(k)) is int for k in ("maxBuyPct", "maxPositionPct", "dailyBuys"))
        and 1 <= settings["maxBuyPct"] <= min(30, settings["maxPositionPct"])
        and 1 <= settings["maxPositionPct"] <= 100
        and 1 <= settings["dailyBuys"] <= 50
    )


def validate(body):
    if (
        set(body) != {"op", "revision", "account", "settings"}
        or type(body["revision"]) is not int
        or not isinstance(body["settings"], dict)
        or body["settings"].keys() != DEFAULTS.keys()
    ):
        raise ValueError("模拟设置无效，请刷新后重试。")
    settings = body["settings"]
    accounts = settings["accounts"]
    if (
        type(settings["enabled"]) is not bool
        or not isinstance(accounts, dict)
        or accounts.keys() != ACCOUNTS.keys()
        or any(type(v) is not bool for v in accounts.values())
        or settings["enabled"]
        and not any(accounts.values())
    ):
        raise ValueError("开启自动模拟时请至少选择一个账户。")
    if not valid_limits(settings):
        raise ValueError("请检查单笔买入、单股仓位和每日买入上限。")
    return settings


def buy_count(db, account, day):
    return db.execute(
        """SELECT count(*) FROM decisions d JOIN orders o ON o.id=d.order_id
                         WHERE d.account=? AND d.action='buy' AND o.day=?""",
        (account, day),
    ).fetchone()[0]


def summary(db, account, day):
    state = config(db)
    state.pop("changed")
    return dict(state, buysToday=buy_count(db, account, day))


def decisions(db, *, account=None, job=None):
    where, arg = ("d.job=?", job) if job is not None else ("d.account=?", account)
    rows = db.execute(
        """SELECT d.*,o.status,o.qty,o.filled,o.closes,o.note order_note FROM decisions d
                       LEFT JOIN orders o ON d.order_id=o.id WHERE """
        + where
        + " ORDER BY d.id DESC LIMIT 100",
        (arg,),
    )
    return [
        dict(
            id=r["id"],
            jobId=r["job"],
            strategyVersion=r["version"],
            account=r["account"],
            symbol=r["symbol"],
            action=r["action"],
            operation=r["operation"],
            sizePct=r["size_pct"],
            limit=r["price"],
            days=r["days"],
            reason=r["reason"],
            invalidIf=r["invalid_if"],
            stamp=r["stamp"],
            reference=r["reference"],
            status=r["status"] or ("hold" if r["action"] == "hold" and not r["note"] else "blocked"),
            note=r["note"] or r["order_note"] or "",
            orderId=r["order_id"],
            qty=r["qty"] or 0,
            filled=r["filled"] or 0,
            expires=r["closes"] or 0,
        )
        for r in rows
    ]
