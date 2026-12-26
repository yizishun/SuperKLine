"""Listed HK/US company profiles and revenue segments from Eastmoney F10."""

import math
import re
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.parse import urlencode

import company
import etf
from tools.foreign_daily import foreign_market


_API = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
_STOCK_TYPES = {
    "HK": {"058001003001", "058001003002"},  # H shares, other HK stocks
    "US": {"058003002", "058003011"},  # Shares and ADRs
}
_PROFILE_COLUMNS = (
    "SECUCODE,SECURITY_CODE,ORG_CODE,SECURITY_NAME_ABBR,SECURITY_TYPE,SECURITY_TYPE_CODE,"
    "LISTING_DATE,TRADE_MARKET,@SECUCODE;@SECUCODE,ORG_NAME,ORG_EN_ABBR,BELONG_INDUSTRY,"
    "FOUND_DATE,EMP_NUM,ORG_WEB,ORG_PROFILE,BELONG_MARKET"
)
_FEED_ERRORS = etf.FEED_ERRORS + (EOFError, zlib.error)


def _query(report, columns, condition, *, segments=False):
    params = dict(reportName=report, columns=columns, filter=condition, pageNumber=1,
                  pageSize=100 if segments else 2, source="SECURITIES", client="PC")
    if segments:
        params.update(sortColumns="REPORT_DATE", sortTypes="-1")
    doc = company._read(_API + "?" + urlencode(params), "https://emweb.eastmoney.com/")
    result = doc.get("result") if isinstance(doc, dict) and doc.get("success") is True else None
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
        raise ValueError("No issuer data")
    return rows


def _issuer(symbol, market):
    # Hong Kong ETF profiles can describe their manager. Join against the
    # listed security first and require an equity type on the same listing.
    code = re.sub(r"[.-]", "_", symbol[:-3])
    prefix = f"RPT_{market}F10_INFO_"
    condition = f'(SECUCODE="{symbol}")' if market == "HK" else f'(SECURITY_CODE="{code}")'
    columns = _PROFILE_COLUMNS + (",MAIN_BUSINESS" if market == "HK" else "")
    rows = _query(prefix + "SECURITYINFO;" + prefix + "ORGPROFILE", columns, condition)
    if len(rows) != 1:
        raise ValueError("Ambiguous listing")
    row = rows[0]
    listing = company._text(row.get("SECUCODE"))
    valid = listing == symbol if market == "HK" else re.fullmatch(re.escape(code) + r"\.[ONAF]", listing)
    if (not valid or row.get("SECURITY_CODE") != code or not row.get("ORG_CODE")
            or row.get("SECURITY_TYPE_CODE") not in _STOCK_TYPES[market]):
        raise ValueError("Unexpected security")
    return row


def _profile(row):
    def text(key):
        return company._text(row.get(key))

    name = text("ORG_NAME") or text("ORG_EN_ABBR")
    if not name:
        raise ValueError("Missing issuer name")
    # Some US listings report only a founding year or year and month.
    founded = text("FOUND_DATE")
    if not re.fullmatch(r"[0-9]{4}(-(?:0[1-9]|1[0-2]))?", founded):
        founded = company._date(founded)
    employees = company._number(row.get("EMP_NUM"))
    return dict(name=name, shortName=text("SECURITY_NAME_ABBR"), englishName=text("ORG_EN_ABBR"),
                market=text("BELONG_MARKET") or text("TRADE_MARKET"), securityType=text("SECURITY_TYPE"),
                industry=text("BELONG_INDUSTRY"), founded=founded, listed=company._date(text("LISTING_DATE")),
                employees=int(employees) if employees and employees > 0 and employees.is_integer() else None,
                website=text("ORG_WEB"), business=text("MAIN_BUSINESS"), description=text("ORG_PROFILE"))


def _segments(issuer, market, kind):
    code = issuer["SECUCODE"]
    # Product and region disclosures can end years apart, including obsolete
    # single-region breakdowns. Only request disclosures from the last two years.
    cutoff = (date.today() - timedelta(days=731)).isoformat()
    field = kind.upper() + ("_NAME_SIMPLE" if market == "HK" else "_NAME")
    rows = _query(f"RPT_{market}F10_INFO_{kind.upper()}STRUCTURE",
                  f"SECUCODE,ORG_CODE,START_DATE,REPORT_DATE,REPORT_NAME,CURRENCY,{field},"
                  "MAIN_BUSINESS_INCOME,MBI_RATIO,IS_TOTAL,GROSS_RPOFIT_RATIO",
                  f'(SECUCODE="{code}")(REPORT_DATE>=\'{cutoff}\')', segments=True)
    if any(r.get("SECUCODE") != code or r.get("ORG_CODE") != issuer["ORG_CODE"] for r in rows):
        raise ValueError("Unexpected segment issuer")
    first = rows[0]
    day = company._date(first["REPORT_DATE"])
    current = [r for r in rows if r["REPORT_DATE"] == first["REPORT_DATE"]]
    currency = company._text(first.get("CURRENCY"))
    if day < cutoff or len(current) >= 100 or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Incomplete or stale segment data")
    details = []
    for r in current:
        if any(r.get(k) != first.get(k) for k in ("START_DATE", "REPORT_NAME", "CURRENCY")):
            raise ValueError("Mixed segment periods or currencies")
        if str(r.get("IS_TOTAL")) == "1":
            continue
        name = company._text(r.get(field))
        amount = company._number(r.get("MAIN_BUSINESS_INCOME"))
        if str(r.get("IS_TOTAL")) != "0" or not name or amount is None:
            raise ValueError("Invalid revenue segment")
        # Retain negative inter-segment eliminations. Ratios are fractions.
        details.append(dict(name=name, amount=amount, share=company._number(r.get("MBI_RATIO")),
                            margin=company._number(r.get("GROSS_RPOFIT_RATIO"))))
    if not details:
        raise ValueError("No revenue breakdown")
    details.sort(key=lambda r: r["share"] if r["share"] is not None else -math.inf, reverse=True)
    return dict(date=day, start=company._date(first.get("START_DATE")), currency=currency,
                period=company._text(first.get("REPORT_NAME")), rows=details)


def fetch(symbol):
    market = foreign_market(symbol) if isinstance(symbol, str) and symbol.isascii() else None
    if not market:
        raise ValueError("Expected HK or US listing")
    issuer = _issuer(symbol, market)
    profile = _profile(issuer)
    groups = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = {k: pool.submit(_segments, issuer, market, k) for k in ("product", "region")}
        for kind, task in tasks.items():
            try:
                groups[kind] = task.result()
            except _FEED_ERRORS:
                # Segment reports are optional, independent of the profile.
                continue
    return dict(source="东方财富", profile=profile, business=dict(groups=groups))
