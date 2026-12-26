"""Public Shanghai/Shenzhen sector summaries and comparable company metrics."""

import asyncio
import time
from datetime import date
from statistics import median

import company
import market
import sector_trend

_cache = {}
_pending = {}
_FIELDS = dict(revenueYoY="TOTALOPERATEREVETZ", profitYoY="PARENTNETPROFITTZ",
               margin="XSMLL", roe="ROEJQ")


async def _load(fn, *args, refresh=False):
    # Cache only public data, keyed by the actual session and/or report period.
    # Switching symbols in one industry should not re-fetch the whole universe.
    key = (fn, *args)
    saved = _cache.get(key)
    if not refresh and saved and time.monotonic() - saved[0] < 1800:
        return saved[1], False
    task = _pending.get(key)
    if not task:
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        _pending[key] = task
        task.add_done_callback(lambda _: _pending.pop(key, None))
    try:
        data = await asyncio.shield(task)
    except market._ERRORS:
        if saved:
            return saved[1], True
        raise
    if len(_cache) >= 32 and key not in _cache:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (time.monotonic(), data)
    return data, False


def _valuations(day):
    cols = "SECUCODE,TRADE_DATE,BOARD_NAME,BOARD_CODE,PE_TTM,PB_MRQ"
    doc = company._query(market._REPORT, f"(TRADE_DATE='{day}')", "SECUCODE", 8500, columns=cols)
    values = {}
    for row in market._rows(doc):
        symbol = market._symbol(row)
        if not symbol:
            continue
        if symbol in values or row["TRADE_DATE"][:10] != day:
            raise ValueError("Mismatched sector valuation")
        values[symbol] = dict(industry=company._text(row.get("BOARD_NAME")),
                              board=company._text(row.get("BOARD_CODE")),
                              pe=company._number(row.get("PE_TTM")), pb=company._number(row.get("PB_MRQ")))
    return values


def _reports(period, day):
    condition = f"""(REPORT_DATE='{period}')(NOTICE_DATE<='{day}')(CURRENCY="CNY")(SECUCODE<"700000")"""
    cols = "SECUCODE,REPORT_DATE,NOTICE_DATE,CURRENCY," + ",".join(_FIELDS.values())
    doc = company._query("RPT_F10_FINANCE_MAINFINADATA", condition, "SECUCODE", 8500, columns=cols)
    values = {}
    for row in market._rows(doc, empty=True):
        symbol = market._symbol(row)
        if not symbol:
            continue
        notice = company._date(row.get("NOTICE_DATE"))
        if not notice or notice > day or row.get("CURRENCY") != "CNY" or row["REPORT_DATE"][:10] != period:
            raise ValueError("Unexpected statement period")
        if symbol in values:
            raise ValueError("Duplicate financial statement")
        metrics = {key: company._number(row.get(field)) for key, field in _FIELDS.items()}
        if any(value is not None for value in metrics.values()):
            values[symbol] = metrics
    return values


async def _financials(day, members, refresh):
    # In April the newest quarter and the preceding annual report can both
    # be incomplete. Select one period for the group, never per-company.
    end = date.fromisoformat(day)
    index = end.year * 4 + (end.month - 1) // 3
    best = None
    for i in range(index - 1, index - 4, -1):
        year, quarter = divmod(i, 4)
        period = str(year) + ("-03-31", "-06-30", "-09-30", "-12-31")[quarter]
        values, stale = await _load(_reports, period, day, refresh=refresh)
        matched = {s: values[s] for s in members if s in values}
        if matched and (not best or len(matched) > len(best[1])):
            best = period, matched, stale
        if len(matched) >= .8 * len(members):
            break
    if not best:
        raise ValueError("No comparable financial statements")
    return best


def _summary(snapshot, industry):
    sectors = [r for r in snapshot["industries"] if r["name"] != "未分类"]
    group = next((r for r in sectors if r["name"] == industry), None)
    if not group:
        raise ValueError("Unclassified stock")
    changes = [r["change"] for r in sectors if r["change"] is not None]
    rank = 1 + sum(v > group["change"] for v in changes) if group["change"] is not None else None
    return dict(group, rank=rank, rankCount=len(changes), pe=None, pb=None, peCount=0, pbCount=0)


async def fetch(symbol, refresh=False, page="overview"):
    """Expose the same daily quotes as the market view; load peer ratios only on demand."""
    if page not in ("overview", "peers") or not isinstance(symbol, str) or not company._STOCK.fullmatch(symbol):
        return {"ok": False}
    try:
        snapshot = await asyncio.to_thread(market.snapshot, "day", refresh=refresh)
        industry = next((r["industry"] for r in snapshot["stocks"] if r["symbol"] == symbol), "")
        summary = _summary(snapshot, industry)
    except market._ERRORS:
        return {"ok": False}
    rows = [dict(symbol=r["symbol"], name=r["name"], close=r["close"], cap=r["cap"], change=r["change"],
                 pe=None, pb=None) for r in snapshot["stocks"] if r["industry"] == industry]
    members = {r["symbol"] for r in rows}
    day = snapshot["date"]
    # Intraday values use the last published multiples, not estimates from
    # potentially ex-dividend prices.
    valuation_day = snapshot["baseDate"] if snapshot["live"] else day
    result = dict(ok=True, symbol=symbol, industry=industry, board="", date=day,
                  time=snapshot["time"], live=snapshot["live"], source=snapshot["source"], stale=snapshot["stale"],
                  summary=summary, valuationDate="", rows=rows, failed=[])

    async def valuation():
        values, stale = await _load(_valuations, valuation_day, refresh=refresh)
        current = values[symbol]
        if current["industry"] != industry or any(
                s in values and (values[s]["industry"], values[s]["board"]) != (industry, current["board"])
                for s in members):
            raise ValueError("Inconsistent classification")
        result.update(board=current["board"], valuationDate=valuation_day)
        result["stale"] |= stale
        for key in ("pe", "pb"):
            for row in rows:
                row[key] = values.get(row["symbol"], {}).get(key)
            sample = [r[key] for r in rows if r[key] is not None and r[key] > 0]
            summary[key] = median(sample) if sample else None
            summary[key + "Count"] = len(sample)

    async def financials():
        period, metrics, stale = await _financials(day, members, refresh)
        result.update(reportDate=period, reportCount=len(metrics))
        result["stale"] |= stale
        for row in rows:
            row.update(metrics.get(row["symbol"], {}))

    async def year():
        # Match the chart's exact completed sessions and compounded daily returns.
        if not result["board"]:
            raise ValueError("No industry identifier")
        annual = await sector_trend.annual(result["board"], refresh=refresh)
        if not annual["ok"]:
            raise ValueError("No annual sector history")
        start, end = company._date(annual["baseDate"]), company._date(annual["date"])
        changes = annual["changes"]
        if not start or start >= end or not isinstance(changes, dict):
            raise ValueError("Invalid annual period")
        result.update(yearBaseDate=start, yearDate=end)
        result["stale"] |= annual["stale"]
        for row in rows:
            row["yearChange"] = changes.get(row["symbol"])

    async def load(*sections):
        for section in sections:
            try:
                await section()
            except market._ERRORS:
                result["failed"].append(section.__name__)

    if page == "peers":
        result.update(reportDate="", reportCount=0, yearBaseDate="", yearDate="")
        for row in rows:
            row.update(dict.fromkeys(_FIELDS), yearChange=None)
        await asyncio.gather(load(valuation, year), load(financials))
    else:
        await load(valuation)
    return result
