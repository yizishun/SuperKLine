"""ETFs holding a HK/US listing, from the Futu reverse holdings endpoint."""

import math
import time

import etf
from futu_client import FutuError, _PLATE, market_code, request


# https://open.futunn.com/api/quote/etf/quote-related-etf
_PAGE_SIZE = 100
_MAX_PAGES = 10
_PAGE_BUDGET = 9  # Do not start more calls near the panel's overall timeout.


def _symbol(code):
    """Return a clickable local symbol, or None for markets not supported here."""
    if not isinstance(code, str) or not code.isascii():
        raise ValueError("Invalid ETF code")
    market, _, ticker = code.partition(".")
    if not market.isalnum() or not ticker:
        raise ValueError("Invalid ETF code")
    if market in ("HK", "US"):
        symbol = ticker + "." + market
        if market_code(symbol) != code or _PLATE.fullmatch(code):
            raise ValueError("Unexpected ETF listing")
        return symbol
    if market in ("SH", "SZ"):
        if not etf.listed_code(ticker) or ticker.startswith("5") != (market == "SH"):
            raise ValueError("Unexpected exchange for ETF")
        return ticker + (".XSHG" if market == "SH" else ".XSHE")
    return None


def fetch(symbol):
    """Keep provider weights in percentage points, including leveraged exposures."""
    if not isinstance(symbol, str):
        raise ValueError("Expected a listing")
    code = market_code(symbol)
    if _PLATE.fullmatch(code):
        raise ValueError("Expected an equity")
    deadline = time.monotonic() + _PAGE_BUDGET
    rows, excluded, conflicts, cursors = {}, set(), set(), set()
    cursor = {}
    complete = invalid = False
    for page in range(_MAX_PAGES):
        if page and time.monotonic() >= deadline:
            break
        try:
            response = request("related-etf", code, page_size=_PAGE_SIZE, **cursor)
            data = response["data"]
            items = data["items"]
            if (data.get("symbol", code) != code or not isinstance(items, list)
                    or len(items) > _PAGE_SIZE):
                raise ValueError("Invalid ETF holdings page")
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
            if page:
                break
            # The documented no_data response is a valid empty result only on page 1.
            if isinstance(exc, FutuError) and exc.status == 404:
                complete = True
                break
            raise
        for item in items:
            try:
                fund = _symbol(item["code"])
                if not fund:
                    excluded.add(item["code"])
                    continue
                weight = item["weight_pct"]
                if type(weight) not in (int, float) or not math.isfinite(weight) or fund == symbol:
                    raise ValueError("Invalid ETF exposure")
                name = item.get("name")
                name = name.strip() if isinstance(name, str) else ""
                if fund in rows and rows[fund]["weight"] != weight:
                    # A live list can move between pages. Never add two weights.
                    conflicts.add(fund)
                rows[fund] = dict(symbol=fund, name=name or fund, weight=weight)
            except (KeyError, TypeError, ValueError, OverflowError):
                invalid = True
        pagination = response.get("pagination")
        if not isinstance(pagination, dict):
            break
        if pagination.get("completed") is True:
            complete = True
            break
        token = pagination.get("page_flag")
        if (pagination.get("completed") is not False or not items or not isinstance(token, str)
                or not token or len(token.encode()) > 20 or token in cursors):
            break
        cursors.add(token)
        cursor = dict(page_flag=token)
    for fund in conflicts:
        del rows[fund]
    partial = not complete or invalid or bool(conflicts)
    if partial and not rows and not excluded:
        raise ValueError("No usable ETF holdings")
    # This endpoint does not publish a reporting date, share count or NAV.
    return dict(source="富途", date="", partial=partial, excluded=len(excluded),
                rows=sorted(rows.values(), key=lambda row: (-row["weight"], row["symbol"])))
