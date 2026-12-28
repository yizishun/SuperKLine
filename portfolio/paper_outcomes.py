"""Read-only measurements from the local simulator. No market requests, no order mutation."""

from collections import defaultdict, deque
from datetime import date, timedelta
from functools import lru_cache
import json

import paper_store as store
import paper_evidence as evidence
import paper_messages as messages

HORIZONS = (1, 5, 20)
DELAYS = (0, 1, 5, 15)


def pct(end, base):
    if end is not None and base:
        return round((end / base - 1) * 100, 6)


@lru_cache(maxsize=2048)
def period(day, horizon):
    start = date.fromisoformat(day)
    dates = list(evidence.sessions(start + timedelta(days=1), start + timedelta(days=65)))
    if len(dates) < horizon:
        return (), None
    end = dates[horizon - 1]
    return tuple(dates[:horizon]), evidence.close_at(date.fromisoformat(end))[0]


def _fills(rows):
    """Allocate net proceeds once, FIFO within one account and security, including partial sales."""
    lots = defaultdict(deque)
    orders = {}
    for f in rows:
        code = f["account"], f["symbol"]
        qty = f["qty"]
        is_buy = f["side"] == "buy"
        amount = qty * f["price"] + (f["fees"] if is_buy else -f["fees"])
        item = orders.setdefault(f["order_id"], dict(day=f["day"], qty=0, net=0, exits=[]))
        item["qty"] += qty
        item["net"] += amount
        if is_buy:
            lots[code].append([item, qty])
            continue
        while qty and lots[code]:
            buy, left = lots[code][0]
            used = min(left, qty)
            value = amount if used == qty else (amount * used + qty // 2) // qty
            buy["exits"].append((f["day"], used, value, not f["automated"]))
            qty -= used
            amount -= value
            if left == used:
                lots[code].popleft()
            else:
                lots[code][0][1] -= used
    return orders


def _returns(order, dates, prices, symbol):
    """Value unsold shares at the close. Actual fills already include trading costs."""
    qty = order["qty"]
    base = order["net"]
    exits = deque(order["exits"])
    cash = 0
    peak = base
    draw = 0
    result = None
    for day in (order["day"], *dates):
        while exits and exits[0][0] <= day:
            _, units, paid, manual = exits.popleft()
            if manual:
                return None, None, "manual"
            qty -= units
            cash += paid
        price = prices.get((symbol, day))
        if qty and not price:
            draw = result = None
            continue
        value = cash + qty * (price or 0)
        peak = max(peak, value)
        if draw is not None:
            draw = min(draw, pct(value, peak))
        result = pct(value, base)
    return result, draw, "done" if result is not None else "missing"


def _kind(r, fill):
    if not r["order_id"]:
        return "hold" if r["action"] == "hold" and not r["note"] else "blocked"
    if not fill:
        return "unfilled"
    return r["action"]


class Ledger:
    def __init__(self, db, ts):
        self.now = ts
        self.fills = _fills(
            db.execute(
                """SELECT f.*,d.id AS automated FROM fills f LEFT JOIN decisions d
                      ON d.order_id=f.order_id WHERE f.recorded<=? ORDER BY f.id""",
                (ts,),
            )
        )
        self.prices = {
            (r["symbol"], r["day"]): round(json.loads(r["details"])["close"] * 1000)
            for r in db.execute("SELECT * FROM study_prices WHERE captured<=?", (ts,))
        }
        self.orders = [
            dict(r)
            for r in db.execute(
                """SELECT d.id,d.job,d.symbol,d.account,d.stamp,d.version,
              d.note,d.action,d.operation,d.order_id,o.day orderDay,o.price,o.qty,o.status,o.updated,o.closes,c.day,
              m.reference,m.invalidated,m.id AS message
              FROM decisions d JOIN study_cases c ON c.job=d.job AND c.symbol=d.symbol
              LEFT JOIN orders o ON o.id=d.order_id
              LEFT JOIN message_inbox m ON m.job=d.job AND m.symbol=d.symbol
              WHERE d.stamp<=? ORDER BY d.stamp DESC,d.id DESC""",
                (ts,),
            )
        ]
        self.predictions = {
            (r["decision"], r["horizon"]): json.loads(r["data"])
            for r in db.execute("SELECT * FROM study_forecasts WHERE stamp<=?", (ts,))
        }
        self.books = {}
        self.messages = {}
        self.replies = defaultdict(list)

    def extra(self, db):
        self.books = {
            (r["job"], r["symbol"], r["minutes"]): dict(r)
            for r in db.execute(
                """SELECT b.* FROM study_books b WHERE EXISTS(SELECT 1 FROM decisions d
              WHERE d.job=b.job AND d.symbol=b.symbol AND d.order_id IS NOT NULL AND d.action='buy')"""
            )
        }
        self.messages = {
            r["id"]: messages._state(r, self.now) for r in db.execute(messages._SELECT + " WHERE m.has_buy")
        }
        for r in db.execute("SELECT * FROM message_replies WHERE stamp<=? ORDER BY revision", (self.now,)):
            self.replies[r["message"]].append(dict(r))

    def path(self, code, day, horizon, benchmark):
        dates, end = period(day, horizon)
        if end is None:
            return dict(end="", status="calendar", move=None, relative=None)
        state = "pending" if self.now < end else "missing"
        move = relative = None
        if self.now >= end:
            move = pct(self.prices.get((code, dates[-1])), self.prices.get((code, day)))
            index = pct(self.prices.get((benchmark, dates[-1])), self.prices.get((benchmark, day)))
            if move is not None:
                state = "done"
                if index is not None:
                    relative = round(move - index, 6)
        return dict(end=dates[-1], status=state, move=move, relative=relative)

    def result(self, r, horizon, benchmark):
        fill = self.fills.get(r["order_id"])
        start = fill["day"] if fill else r["orderDay"] or r["day"]
        kind = _kind(r, fill)
        item = dict(
            id=r["id"],
            job=r["job"],
            symbol=r["symbol"],
            account=r["account"],
            stamp=r["stamp"],
            version=r["version"],
            kind=kind,
            start=start,
            net=None,
            draw=None,
            edge=None,
            qty=fill["qty"] if fill else 0,
            action=r["action"],
            forecast=self.predictions.get((r["id"], horizon)),
            **self.path(r["symbol"], start, horizon, benchmark)
        )
        if item["status"] in ("calendar", "pending"):
            return item
        if kind == "buy":
            dates, _ = period(start, horizon)
            item["net"], item["draw"], item["status"] = _returns(fill, dates, self.prices, r["symbol"])
        elif kind == "sell":
            price = self.prices.get((r["symbol"], item["end"]))
            if price:
                # Positive means a net sale beat keeping the same units marked to the cutoff.
                item.update(edge=pct(fill["net"], fill["qty"] * price), status="done")
        return item

    def delayed(self, r, delay, end):
        b = self.books.get((r["job"], r["symbol"], delay))
        if not b:
            return "missing", None, None
        if b["status"] == "pending":
            # Polling may have been paused before the worker marked this window as missed.
            return ("pending" if self.now <= b["due"] + 30 else "missing"), None, None
        if b["status"] != "sample":
            return ("closed" if b["status"] == "closed" else "missing"), None, None
        stamp = b["quote_stamp"]
        if not stamp or not b["due"] <= stamp <= b["due"] + 30 or b["captured"] > self.now:
            return "missing", None, None
        book = json.loads(b["book"])
        invalid = (
            r["invalidated"]
            and r["invalidated"] <= stamp
            or stamp >= r["closes"]
            or (r["status"] == "cancelled" and r["updated"] <= stamp)
            or (r["reference"] and abs(book["last"] - r["reference"]) * 100 > 3 * r["reference"])
        )
        if invalid:
            return "invalid", None, None
        # Compare the original order size against each single recorded ask ladder.
        wanted = r["qty"]
        cost = 0
        for level in book["asks"]:
            if level["price"] > r["price"]:
                break
            qty = min(wanted, level["qty"])
            wanted -= qty
            cost += qty * level["price"]
        if wanted:
            return ("partial" if cost else "missed"), None, None
        price = self.prices.get((r["symbol"], end))
        change = pct(price * r["qty"], cost + store.fees(cost)) if price else None
        return "available", change, cost / r["qty"]


def read(ts, *, full=False):
    if not store.path().is_file():
        return None
    with store.transaction(ts, read_only=True) as db:
        data = Ledger(db, ts)
        if full:
            data.extra(db)
    return data
