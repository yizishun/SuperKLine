"""Value one statement snapshot locally, without combining prices from different sessions."""

import asyncio
from datetime import datetime
from decimal import Decimal
from http.client import HTTPException

from tools import cn_quotes


def positions(db, broker):
    """Read both the statement date and its positions in a single SQLite snapshot."""
    records = db.execute(
        """SELECT s.day, h.symbol, h.name, h.currency, h.qty, h.cost, h.price, h.market_value, h.pnl
             FROM (SELECT MAX(end) AS day FROM statements WHERE broker=?) s
        LEFT JOIN holdings h ON h.as_of=s.day AND h.broker=? ORDER BY h.symbol""", (broker, broker)
    ).fetchall()
    rows = []
    for _, symbol, name, currency, qty, cost, price, value, pnl in records:
        if symbol is None:
            continue
        if currency != "CNY":
            raise ValueError("Mixed currencies")
        rows.append(dict(symbol=symbol, name=name, qty=qty, cost=Decimal(cost), price=Decimal(price),
                         value=Decimal(value), pnl=Decimal(pnl)))
    return records[0][0], rows


async def quotes(rows):
    # Only public security codes leave the local server, one at a time per worker.
    pending = iter(r["symbol"] for r in rows)
    found = {}

    async def worker():
        for symbol in pending:
            try:
                snap = await asyncio.to_thread(cn_quotes.fetch_book, symbol)
                if snap["symbol"] == symbol and snap["last"]:
                    found[symbol] = snap
            except (OSError, HTTPException, ValueError, OverflowError, TypeError, KeyError, IndexError):
                continue

    try:
        await asyncio.wait_for(asyncio.gather(*(worker() for _ in range(min(len(rows), 6)))), timeout=12)
    except asyncio.TimeoutError:
        pass
    return found


def summarize(day, rows, found):
    """Reprice the broker's reported P/L by the market value change since the statement."""
    ticks = [found[r["symbol"]] for r in rows if r["symbol"] in found]
    dates = {tick["as_of"][:10] for tick in ticks}
    live = len(ticks) == len(rows) and len(dates) == 1 and min(dates) >= day
    stamp = max(tick["as_of"] for tick in ticks) if live else None
    earliest = min(tick["as_of"] for tick in ticks) if live else None
    today = datetime.now(cn_quotes.ZONE).date().isoformat()
    delayed = any(tick.get("status") in {"非当日快照", "报价延迟"} for tick in ticks)
    items = []
    total = profit = daily = prior = Decimal(0)
    for row in rows:
        tick = found[row["symbol"]] if live else None
        price = Decimal(str(tick["last"])) if tick else row["price"]
        previous = Decimal(str(tick["previous"])) if tick and tick.get("previous") else None
        value = row["qty"] * price if live else row["value"]
        pnl = row["pnl"] + value - row["value"]
        total += value
        profit += pnl
        movement = None
        if previous:
            movement = row["qty"] * (price - previous)
            daily += movement
            prior += row["qty"] * previous
        items.append(dict(symbol=row["symbol"], name=row["name"], qty=row["qty"], cost=str(row["cost"]),
                          price=float(price), value=float(value), pnl=float(pnl),
                          dayPnl=float(movement) if movement is not None else None,
                          change=float(100 * (price / previous - 1)) if previous else None))
    for item in items:
        item["weight"] = item["value"] * 100 / float(total) if total else None
    complete = prior > 0 and all(item["dayPnl"] is not None for item in items)
    return dict(as_of=day, quoteTime=stamp, quoteFrom=earliest, today=live and stamp[:10] == today,
                delayed=live and delayed, total=float(total), pnl=float(profit),
                dayPnl=float(daily) if complete else None, change=float(100 * daily / prior) if complete else None,
                items=sorted(items, key=lambda r: -r["value"]))


def exposure_items(rows, prices):
    """Use the exact prices displayed in this tab. Never take names or quantities from the client."""
    if prices is not None:
        if not isinstance(prices, dict) or prices.keys() != {r["symbol"] for r in rows}:
            raise ValueError("Mismatched positions")
        if any(type(price) not in (int, float) or not 0 < price < 1e12 for price in prices.values()):
            raise ValueError("Invalid price")
    return [dict(symbol=r["symbol"], name=r["name"],
                 value=float(r["value"] if prices is None else r["qty"] * Decimal(str(prices[r["symbol"]]))))
            for r in rows]
