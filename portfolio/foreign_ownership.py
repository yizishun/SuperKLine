"""Disclosed directors' and shareholders' interests and US institutional positions."""

from concurrent.futures import ThreadPoolExecutor

import company
import foreign_profile
from tools.foreign_daily import foreign_market


_REPORTS = {
    "HK": ("RPT_HKF10_EQUITYCHG_HOLDER", "REPORT_DATE", "TOTAL_SHARES"),
    "US": ("RPT_PCUSF10_STOCK_HOLDERS", "END_DATE", "TOTAL_EQUITY"),
    "summary": ("RPT_PCUSF10_STOCK_ORGHOLD", "REPORT_DATE", "REPORT_DATE"),
    "details": ("RPT_USF10_SH_ORGHOLDDETAILS", "REPORT_DATE", "HOLD_SHARES"),
}


def _quantity(value, *, signed=False):
    if value is None:
        return None
    if type(value) is not int or abs(value) > 2**53 - 1 or (value < 0 and not signed):
        raise ValueError("Invalid disclosed quantity")
    return value


def _ratio(value):
    # Both feeds express percentages directly. Small positions often have no
    # published percentage. Retain the distinction between that and zero.
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError("Invalid disclosed percentage")
    return value


def _latest(issuer, section):
    report, period, sort = _REPORTS[section]
    code = issuer["SECUCODE"]
    # Filter to one security's most recent disclosure BEFORE ranking. Sorting
    # the whole history by size would silently mix different reporting dates.
    identity = f'(SECUCODE="{code}")'
    condition = identity + f"(@{period}=max{identity})"
    limit = 1 if section == "summary" else 10
    doc = company._query(report, condition, sort, limit)
    result = doc.get("result") if isinstance(doc, dict) and doc.get("success") is True else None
    if not isinstance(result, dict):
        raise ValueError("No ownership report")
    rows = result.get("data")
    count = _quantity(result.get("count"))
    if (not count or not isinstance(rows, list) or len(rows) != min(limit, count)
            or any(not isinstance(r, dict) for r in rows) or (limit == 1 and count != 1)):
        raise ValueError("Incomplete ownership report")
    day = company._date(rows[0][period])
    listing = rows[0]["SECURITY_INNER_CODE"]
    if not day or not listing:
        raise ValueError("Unidentified ownership report")
    for row in rows:
        if (row["SECUCODE"] != code or row["SECURITY_CODE"] != issuer["SECURITY_CODE"]
                or row["SECURITY_INNER_CODE"] != listing or company._date(row[period]) != day
                or (section == "HK" and row["ORG_CODE"] != issuer["ORG_CODE"])):
            raise ValueError("Mixed ownership reports")
    return day, listing, count, rows


def _interests(issuer, market):
    day, listing, _, rows = _latest(issuer, market)
    hk = market == "HK"
    key = "TOTAL_SHARES" if hk else "TOTAL_EQUITY"
    notices, top = set(), []
    for row in rows:
        if hk:
            notice = company._date(row.get("NOTICE_DATE"))
            if notice and notice < day:
                raise ValueError("Notice precedes reporting date")
            notices.add(notice)
        name = company._text(row["HOLDER_NAME"])
        quantity = _quantity(row[key])
        if not name or quantity is None:
            raise ValueError("Incomplete disclosed interest")
        # A director can hold A and B shares and be attributed the same block
        # as a controlled company. Preserve each filing row without aggregation.
        top.append(dict(name=name, type=company._text(row.get("EQUITY_TYPE")),
                        shareType=company._text(row.get("SHARES_TYPE")),
                        identity=company._text(row.get("HOLD_IDENTITY" if hk else "REPORTER_TYPE")),
                        shares=quantity, ratio=_ratio(row.get(key + "_RATIO"))))
    top.sort(key=lambda entry: entry["shares"], reverse=True)
    return dict(date=day, noticeDate=notices.pop() if len(notices) == 1 else "", top=top), listing


def _institutions(summary, details, issuer_listing):
    day, listing, count, rows = details
    if issuer_listing and issuer_listing != listing:
        raise ValueError("Different institutional listing")
    top = []
    for row in rows:
        name = company._text(row["ORG_NAME"])
        quantity = _quantity(row["HOLD_SHARES"])
        if not name or quantity is None:
            raise ValueError("Incomplete institutional position")
        top.append(dict(name=name, shares=quantity, ratio=_ratio(row.get("HOLD_RATIO")),
                        change=_quantity(row.get("CHANGE_SHARES"), signed=True)))
    top.sort(key=lambda entry: entry["shares"], reverse=True)
    result = dict(date=day, top=top, count=count, shares=None, ratio=None)
    # The aggregate arrives separately and can lag the individual positions.
    # Never calculate a market-wide total by summing just the largest ten.
    if summary and summary[:2] == (day, listing):
        total = summary[3][0]
        try:
            if _quantity(total.get("SUM")) == count:
                shares = _quantity(total.get("HOLD_SHARES_SUM"))
                if shares is None or shares >= sum(entry["shares"] for entry in top):
                    result.update(shares=shares, ratio=_ratio(total.get("HOLD_RATIO_SUM")))
        except ValueError:
            pass  # Invalid aggregate, but a separately validated list.
    return result


def fetch(symbol):
    """Return independent ownership snapshots with their actual as-of dates."""
    market = foreign_market(symbol) if isinstance(symbol, str) and symbol.isascii() else None
    if not market:
        raise ValueError("Expected a HK or US listing")
    issuer = foreign_profile._issuer(symbol, market)
    result = dict(source="东方财富", date="", noticeDate="", top=[], institutions=None)
    if market == "HK":
        interests, _ = _interests(issuer, market)
        result.update(interests)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        details = pool.submit(_latest, issuer, "details")
        summary = pool.submit(_latest, issuer, "summary")
        try:
            interests, listing = _interests(issuer, market)
            result.update(interests)
        except foreign_profile._FEED_ERRORS:
            listing = None
        try:
            totals = summary.result()
        except foreign_profile._FEED_ERRORS:
            totals = None
        try:
            result["institutions"] = _institutions(totals, details.result(), listing)
        except foreign_profile._FEED_ERRORS:
            if not result["top"]:
                raise
    return result
