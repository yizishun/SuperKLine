"""Futu industry indices and same-market stock peers for the local portfolio."""

import asyncio
import math
import time
import zlib
from collections import OrderedDict
from datetime import datetime
from http.client import HTTPException

import foreign_book
import foreign_peer_reports
import foreign_trend
from futu_client import FutuError, _PLATE, market_code, request

_CACHE = OrderedDict()
_JOBS = {}
_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError,
           IndexError, OverflowError, EOFError, zlib.error)
_MAX_REPORTS = 240


async def _load(key, loader, ttl, refresh, result):
    """Keep only processed public data in memory and coalesce simultaneous reads."""
    saved = _CACHE.get(key)
    if not refresh and saved and time.monotonic() - saved[0] < ttl:
        _CACHE.move_to_end(key)
        return saved[1]
    job = _JOBS.get(key)
    if not job:
        job = asyncio.create_task(asyncio.to_thread(loader))
        _JOBS[key] = job
        job.add_done_callback(lambda _: _JOBS.pop(key, None))
    try:
        data = await asyncio.shield(job)
    except _ERRORS:
        if saved and time.monotonic() - saved[0] < 86400:
            result["stale"] = True
            return saved[1]
        raise
    _CACHE[key] = (time.monotonic(), data)
    _CACHE.move_to_end(key)
    if len(_CACHE) > 96:
        _CACHE.popitem(last=False)
    return data


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _number(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Invalid snapshot")
    return value


def _percent(price, base):
    if price and base and price > 0 and base > 0:
        return _number((price / base - 1) * 100)


def _board(value, market):
    return isinstance(value, str) and value.startswith(market + ".") and bool(_PLATE.fullmatch(value))


def _owner(code):
    market = code[:2]
    sectors = request("owner-plate", code)["sectors"]
    if not isinstance(sectors, list):
        raise ValueError("Invalid sector list")
    industries, concepts = {}, set()
    for r in sectors:
        name = _text(r.get("plate_sc_name")) or _text(r.get("plate_name"))
        if not name or not _board(r.get("plate_code"), market):
            continue
        if r.get("plate_type") == "INDUSTRY":
            industries[r["plate_code"]] = name
        if r.get("plate_type") == "CONCEPT":
            concepts.add(name)
    if len(industries) == 1:
        board, industry = next(iter(industries.items()))
    else:
        # Owner-plate can omit an industry for securities with many themes.
        # Resolve Futu's primary valuation industry, never a similarly named theme.
        doc = request("valuation", code, valuation_type=1, interval_type=1)
        info = doc.get("plate_distribution") or {}
        board = info.get("plate")
        industry = _text(info.get("plate_sc_name")) or _text(info.get("plate_name"))
        if (not _board(board, market) or not industry or (industries and board not in industries)
                or doc.get("symbol", code) != code):
            return None
    return dict(board=board, industry=industry, concepts=sorted(concepts))


def _stamp(row):
    zone = foreign_book._MARKETS[row["code"][:2]][0]
    stamp = foreign_book._stamp(row["update_time"], datetime.now(zone))
    if stamp.date().isoformat() != row.get("data_date"):
        raise ValueError("Mismatched snapshot date")
    return stamp.strftime("%H:%M:%S")


def _snapshots(codes):
    """Validate membership independently of the order of the batch response."""
    result = {}
    codes = sorted(set(codes))
    for i in range(0, len(codes), 400):
        batch = tuple(codes[i:i+400])
        rows = request("snapshots", batch)["snapshot_list"]
        expected = set(batch)
        for row in rows:
            code = row["code"]
            if code not in expected or code in result:
                raise ValueError("Unexpected snapshot identity")
            result[code] = row
    return result


def _boards(market):
    plates = request("plate-list", market)["plate_list"]
    codes = [r["code"] for r in plates]
    if (not 0 < len(codes) <= 1000 or len(set(codes)) != len(codes)
            or not all(_board(code, market) for code in codes)):
        raise ValueError("Invalid market industry list")
    summaries = {}
    for board, row in _snapshots(codes).items():
        if row.get("plate_valid") is not True:
            continue
        try:
            counts = [row[key] for key in ("index_raise_count", "index_equal_count", "index_fall_count")]
            if any(type(n) is not int or n < 0 for n in counts):
                continue
            summaries[board] = dict(
                time=_stamp(row), date=row["data_date"],
                change=_percent(_number(row["last_price"]), _number(row["prev_close_price"])),
                cap=foreign_book._number(row.get("total_market_val")) or None,
                amount=foreign_book._number(row.get("turnover")),
                pe=_number(row.get("pe_ttm_ratio")) or None, pb=_number(row.get("pb_ratio")) or None,
                count=sum(counts), up=counts[0], flat=counts[1], down=counts[2])
        except (KeyError, ValueError, OverflowError, OSError):
            continue
    if not summaries:
        raise ValueError("No industry data")
    return summaries


def _summary(boards, board):
    row = boards[board]
    comparable = [p["change"] for p in boards.values() if p["date"] == row["date"] and p["change"] is not None]
    rank = 1 + sum(v > row["change"] for v in comparable) if row["change"] is not None else None
    return dict(row, rank=rank, rankCount=len(comparable))


def _members(board):
    market = board[:2]
    codes, seen, cursors, cursor, total = [], set(), set(), {}, None
    for _ in range(4):
        response = request("plate-stock", board, **cursor)
        page = response["pagination"]
        if total is None:
            total = page["total"]
        if type(total) is not int or not 0 < total <= 4000 or page["total"] != total:
            raise ValueError("Invalid industry size")
        for row in response["data"]["stock_list"]:
            code = row["code"]
            if code in seen or not code.startswith(market + "."):
                raise ValueError("Unexpected constituent")
            seen.add(code)
            if row.get("stock_type") != "STOCK":
                continue
            try:
                canonical = market_code(code[3:] + "." + market)
            except FutuError:
                continue
            if canonical == code and not _board(code, market):
                codes.append(code)
        if page["has_more"] is False:
            if len(seen) != total or not codes:
                raise ValueError("Incomplete constituents")
            return sorted(codes)
        token = page.get("next_key")
        if not isinstance(token, str) or not token or len(token.encode()) > 1000 or token in cursors:
            break
        cursors.add(token)
        cursor = dict(next_key=token)
    raise ValueError("Incomplete constituents")


def _stock(row):
    code = row["code"]
    if row.get("equity_valid") is not True:
        raise ValueError("Not an equity")
    price = foreign_book._number(row.get("last_price")) or None
    roe = _number(row.get("ey_ratio"))
    return dict(symbol=code[3:] + "." + code[:2], name=_text(row.get("sc_name")) or _text(row.get("name")) or code[3:],
                currency=foreign_book._currency(code), date=row["data_date"], time=_stamp(row),
                cap=foreign_book._number(row.get("total_market_val")) or None, close=price,
                change=_percent(price, _number(row.get("prev_close_price"))),
                trailing=_percent(price, _number(row.get("close_price_250day"))),
                pe=_number(row.get("pe_ttm_ratio")) or None, pb=_number(row.get("pb_ratio")) or None,
                roe=_number(roe * 100) if roe else None, dividend=_number(row.get("dividend_ratio_ttm")) or None)


def _quotes(board):
    members = _members(board)
    rows = {}
    for code, item in _snapshots(members).items():
        try:
            rows[code] = _stock(item)
        except (ValueError, KeyError, OverflowError, OSError):
            continue
    if not rows:
        raise ValueError("Missing peer snapshots")
    return rows, len(members)


def _single(code):
    data = request("snapshot", code)
    row = foreign_book._one(data["snapshot_list"], code)
    return _stock(row) if row.get("equity_valid") is not False else None


async def fetch(symbol, *, page, board=None, refresh=False):
    """Resolve the industry on this host; no client-supplied list of tickers or URLs."""
    if not isinstance(symbol, str) or page not in ("overview", "trend", "peers"):
        return {"ok": False}
    result = dict(symbol=symbol, page=page, stale=False)
    try:
        code = market_code(symbol)
        market = code[:2]
        if _board(code, market):
            return {"ok": False}
        result.update(market=market, currency="HKD" if market == "HK" else "USD")
        async def read(key, loader, ttl):
            return await _load(key, loader, ttl, refresh, result)
        owner = await read(("owner", code), lambda: _owner(code), 3600)
        if not owner:
            return dict(result, ok=False, error="unclassified")
        sector = owner["board"]
        if board is not None and board != sector:
            return dict(result, ok=False, error="reclassified")
        result.update(owner)
        if page in ("trend", "overview"):
            stock = await read(("stock", code), lambda: _single(code), 60)
            if not stock:
                return dict(result, ok=False, error="unclassified")
        if page == "trend":
            trend = await read(("trend", code, sector), lambda: foreign_trend.fetch(symbol, sector), 900)
            return dict(result, ok=True, **trend)
        if page == "overview":
            boards = await read(("industries", market), lambda: _boards(market), 60)
            summary = _summary(boards, sector)
            return dict(result, ok=True, summary=summary, stock=stock,
                        date=summary["date"], time=summary["time"])

        items, total = await read(("peers", sector), lambda: _quotes(sector), 60)
        anchor = items.get(code) or await read(("stock", code), lambda: _single(code), 60)
        if not anchor:
            return dict(result, ok=False, error="unclassified")
        # Separate secondary trading counters. Never compare mixed currencies as one cap ranking.
        peers = sorted((r for c, r in items.items() if c != code and r["currency"] == result["currency"]),
                       key=lambda r: -(r["cap"] or 0))
        rows = [anchor, *peers]
        selection = tuple(r["symbol"] for r in rows[:_MAX_REPORTS])
        try:
            reports = await read(("reports", selection), lambda: foreign_peer_reports.fetch(selection), 21600)
        except _ERRORS:
            reports = {}
        return dict(result, ok=True, rows=[dict(r, **reports.get(r["symbol"], {})) for r in rows],
                    date=anchor["date"], time=anchor["time"], unavailable=total-len(items),
                    reportCount=len(reports), reportLimit=_MAX_REPORTS,
                    reportDate=reports.get(symbol, {}).get("reportDate"))
    except _ERRORS as exc:
        error = {401: "login", 403: "denied", 429: "rate"}.get(getattr(exc, "status", None), "unavailable")
        return dict(result, ok=False, error=error)
