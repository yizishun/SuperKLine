"""Daily, fee-inclusive paths from actual automatic fills. All internal amounts in mills."""

from collections import defaultdict
from datetime import date, datetime, timedelta
import json

import paper_store as paper
import paper_evidence as evidence


def _account(key, days, fills, closes, prices, manual):
    cash = paper.INITIAL
    active = {}
    values = [cash]
    closed = []
    costs = []
    invalid = False
    for i, day in enumerate(days[1:], 1):
        fees = 0
        for r in fills.get(day, ()):
            symbol = r["symbol"]
            qty = r["qty"] * (1 if r["side"] == "buy" else -1)
            pos = active.setdefault(symbol, dict(qty=0, cost=0, since=i))
            if pos["qty"] + qty < 0:
                # A manual purchase funded this sale. Never invent an AI short.
                invalid = True
                continue
            cost = qty * r["price"] + r["fees"]
            cash -= cost
            fees += r["fees"]
            pos["qty"] += qty
            pos["cost"] += cost
            if not pos["qty"]:
                closed.append(dict(day=day, pnl=-pos["cost"], days=i - pos["since"]))
                del active[symbol]
        equity = closes.get((key, day)) if not manual else None
        if equity is None and all((s, day) in prices for s in active):
            equity = cash + sum(p["qty"] * prices[s, day] for s, p in active.items())
        if not active:
            equity = cash
        values.append(None if invalid else equity)
        costs.append(fees)
    last = values[-1]
    return dict(
        id=key,
        name=paper.ACCOUNTS[key],
        values=values,
        fees=costs,
        closed=closed,
        used=round(100 * (1 - cash / last), 3) if last else None,
        manual=manual,
        invalid=invalid,
        positions=[dict(symbol=s, qty=p["qty"], close=prices.get((s, days[-1]))) for s, p in active.items()],
    )


def build(ts, until=None, *, daily=False):
    now = datetime.fromtimestamp(ts, evidence.ZONE)
    end = until or now.date()
    if not until and ts < evidence.close_at(end)[0] - 5 * 3600 - 1800:
        end -= timedelta(days=1)
    if not paper.path().is_file():
        return None
    with paper.transaction(ts, read_only=True) as db:
        origins = [
            r[0]
            for r in db.execute(
                """SELECT min(day) FROM equity_closes UNION ALL
             SELECT min(day) FROM fills UNION ALL SELECT date(min(stamp),'unixepoch','+8 hours')
             FROM ledger WHERE type='initial'"""
            )
            if r[0]
        ]
        if not origins:
            return None
        first = date.fromisoformat(min(origins))
        trading = list(evidence.sessions(first, end))
        if not trading:
            return None
        before = list(
            evidence.sessions(first - timedelta(days=31), date.fromisoformat(trading[0]) - timedelta(days=1))
        )
        days = [before[-1] if before else None] + trading
        closes = {
            (r["account"], r["day"]): r["equity"]
            for r in db.execute("SELECT * FROM equity_closes WHERE day<=?", (days[-1],))
        }
        fills = defaultdict(lambda: defaultdict(list))
        manual = set()
        today = []
        for r in db.execute(
            """SELECT f.*,d.job,d.reason,d.invalid_if,d.version,d.price AS proposed
            FROM fills f LEFT JOIN decisions d ON d.order_id=f.order_id WHERE f.day<=? ORDER BY f.id""",
            (days[-1],),
        ):
            if r["job"] is None:
                manual.add(r["account"])
                continue
            fills[r["account"]][r["day"]].append(r)
            if r["day"] == days[-1]:
                today.append(dict(r))
        prices = {}
        levels = {c: {} for c, _ in evidence.INDEXES}
        for code, d, raw in db.execute(
            "SELECT symbol,day,details FROM study_prices WHERE day<=?", (days[-1],)
        ):
            value = json.loads(raw)["close"]
            if code in levels:
                levels[code][d] = value
            else:
                prices[code, d] = round(1000 * value)
        intraday = not daily and days[-1] == now.date().isoformat() and ts < evidence.close_at(end)[0] + 60
        if intraday:
            for symbol, stamp, price in db.execute("SELECT symbol,stamp,price FROM marks"):
                if stamp <= ts and paper.market.day(stamp) == days[-1]:
                    prices[symbol, days[-1]] = price
        missing = {s for s in {f["symbol"] for f in today} if (s, days[-1]) not in prices} if daily else set()
    needed = [
        c
        for c in levels
        if days[-1] not in levels[c] or days[-2] not in levels[c] or (not daily and days[0] not in levels[c])
    ]
    for code, data in evidence.fetch(needed + sorted(missing), ts).items():
        for d, row in data.items():
            if d <= days[-1]:
                if code in levels:
                    levels[code].setdefault(d, row["close"])
                else:
                    prices.setdefault((code, d), round(1000 * row["close"]))
    strategies = [_account(k, days, fills[k], closes, prices, k in manual) for k in paper.ACCOUNTS]
    indices = [dict(id=c, name=n, values=[levels[c].get(d) for d in days]) for c, n in evidence.INDEXES]
    result = dict(days=days, strategies=strategies, indices=indices, intraday=intraday)
    if daily:
        for f in today:
            f["close"] = prices.get((f["symbol"], days[-1]))
        result["fills"] = today
    return result


def snapshot(ts):
    return dict(now=ts, comparison=build(ts))
