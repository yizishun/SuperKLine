"""Local CNY paper accounts. No brokerage credentials or trading API.

All monetary values and prices are integer thousandths of a yuan. Reservations
come from open orders; they are never independently subtracted from cash.
"""

import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

import holdings
import paper_market as market
import paper_records as records
import paper_plans as plans

ACCOUNTS = records.ACCOUNTS
INITIAL = 100_000 * 1000
OPEN = ("open", "partial")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
 id TEXT PRIMARY KEY, cash INTEGER NOT NULL CHECK(cash>=0), realized INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders (
 id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL REFERENCES accounts,
 request_id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL,
 symbol TEXT NOT NULL, name TEXT NOT NULL, side TEXT NOT NULL,
 price INTEGER NOT NULL CHECK(price>0), qty INTEGER NOT NULL CHECK(qty>0),
 filled INTEGER DEFAULT 0 CHECK(filled BETWEEN 0 AND qty), gross INTEGER DEFAULT 0,
 fees INTEGER DEFAULT 0, frozen INTEGER DEFAULT 0 CHECK(frozen>=0),
 status TEXT NOT NULL, day TEXT NOT NULL, opens INTEGER, closes INTEGER,
 created INTEGER, updated INTEGER, after_stamp INTEGER, note TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS orders_account ON orders(account,id);
CREATE INDEX IF NOT EXISTS resting ON orders(status,symbol);
CREATE TABLE IF NOT EXISTS positions (
 account TEXT REFERENCES accounts, symbol TEXT, name TEXT,
 qty INTEGER NOT NULL CHECK(qty>0), basis INTEGER NOT NULL CHECK(basis>=0),
 PRIMARY KEY(account,symbol));
CREATE TABLE IF NOT EXISTS fills (
 id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER REFERENCES orders,
 account TEXT REFERENCES accounts, symbol TEXT, name TEXT, side TEXT,
 qty INTEGER NOT NULL CHECK(qty>0), price INTEGER NOT NULL, fees INTEGER NOT NULL,
 day TEXT, stamp INTEGER NOT NULL, recorded INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS fills_account ON fills(account,id);
CREATE INDEX IF NOT EXISTS purchases ON fills(day,account,symbol,side);
CREATE TABLE IF NOT EXISTS ledger (
 id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER REFERENCES orders,
 account TEXT REFERENCES accounts, symbol TEXT, type TEXT, delta INTEGER NOT NULL,
 cash INTEGER NOT NULL, frozen INTEGER NOT NULL, stamp INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ledger_account ON ledger(account,id);
CREATE TABLE IF NOT EXISTS marks (
 symbol TEXT PRIMARY KEY, price INTEGER, stamp INTEGER, processed INTEGER NOT NULL DEFAULT 0);
PRAGMA user_version=1;
"""


class Conflict(ValueError):
    pass


class Unavailable(ValueError):
    pass


def path():
    return holdings.HOME / "paper-trading.sqlite3"


@contextmanager
def transaction(ts, *, read_only=False):
    file = path()
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not file.exists():
        file.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(file, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if db.execute("PRAGMA user_version").fetchone()[0] < 4:
            db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + records.SCHEMA)
            db.execute(
                "INSERT OR IGNORE INTO auto_control(id,settings) VALUES(1,?)", (json.dumps(records.DEFAULTS),)
            )
            for account in ACCOUNTS:
                if db.execute(
                    "INSERT OR IGNORE INTO accounts(id,cash) VALUES(?,?)", (account, INITIAL)
                ).rowcount:
                    _record(db, account, "initial", INITIAL, ts)
            db.commit()
        if db.execute("PRAGMA user_version").fetchone()[0] < 5:
            db.executescript("BEGIN IMMEDIATE;" + plans.SCHEMA + "COMMIT;")
        if db.execute("PRAGMA user_version").fetchone()[0] < 6:
            import paper_evidence
            db.executescript("BEGIN IMMEDIATE;" + paper_evidence.SCHEMA)
            paper_evidence.backfill(db, ts)
            db.commit()
        if db.execute("PRAGMA user_version").fetchone()[0] < 7:
            import paper_validation
            db.executescript("BEGIN IMMEDIATE;" + paper_validation.SCHEMA + "COMMIT;")
        if db.execute("PRAGMA user_version").fetchone()[0] < 8:
            import paper_messages
            db.executescript("BEGIN IMMEDIATE;" + paper_messages.SCHEMA + "COMMIT;")
        db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        yield db


def _money(mills, digits=2):
    if mills is None:
        return None
    d = Decimal(mills) / 1000
    return format(d.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP), "f")


def _price(symbol, mills):
    return _money(mills, market.instrument(symbol)["digits"])


def _parse_price(symbol, text):
    digits = market.instrument(symbol)["digits"]
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1," + str(digits) + r"})?", text):
        raise ValueError(f"请输入正数限价，最多 {digits} 位小数。")
    value = int(Decimal(text) * 1000)
    if value <= 0:
        raise ValueError("委托价格必须大于零。")
    return value


def fees(gross, *, sell_stock=False):
    """Per-order cumulative model. Round commissions and sell tax separately to fen."""
    if not gross:
        return 0

    def rounded(rate):
        return ((gross * rate + 50_000) // 100_000) * 10

    return max(5000, rounded(3)) + (rounded(5) if sell_stock else 0)


def _balance(db, account):
    cash = db.execute("SELECT cash FROM accounts WHERE id=?", (account,)).fetchone()[0]
    locked = db.execute(
        "SELECT coalesce(sum(frozen),0) FROM orders WHERE account=? " "AND status IN ('open','partial')",
        (account,),
    ).fetchone()[0]
    return cash, locked


def _record(db, account, kind, delta, ts, order=None):
    cash, locked = _balance(db, account)
    if not 0 <= locked <= cash:
        raise ArithmeticError("Invalid paper reservation")
    db.execute(
        """INSERT INTO ledger(order_id,account,symbol,type,delta,cash,frozen,stamp)
                  VALUES(?,?,?,?,?,?,?,?)""",
        (
            order["id"] if order else None,
            account,
            order["symbol"] if order else "",
            kind,
            delta,
            cash,
            locked,
            ts,
        ),
    )


def _close(db, order, ts, status, note):
    db.execute("DELETE FROM plan_drafts WHERE order_id=?", (order["id"],))
    db.execute(
        "UPDATE orders SET status=?,frozen=0,updated=?,note=? WHERE id=?", (status, ts, note, order["id"])
    )
    _record(db, order["account"], "release", 0, ts, order)


def expire(db, ts):
    for row in db.execute(
        "SELECT * FROM orders WHERE status IN ('open','partial') AND closes<=? " "ORDER BY closes,id", (ts,)
    ).fetchall():
        _close(db, row, row["closes"], "expired", "到期，未成交部分已释放")


def _shares(db, account, symbol, trading_day):
    keys = (account, symbol)
    row = db.execute("SELECT qty FROM positions WHERE account=? AND symbol=?", keys).fetchone()
    total = row[0] if row else 0
    locked = db.execute(
        """SELECT coalesce(sum(qty-filled),0) FROM orders
        WHERE account=? AND symbol=? AND side='sell' AND status IN ('open','partial')""",
        keys,
    ).fetchone()[0]
    bought = db.execute(
        """SELECT coalesce(sum(qty),0) FROM fills
        WHERE account=? AND symbol=? AND side='buy' AND day>=?""",
        (*keys, trading_day),
    ).fetchone()[0]
    return total - bought - locked, locked


def _request(body):
    required = {"op", "requestId", "account", "side", "symbol", "price", "qty"}
    if (
        set(body) not in (required, required | {"day"})
        or not isinstance(body["requestId"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", body["requestId"])
        or body["side"] not in ("buy", "sell")
        or type(body["qty"]) is not int
        or not 1 <= body["qty"] <= 1_000_000
        or not isinstance(body["symbol"], str)
        or ("day" in body and not isinstance(body["day"], str))
    ):
        raise ValueError("请核对模拟委托的代码、方向和数量。")
    symbol = market.normalize(body["symbol"])
    order = dict(
        account=body["account"],
        symbol=symbol,
        side=body["side"],
        qty=body["qty"],
        price=_parse_price(symbol, body["price"]),
        day=body.get("day"),
    )
    if order["side"] == "buy":
        market.validate(symbol, "buy", order["price"], order["qty"])
    return dict(order, request=body["requestId"], fingerprint=json.dumps(order, sort_keys=True))


def _existing(db, req):
    row = db.execute("SELECT id,fingerprint FROM orders WHERE request_id=?", (req["request"],)).fetchone()
    if row and row["fingerprint"] != req["fingerprint"]:
        raise Conflict("委托编号已使用，请刷新后核对。")
    return row["id"] if row else 0


def _fetch(symbol):
    try:
        book = market.fetch(symbol)
        if book["symbol"] != symbol or not book["name"] or not book["stamp"]:
            raise ValueError()
        return book
    except (ValueError, KeyError, TypeError, OSError, OverflowError, RuntimeError):
        raise Unavailable("未取得可核对的证券报价，请确认代码或稍后重试。") from None


def quote(value):
    code = market.normalize(value)
    book = _fetch(code)

    def best(key):
        return _price(code, book[key][0]["price"]) if book[key] else None

    return dict(
        symbol=code,
        name=book["name"],
        last=_price(code, book["last"] or None),
        stamp=book["stamp"],
        bid=best("bids"),
        ask=best("asks"),
        halted=book["halted"],
        **market.instrument(code),
    )


def mark(db, book, ts=None):
    if book["last"] > 0:
        changed = db.execute(
            """INSERT INTO marks(symbol,price,stamp) VALUES(?,?,?)
                      ON CONFLICT(symbol) DO UPDATE SET price=excluded.price,stamp=excluded.stamp
                      WHERE excluded.stamp>marks.stamp""",
            (book["symbol"], book["last"], book["stamp"]),
        ).rowcount
        if changed:
            # A filled order can still have an open intent prompt. A price
            # reversal must not revive a prompt that already breached its limit.
            db.execute(
                """UPDATE message_inbox SET invalidated=:stamp
                   WHERE symbol=:symbol AND expires>:received AND quote_stamp<:stamp
                   AND has_buy AND NOT invalidated AND abs(:last-reference)*100>reference*3
                   AND EXISTS (SELECT 1 FROM decisions d JOIN orders o ON d.order_id=o.id
                       WHERE d.job=message_inbox.job AND d.symbol=:symbol AND d.action='buy'
                         AND o.status IN ('open','partial','filled'))""",
                dict(book, received=ts if ts is not None else book["stamp"]),
            )


def _place(db, req, book, ts, *, deadline=None):
    account, code, side = req["account"], req["symbol"], req["side"]
    price, qty = req["price"], req["qty"]
    session = market.session(ts)
    if req["day"] is not None and req["day"] != session["day"]:
        raise Conflict("委托交易日已变，请刷新并重新确认。")
    if book["halted"] or book["last"] <= 0 or book["stamp"] > ts:
        raise ValueError("标的已停牌或暂无有效价格，无法提交模拟委托。")
    if session["live"] and not market.valid(book, ts):
        raise Unavailable("当前盘口延迟或无效，请刷新行情后重试。")
    if book["stamp"] >= session["opens"] and not market.in_band(book, price):
        low, high = book["band"]
        raise ValueError(f"限价超出当日行情范围（{_price(code,low)} 至 {_price(code,high)} 元）。")
    if (
        deadline is None
        and db.execute(
            """SELECT 1 FROM decisions d JOIN orders o ON o.id=d.order_id
                WHERE o.account=? AND o.symbol=? AND o.status IN ('open','partial')""",
            (account, code),
        ).fetchone()
    ):
        raise Conflict("该证券有未完成的 Codex 模拟委托，请先撤单或等待成交。")
    gross = price * qty
    frozen = 0
    cash, locked = _balance(db, account)
    if side == "buy":
        frozen = gross + fees(gross)
        if frozen > cash - locked:
            raise ValueError("模拟账户可用资金不足，请预留手续费。")
    else:
        available, _ = _shares(db, account, code, session["day"])
        if qty > available:
            raise ValueError("可卖数量不足，请检查已冻结股数和当日买入限制。")
        market.validate(code, side, price, qty, sellable=available)
        if gross <= fees(gross, sell_stock=market.instrument(code)["kind"] == "stock"):
            raise ValueError("卖出金额不足以支付模拟费用。")
    identity = db.execute(
        """INSERT INTO orders(account,request_id,fingerprint,symbol,name,side,
        price,qty,frozen,status,day,opens,closes,created,updated,after_stamp,note)
        VALUES(?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?)""",
        (
            account,
            req["request"],
            req["fingerprint"],
            code,
            book["name"],
            side,
            price,
            qty,
            frozen,
            session["day"],
            session["opens"],
            deadline if deadline is not None else session["closes"],
            ts,
            ts,
            max(ts, book["stamp"]),
            "等待新盘口" if session["live"] else "等待连续竞价",
        ),
    ).lastrowid
    mark(db, book, ts)
    _record(db, account, "freeze", 0, ts, dict(id=identity, symbol=code))
    return identity


def _cancel(db, body, ts):
    if set(body) != {"op", "id", "account"} or type(body["id"]) is not int or not 0 < body["id"] < 2**63:
        raise ValueError("委托编号无效。")
    row = db.execute("SELECT * FROM orders WHERE account=? AND id=?", (body["account"], body["id"])).fetchone()
    if not row:
        raise ValueError("当前模拟账户没有这笔委托。")
    if row["status"] == "cancelled":
        return "该笔模拟委托已撤销。"
    if row["status"] not in OPEN:
        raise Conflict("委托已成交或已过期，请刷新核对。")
    _close(db, row, ts, "cancelled", "已撤销未成交部分")
    return "已撤销剩余委托，冻结的资金或证券已释放。"


def _configure(db, body, ts):
    state = records.config(db)
    settings = records.validate(body, current=state["settings"])
    if state["revision"] != body["revision"]:
        raise Conflict("自动模拟设置已变更，请刷新后重试。")
    if settings == state["settings"]:
        return "自动模拟设置已保存。"
    db.execute(
        "UPDATE auto_control SET revision=revision+1,settings=?,changed=? WHERE id=1", (json.dumps(settings), ts)
    )
    cancelled = 0
    for order in db.execute(
        """SELECT o.* FROM orders o JOIN decisions d ON d.order_id=o.id
                               WHERE o.status IN ('open','partial')"""
    ).fetchall():
        if not settings["enabled"] or not settings["accounts"][order["account"]]:
            _close(db, order, ts, "cancelled", "已关闭自动模拟，剩余委托已撤销")
            cancelled += 1
    return "自动模拟设置已保存。" + (f"已撤销 {cancelled} 笔未结自动委托。" if cancelled else "")


def handle(body, ts=None, *, account="free"):
    if body is not None:
        if not isinstance(body, dict) or body.get("op") not in ("place", "cancel", "autoSettings"):
            raise ValueError("请检查模拟投资操作。")
        account = body.get("account")
    if not isinstance(account, str) or account not in ACCOUNTS:
        raise ValueError("请选择模拟账户。")
    req = _request(body) if body and body["op"] == "place" else None
    current = int(time.time()) if ts is None else ts
    if req:
        # Lost HTTP response: acknowledge an identical order even during a feed outage.
        with transaction(current) as db:
            expire(db, current)
            existing = _existing(db, req)
            if existing:
                return snapshot(db, account, current, f"模拟委托 #{existing} 已登记，未重复提交。")
        book = _fetch(req["symbol"])
    with transaction(current) as db:
        current = int(time.time()) if ts is None else ts
        expire(db, current)
        message = ""
        if req:
            identity = _existing(db, req)
            if identity:
                message = f"模拟委托 #{identity} 已登记，未重复提交。"
            else:
                identity = _place(db, req, book, current)
                message = f"模拟委托 #{identity} 已登记。"
        elif body:
            message = (
                _configure(db, body, current) if body["op"] == "autoSettings" else _cancel(db, body, current)
            )
        return snapshot(db, account, current, message)


def _fill(db, order, price, qty, stamp, ts):
    account, code = order["account"], order["symbol"]
    buying = order["side"] == "buy"
    amount = price * qty
    gross = order["gross"] + amount
    total_fees = fees(gross, sell_stock=not buying and market.instrument(code)["kind"] == "stock")
    charge = total_fees - order["fees"]
    filled = order["filled"] + qty
    remaining = (order["qty"] - filled) * order["price"]
    # The minimum commission applies once, including when a fill spans many snapshots.
    frozen = remaining + fees(gross + remaining) - total_fees if buying else 0
    realized = 0
    if buying:
        delta = -amount - charge
        db.execute(
            """INSERT INTO positions(account,symbol,name,qty,basis) VALUES(?,?,?,?,?)
                      ON CONFLICT(account,symbol) DO UPDATE SET name=excluded.name,
                      qty=positions.qty+excluded.qty,basis=positions.basis+excluded.basis""",
            (account, code, order["name"], qty, -delta),
        )
        # A manual purchase always puts the whole position under manual control
        # until fully closed. Existing 5.4.1 holdings start unmanaged.
        if db.execute("SELECT 1 FROM decisions WHERE order_id=?", (order["id"],)).fetchone():
            db.execute("INSERT OR IGNORE INTO managed VALUES(?,?)", (account, code))
        else:
            db.execute("DELETE FROM managed WHERE account=? AND symbol=?", (account, code))
    else:
        delta = amount - charge
        if delta < 0:
            cash, locked = _balance(db, account)
            if cash + delta < locked:
                # A tiny first execution might not cover the minimum commission.
                return False
        position = db.execute(
            "SELECT qty,basis FROM positions WHERE account=? AND symbol=?", (account, code)
        ).fetchone()
        # Assign cost to the nearest fen so displayed realized/unrealized P&L
        # reconcile. A final sale always absorbs any residual rounding.
        cost = position["basis"]
        if qty < position["qty"]:
            cost = min(cost, ((cost * qty + position["qty"] * 5) // (position["qty"] * 10)) * 10)
        realized = delta - cost
        if qty == position["qty"]:
            db.execute("DELETE FROM positions WHERE account=? AND symbol=?", (account, code))
        else:
            db.execute(
                "UPDATE positions SET qty=qty-?,basis=basis-? WHERE account=? AND symbol=?",
                (qty, cost, account, code),
            )
    db.execute("UPDATE accounts SET cash=cash+?,realized=realized+? WHERE id=?", (delta, realized, account))
    order.update(
        gross=gross,
        fees=total_fees,
        filled=filled,
        frozen=frozen,
        updated=ts,
        status="partial" if remaining else "filled",
        note="剩余数量等待新盘口" if remaining else "已全部成交",
    )
    db.execute(
        """UPDATE orders SET gross=:gross,fees=:fees,filled=:filled,frozen=:frozen,
                 status=:status,updated=:updated,note=:note WHERE id=:id""",
        order,
    )
    db.execute(
        """INSERT INTO fills(order_id,account,symbol,name,side,qty,price,fees,day,stamp,recorded)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (order["id"], account, code, order["name"], order["side"], qty, price, charge, order["day"], stamp, ts),
    )
    if buying:
        plans.fill(db, order, ts)
    _record(db, account, order["side"], delta, ts, order)
    return True


def _waiting(db, symbol, note):
    db.execute(
        """UPDATE orders SET note=? WHERE symbol=? AND status IN ('open','partial')
                  AND note<>?""",
        (note, symbol, note),
    )


def process(book, ts):
    """Persist the quote cursor, fills and balances in the same transaction."""
    with transaction(ts) as db:
        expire(db, ts)
        if not market.valid(book, ts):
            if isinstance(book, dict) and isinstance(book.get("symbol"), str):
                _waiting(db, book["symbol"], "等待有效盘口")
            return
        code, stamp = book["symbol"], book["stamp"]
        mark(db, book, ts)
        # Competing workers or a restart must not consume the same depth again.
        if not db.execute(
            """UPDATE marks SET processed=? WHERE symbol=? AND stamp=?
                             AND processed<?""",
            (stamp, code, stamp, stamp),
        ).rowcount:
            return
        rows = db.execute(
            """SELECT o.*,d.reference FROM orders o LEFT JOIN decisions d ON d.order_id=o.id
            WHERE o.symbol=? AND o.status IN ('open','partial')
            AND after_stamp<? AND opens<=? AND closes>? ORDER BY o.account,side,
            CASE WHEN side='buy' THEN -o.price ELSE o.price END,created,o.id""",
            (code, stamp, stamp, stamp),
        ).fetchall()
        # Strategies run independently. Only orders in the same account share depth.
        previous = None
        for row in rows:
            if row["reference"]:
                reference = _parse_price(code, row["reference"])
                if abs(book["last"] - reference) * 100 > reference * 3:
                    _close(db, row, ts, "cancelled", "最新价偏离决策参考价超过 3%，已撤单")
                    continue
            if not market.in_band(book, row["price"]):
                _close(db, row, ts, "cancelled", "超出当日价格范围，已自动撤单")
                continue
            side = row["side"]
            key = row["account"], side
            if key != previous:
                previous = key
                levels = [dict(x) for x in book["asks" if side == "buy" else "bids"]]
            order = dict(row)
            matches = market.take(levels, side, row["price"], row["qty"] - row["filled"])
            if not matches:
                note = "限价未达到" if any(l["qty"] for l in levels) else "等待对手盘"
                db.execute("UPDATE orders SET note=? WHERE id=? AND note<>?", (note, row["id"], note))
            for index, (price, qty) in enumerate(matches):
                if not _fill(db, order, price, qty, stamp, ts):
                    unfilled = dict(matches[index:])
                    for level in levels:
                        level["qty"] += unfilled.get(level["price"], 0)
                    db.execute("UPDATE orders SET note=? WHERE id=?", ("可用资金不足以支付费用", row["id"]))
                    break


def _summary(db, account, selected, trading_day):
    cash, frozen = _balance(db, account)
    realized = db.execute("SELECT realized FROM accounts WHERE id=?", (account,)).fetchone()[0]
    pending = db.execute(
        "SELECT count(*) FROM orders WHERE account=? AND status IN ('open','partial')", (account,)
    ).fetchone()[0]
    rows = db.execute(
        """SELECT p.*,m.price,m.stamp FROM positions p LEFT JOIN marks m USING(symbol)
                         WHERE p.account=? ORDER BY p.symbol""",
        (account,),
    ).fetchall()
    market_value = 0
    positions = []
    for row in rows:
        code, qty, basis = row["symbol"], row["qty"], row["basis"]
        value = qty * row["price"] if row["price"] else basis
        market_value += value
        if selected:
            available, locked = _shares(db, account, code, trading_day)
            positions.append(
                dict(
                    symbol=code,
                    name=row["name"],
                    qty=qty,
                    available=available,
                    frozen=locked,
                    today=qty - available - locked,
                    cost=_money(Decimal(basis) / qty, 4),
                    last=_price(code, row["price"]),
                    value=_money(value),
                    pnl=_money(value - basis),
                    asOf=row["stamp"] or 0,
                )
            )
    equity = cash + market_value
    pnl = equity - INITIAL
    return (
        dict(
            id=account,
            name=ACCOUNTS[account],
            initial=_money(INITIAL),
            cash=_money(cash),
            frozen=_money(frozen),
            available=_money(cash - frozen),
            marketValue=_money(market_value),
            equity=_money(equity),
            pnl=_money(pnl),
            realized=_money(realized),
            unrealized=_money(pnl - realized),
            returnPct=_money(Decimal(pnl) * 100_000 / INITIAL, 4),
            positions=len(rows),
            pending=pending,
        ),
        positions,
    )


def _order(row):
    return dict(
        id=row["id"],
        symbol=row["symbol"],
        name=row["name"],
        side=row["side"],
        price=_price(row["symbol"], row["price"]),
        qty=row["qty"],
        filled=row["filled"],
        average=_money(Decimal(row["gross"]) / row["filled"], 4) if row["filled"] else None,
        fees=_money(row["fees"]),
        frozen=_money(row["frozen"]),
        status=row["status"],
        day=row["day"],
        created=row["created"],
        updated=row["updated"],
        source="codex" if row["job"] else "manual",
        jobId=row["job"],
        expires=row["closes"] if row["job"] else 0,
        note=row["note"],
    )


def _today(db, account, day, gross):
    """Two-sided turnover uses actual fills and a fixed prior close, never live marks."""
    prior = market.previous_trading_day(date.fromisoformat(day))
    close = db.execute("SELECT equity FROM equity_closes WHERE day=? AND account=?", (prior, account)).fetchone()
    if close and close[0] > 0:
        equity, base = close[0], "previous"
    elif not close and not db.execute(
        "SELECT 1 FROM fills WHERE account=? AND day<? LIMIT 1", (account, day)
    ).fetchone():
        equity, base = INITIAL, "initial"
    else:
        equity, base = None, "unavailable"
    return dict(
        day=day, buys=records.buy_count(db, account, day), turnoverAmount=_money(gross),
        turnoverPct=_money(Decimal(gross) * 100_000 / equity) if equity else None, base=base,
    )


def snapshot(db, account, ts, message):
    error = ""
    try:
        session = market.session(ts)
    except ValueError as exc:
        session = dict(day="", opens=0, closes=0, live=False)
        error = str(exc)
    # At 14:57 the next order may already target tomorrow. Today's activity
    # still belongs to today's calendar date and includes every split fill.
    today = market.day(ts)
    activity = {
        row["account"]: (row["gross"], row["sells"])
        for row in db.execute(
            """SELECT account,sum(price*qty) gross,count(DISTINCT order_id) FILTER(WHERE side='sell') sells
               FROM fills WHERE day=? GROUP BY account""", (today,)
        )
    }
    auto = records.summary(db, account, session["day"])
    auto["today"] = _today(db, account, today, activity.get(account, (0, 0))[0])
    accounts = []
    for key in ACCOUNTS:
        summary, details = _summary(db, key, account == key, session["day"] or today)
        summary["todaySellCount"] = activity.get(key, (0, 0))[1]
        accounts.append(summary)
        if key == account:
            positions = details
    orders = [
        _order(r)
        for r in db.execute(
            """SELECT o.*,d.job FROM orders o LEFT JOIN decisions d ON d.order_id=o.id
                 WHERE o.account=:account AND (o.status IN ('open','partial') OR o.id IN ("""
            + records.recent_ids("orders") + ")) ORDER BY o.id DESC",
            dict(account=account),
        )
    ]
    fills = [
        dict(
            id=r["id"],
            orderId=r["order_id"],
            source="codex" if r["job"] else "manual",
            jobId=r["job"],
            symbol=r["symbol"],
            name=r["name"],
            side=r["side"],
            price=_price(r["symbol"], r["price"]),
            qty=r["qty"],
            amount=_money(r["price"] * r["qty"]),
            fees=_money(r["fees"]),
            stamp=r["stamp"],
        )
        for r in db.execute(
            """SELECT f.*,d.job FROM fills f LEFT JOIN decisions d ON d.order_id=f.order_id
                            WHERE f.id IN (""" + records.recent_ids("fills") + ") ORDER BY f.id DESC",
            dict(account=account),
        )
    ]
    ledger = [
        dict(
            id=r["id"],
            orderId=r["order_id"],
            symbol=r["symbol"],
            type=r["type"],
            delta=_money(r["delta"]),
            cash=_money(r["cash"]),
            frozen=_money(r["frozen"]),
            stamp=r["stamp"],
        )
        for r in db.execute("SELECT * FROM ledger WHERE account=? ORDER BY id DESC LIMIT 100", (account,))
    ]
    return dict(
        now=ts,
        account=account,
        accounts=accounts,
        session=session,
        positions=positions,
        orders=orders,
        fills=fills,
        ledger=ledger,
        auto=auto,
        decisions=records.decisions(db, account=account),
        message=message,
        error=error,
    )


def targets(ts):
    """Expire even on a quiet market. No work before the first account visit."""
    if not path().is_file():
        return set(), set()
    with transaction(ts) as db:
        expire(db, ts)
        held = {r[0] for r in db.execute("SELECT DISTINCT symbol FROM positions")}
        fast = {
            r[0] for r in db.execute("SELECT DISTINCT symbol FROM orders WHERE status IN ('open','partial')")
        }
        # Keep a fresh response-time price during the original prompt window,
        # even if a simulated purchase filled before the user could answer.
        fast.update(
            r[0]
            for r in db.execute(
                """SELECT DISTINCT m.symbol FROM message_inbox m
                   JOIN decisions d ON d.job=m.job AND d.symbol=m.symbol
                   JOIN orders o ON o.id=d.order_id
                   WHERE m.expires>? AND NOT m.invalidated AND d.action='buy' AND o.status='filled'""",
                (ts,),
            )
        )
    return held, fast


def refresh(symbol, *, valuation=False):
    """Fetch outside the write lock. A closing reference can only revalue inventory."""
    try:
        book = _fetch(symbol)
    except Unavailable:
        if not valuation:
            with transaction(int(time.time())) as db:
                _waiting(db, symbol, "盘口暂不可用，等待重试")
        return
    now = int(time.time())
    if valuation:
        if book["stamp"] <= now and not book["halted"]:
            with transaction(now) as db:
                mark(db, book, now)
    else:
        process(book, now)
