"""Batch comparable HK or US fiscal-year metrics for the portfolio peer table."""

import re
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import company
import etf
import foreign_financials as financials
from tools.foreign_daily import foreign_market


_BATCH = 60
_LIMIT = 240
_ERRORS = etf.FEED_ERRORS + (EOFError, zlib.error)


def _annual(market, ticker, rows):
    """Accept duplicate exchange codes only for identical issuer statements."""
    listings = defaultdict(list)
    for row in rows:
        code = row["SECUCODE"]
        valid = code == ticker + ".HK" if market == "HK" else re.fullmatch(re.escape(ticker) + r"\.[ONAF]", code)
        if not valid or row["DATE_TYPE_CODE"] != "001":
            raise ValueError("Unexpected listing or period")
        listings[code].append(row)
    # Some US tickers have both current and former listing codes. Never add
    # together or select between different companies using the same ticker.
    if len({r["ORG_CODE"] for r in rows}) != 1:
        raise ValueError("Ambiguous issuer")
    confirmed = None
    for entries in listings.values():
        currency, periods = financials._combine(market, entries, [], [])
        full = [p for p in periods if 350 <= financials._days(p["start"], p["date"]) + 1 <= 380]
        annual = financials._reports(full, market)["annual"]
        starts = {p["date"]: p["start"] for p in full}
        if len(starts) != len(full):
            raise ValueError("Ambiguous financial year")
        for row in annual:
            row["start"] = starts[row["date"]]
        if confirmed and confirmed != (currency, annual):
            raise ValueError("Conflicting listing histories")
        confirmed = (currency, annual)
    return confirmed[1]


def _batch(market, tickers, since):
    codes = ",".join(f'"{ticker}"' for ticker in tickers)
    items = ",".join(f'"{code}"' for code, key in financials._INCOME[market].items() if key != "net")
    condition = (f'(SECURITY_CODE in ({codes}))(DATE_TYPE_CODE="001")'
                 f"(REPORT_DATE>='{since}')(STD_ITEM_CODE in ({items}))")
    columns = "SECURITY_CODE," + financials._COLUMNS + financials._CURRENCY[market]
    doc = company._query(f"RPT_{market}F10_FN_INCOME", condition, "REPORT_DATE", 1600, columns=columns)
    result = doc.get("result") if isinstance(doc, dict) and doc.get("success") is True else None
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or result.get("count") != len(rows):
        raise ValueError("Incomplete annual statements")

    grouped = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict) or row.get("SECURITY_CODE") not in tickers:
            raise ValueError("Unexpected peer")
        grouped[row["SECURITY_CODE"]].append(row)
    histories = {}
    for ticker, income in grouped.items():
        try:
            histories[ticker] = _annual(market, ticker, income)
        except _ERRORS:
            # A missing, ambiguous or malformed issuer does not invalidate its peers.
            continue
    return histories


def _comparable(annual, anchor):
    # Match both ends, allowing fiscal weeks to shift across calendar years.
    matches = [r for r in annual if all(abs(financials._days(anchor[k], r[k])) <= 15
                                        for k in ("start", "date"))]
    if len(matches) != 1:
        return None
    row = matches[0]
    previous = next((p for p in annual if p["date"] == row["previousDate"]
                     and financials._days(p["date"], row["start"]) == 1), {})

    def change(key):
        base, value = previous.get(key), row[key]
        if base is None or base <= 0 or value is None:
            return None
        return financials._number((value - base) * 100 / base)

    return dict(reportDate=row["date"], revenueYoY=change("revenue"),
                profitYoY=change("profit"), margin=row["margin"])


def fetch(symbols):
    """Use the first listing's latest full financial year as the comparison window."""
    if not symbols:
        return {}
    if len(symbols) > _LIMIT:
        raise ValueError("Too many peers")
    market = None
    tickers = {}
    for symbol in symbols:
        venue = foreign_market(symbol) if isinstance(symbol, str) and symbol.isascii() else None
        if not venue or (market and venue != market):
            raise ValueError("Expected same-market HK or US listings")
        market = venue
        tickers[symbol] = re.sub(r"[.-]", "_", symbol[:-3])

    codes = list(dict.fromkeys(tickers.values()))
    since = (date.today() - timedelta(days=3 * 366)).isoformat()
    histories = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(_batch, market, codes[i:i + _BATCH], since)
                for i in range(0, len(codes), _BATCH)]
        for i, job in enumerate(jobs):
            try:
                histories.update(job.result())
            except _ERRORS:
                if i == 0:  # Never substitute another company's date for the anchor.
                    raise

    if codes[0] not in histories:
        return {}
    anchor = histories[codes[0]][-1]
    comparable = {}
    for symbol, ticker in tickers.items():
        try:
            row = _comparable(histories.get(ticker, []), anchor)
        except (OverflowError, ValueError):
            continue
        if row:
            comparable[symbol] = row
    return comparable
