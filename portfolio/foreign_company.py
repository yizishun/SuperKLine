"""Read-only, per-listing company pages for the local HK and US portfolio view."""

import asyncio
import time
import zlib
from collections import OrderedDict
from datetime import datetime
from http.client import HTTPException

import foreign_book
import foreign_financials
import foreign_fund_quotes
import foreign_funds
import foreign_ownership
import foreign_profile
import foreign_related
import foreign_valuation
from futu_client import FutuError, market_code, request

_CACHE = OrderedDict()
_INFLIGHT = {}
_TTL = {"caps": 900, "profile": 21600, "reports": 21600, "history": 900,
        "ownership": 21600, "related": 3600, "fund": 3600}
_ERRORS = (OSError, HTTPException, EOFError, zlib.error, ValueError, KeyError,
           TypeError, AttributeError, IndexError, OverflowError)


def _snapshot(symbol):
    """Futu market cap and dividends are quoted in the listing's trading currency."""
    code = market_code(symbol)
    doc = request("snapshot", code)
    row = foreign_book._one(doc.get("snapshot_list"), code)
    if row.get("equity_valid") is False:
        if row.get("trust_valid") is True:
            zone = foreign_book._MARKETS[code.partition(".")[0]][0]
            day = foreign_book._stamp(row["update_time"], datetime.now(zone)).date().isoformat()
            if row.get("data_date") != day:
                raise ValueError("Mismatched fund date")
            name = row.get("sc_name") or row.get("name")
            return dict(equity=False, fund=True, date=day, name=name if isinstance(name, str) else symbol)
        return {"equity": False}
    if row.get("equity_valid") is not True:
        raise ValueError("No equity classification")
    zone = foreign_book._MARKETS[code.partition(".")[0]][0]
    now = datetime.now(zone)
    day = foreign_book._stamp(row["update_time"], now).date().isoformat()
    if row.get("data_date") != day:
        raise ValueError("Mismatched snapshot date")
    listed = row.get("listing_date")
    # Listing dates can be earlier than 2000, unlike quote timestamps.
    listing = datetime.fromtimestamp(listed / 1000, zone) if type(listed) is int and listed else None
    name = row.get("sc_name") or row.get("name")
    return dict(equity=True, date=day, currency=foreign_book._currency(code),
                name=name if isinstance(name, str) else "",
                listed=listing.date().isoformat() if listing and listing <= now else "",
                total=foreign_book._number(row.get("total_market_val")) or None,
                floating=foreign_book._number(row.get("circular_market_val")) or None,
                dividend=foreign_book._number(row.get("dividend_ttm")) or None,
                yieldPct=foreign_book._number(row.get("dividend_ratio_ttm")) or None)


async def _read(symbol, key, loader, refresh, result):
    # The event loop owns the bounded cache. Share requests between tabs but
    # never share data between listings, even for the same underlying company.
    identity = (symbol, key)
    saved = _CACHE.get(identity)
    if not refresh and saved and time.monotonic() - saved[0] < _TTL[key]:
        _CACHE.move_to_end(identity)
        return saved[1]
    job = _INFLIGHT.get(identity)
    if job is None:
        job = asyncio.create_task(asyncio.to_thread(loader, symbol))
        _INFLIGHT[identity] = job
        job.add_done_callback(lambda _: _INFLIGHT.pop(identity, None))
    try:
        value = await asyncio.shield(job)
    except _ERRORS as exc:
        if isinstance(exc, FutuError) and exc.status == 401:
            result["needsLogin"] = True
        elif isinstance(exc, FutuError) and exc.status in (403, 429):
            result["quoteError"] = "denied" if exc.status == 403 else "rate"
        if saved and time.monotonic() - saved[0] < 86400:
            result["stale"].append(key)
            return saved[1]
        result["failed"].append(key)
        return None
    _CACHE[identity] = (time.monotonic(), value)
    _CACHE.move_to_end(identity)
    if len(_CACHE) > 128:
        _CACHE.popitem(last=False)
    return value


async def fetch(symbol, *, page, refresh=False):
    if not isinstance(symbol, str) or page not in ("overview", "financials", "valuation",
                                                 "ownership", "related", "classify", "fund"):
        return {"ok": False}
    try:
        market_code(symbol)
    except FutuError:
        return {"ok": False}
    result = dict(ok=True, symbol=symbol, page=page, failed=[], stale=[])

    async def read(key, loader):
        return await _read(symbol, key, loader, refresh, result)

    # Don't interpret a fund manager's issuer record as the fund's own financials.
    caps = await read("caps", _snapshot)
    if page == "classify":
        return dict(result, ok=bool(caps), isFund=bool(caps and caps.get("fund")))
    if caps and caps.get("fund"):
        disclosure = await read("fund", foreign_funds.fetch)
        result.update(nonEquity=True, isFund=True)
        if disclosure:
            fund = dict(disclosure, name=caps["name"], quoteDate=caps["date"])
            # Comparisons use only reported weights. Request constituent quotes
            # for the open fund, never for the other side of the comparison.
            result["fund"] = fund if page == "fund" else await asyncio.to_thread(foreign_fund_quotes.enrich, fund)
        return result
    if page == "fund":
        return dict(result, ok=False, notFund=bool(caps))
    if caps and not caps["equity"]:
        return dict(ok=True, symbol=symbol, page=page, nonEquity=True)
    if page == "overview":
        profile = await read("profile", foreign_profile.fetch)
        if profile:
            result.update(profile)
        if caps:
            result["caps"] = caps
        result["ok"] = bool(profile or caps)
    elif page in ("ownership", "related"):
        loader = foreign_ownership.fetch if page == "ownership" else foreign_related.fetch
        details = await read(page, loader)
        if details:
            result[page] = details
        result["ok"] = bool(details)
        for key in ("failed", "stale"):
            result[key] = [part for part in result[key] if part != "caps"]
        if page == "ownership" or details:
            result.pop("needsLogin", None)
            result.pop("quoteError", None)
    elif page == "financials":
        # Reports are independent of quote entitlements and denominated in
        # the reporting currency, even for depositary receipts.
        reports = await read("reports", foreign_financials.fetch)
        if reports:
            result.update(reports)
        result["ok"] = bool(reports)
        for key in ("failed", "stale"):
            result[key] = [part for part in result[key] if part != "caps"]
        result.pop("needsLogin", None)
    else:
        history = await read("history", foreign_valuation.fetch)
        if history:
            result["history"] = history
            result["failed"].extend(history["failed"])
        if caps:
            result["caps"] = caps
        result["ok"] = bool(history)
    return result
