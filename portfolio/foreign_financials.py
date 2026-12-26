"""Public HK/US financial statements in the issuer's reporting currency."""

import re
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import company
import etf
from tools.foreign_daily import foreign_market


# Eastmoney's HK indicator table converts monetary amounts to RMB and its
# CURRENCY field describes the listing. Use the original income/cash statements
# for amounts on both markets. The line codes vary by industry template.
_INCOME = {
    "HK": {
        "004001999": "revenue", "004025002": "profit", "004012999": "net", "004007999": "gross",
        "001003999": "revenue", "001025002": "profit", "001012999": "net",
        "002003999": "revenue", "002014002": "profit", "002013999": "net",
        "003003999": "revenue", "003015002": "profit", "003012999": "net",
    },
    "US": {
        "004001999": "revenue", "004015999": "profit", "004013999": "net", "004005999": "gross",
        "001008999": "revenue", "001015999": "profit", "001013999": "net",
        "002001999": "revenue", "002011999": "profit", "002009999": "net",
    },
}
_TYPES = {"003": "Q1", "002": "Q6", "004": "Q9", "001": "FY",
          "008": "Q2", "006": "Q3", "007": "Q4"}
_YTD = ("Q1", "Q6", "Q9", "FY")
_COLUMNS = "SECUCODE,ORG_CODE,ORG_TYPE,START_DATE,REPORT_DATE,REPORT,DATE_TYPE_CODE,STD_ITEM_CODE,AMOUNT,"
_CURRENCY = {"HK": "CURRENCY_CODE", "US": "CURRENCY_ABBR"}


def _rows(name, condition, columns, size):
    doc = company._query(name, condition, "REPORT_DATE", size, columns=columns)
    if not isinstance(doc, dict) or doc.get("success") is not True or not isinstance(doc.get("result"), dict):
        raise ValueError("Financial statements unavailable")
    rows = doc["result"].get("data")
    if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) for r in rows):
        raise ValueError("Missing financial statements")
    return rows


def _optional(name, condition, columns):
    try:
        return _rows(name, condition, columns, 60)
    except etf.FEED_ERRORS + (zlib.error, EOFError):
        # Lack of a cash-flow statement or a ratio must not hide earnings.
        return []


def _period(row):
    start, end = company._date(row["START_DATE"]), company._date(row["REPORT_DATE"])
    kind = row["DATE_TYPE_CODE"]
    if not start or not end or start > end or kind not in _TYPES:
        raise ValueError("Invalid reporting period")
    return start, end, kind


def _number(value):
    if isinstance(value, bool):
        raise ValueError("Invalid financial value")
    return company._number(value)


def _combine(market, income, cash, ratios):
    latest = max(income, key=lambda row: row["REPORT_DATE"])
    issuer = latest["ORG_CODE"]
    security = latest["SECUCODE"]
    currency = latest[_CURRENCY[market]]
    if not issuer or not re.fullmatch("[A-Z]{3}", currency or ""):
        raise ValueError("Invalid reporting currency or issuer")
    periods = {}
    for row in income:
        if row["SECUCODE"] != security:
            raise ValueError("Ambiguous security")
        # A ticker can be reused, or the issuer may have changed currency.
        if row["ORG_CODE"] != issuer or row[_CURRENCY[market]] != currency:
            if row["REPORT_DATE"] == latest["REPORT_DATE"]:
                raise ValueError("Mixed currency or issuer")
            continue
        start, day, kind = _period(row)
        label = row["REPORT"]
        if not re.fullmatch(r"[0-9]{4}/" + _TYPES[kind], label):
            raise ValueError("Invalid fiscal label")
        key = _INCOME[market][row["STD_ITEM_CODE"]]
        point = periods.setdefault((start, day, kind), dict(date=day, start=start, label=label))
        if label != point["label"] or key in point:
            raise ValueError("Conflicting income statement rows")
        point[key] = _number(row["AMOUNT"])
    for row in cash + ratios:
        if row["SECUCODE"] != security or row["ORG_CODE"] != issuer:
            continue
        point = periods.get(_period(row))
        if point is None:
            continue
        if "STD_ITEM_CODE" in row:
            if row["STD_ITEM_CODE"] == "003999" and row[_CURRENCY[market]] == currency:
                point["cash"] = _number(row["AMOUNT"])
        else:
            point["roe"] = _number(row.get("ROE_AVG", row.get("ROE")))
            point["debt"] = _number(row.get("DEBT_ASSET_RATIO", row.get("DEBT_RATIO")))
    return currency, list(periods.values())


def _days(start, end):
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def _quarter(current, previous):
    # HK often publishes only half-year and annual statements. Never turn
    # those into single quarters without the adjacent YTD report.
    if (not previous or previous["start"] != current["start"]
            or not 75 <= _days(previous["date"], current["date"]) <= 105):
        return None
    point = dict(date=current["date"], debt=current.get("debt"))
    for key in ("revenue", "gross", "net", "profit", "cash"):
        if current.get(key) is not None and previous.get(key) is not None:
            point[key] = _number(current[key] - previous[key])
    return point


def _reports(periods, market):
    groups = {"annual": [], "cumulative": [], "quarterly": []}
    indexed = {}
    for point in sorted(periods, key=lambda p: p["date"]):
        year, kind = point["label"].split("/")
        key = (year, kind)
        if key in indexed:
            raise ValueError("Duplicate fiscal period")
        indexed[key] = point
        if kind in _YTD:
            suffix = {"Q6": "H1", "Q9": "M9"}.get(kind, kind)
            groups["cumulative"].append((year + suffix, point))
            if kind == "FY":
                groups["annual"].append((year + suffix, point))
        if kind in ("Q1", "Q2", "Q3", "Q4"):
            groups["quarterly"].append((year + kind, point))
        elif market == "HK":
            i = _YTD.index(kind)
            quarter = _quarter(point, indexed.get((year, _YTD[i - 1])))
            if quarter:
                groups["quarterly"].append((year + "Q" + str(i + 1), quarter))

    output = {}
    for group, entries in groups.items():
        rows, dates = [], {}
        for label, point in entries:
            if point.get("revenue") is None and point.get("profit") is None:
                continue
            day = point["date"]
            # Fiscal years can end in September and move by several days.
            previous = dates.get(str(int(label[:4]) - 1) + label[4:])
            dates[label] = day
            if previous and not 350 <= _days(previous, day) <= 380:
                previous = None
            row = dict(date=day, label=label, previousDate=previous)
            for key in ("revenue", "profit", "cash", "roe", "debt"):
                row[key] = point.get(key)
            revenue = row["revenue"]
            for key, amount in (("margin", "gross"), ("netMargin", "net")):
                row[key] = (_number(100 * point[amount] / revenue)
                            if revenue and revenue > 0 and point.get(amount) is not None else None)
            rows.append(row)
        if rows:
            output[group] = rows[-6:] if group == "annual" else rows[-24:]
    if not output:
        raise ValueError("No reportable income")
    return output


def fetch(symbol):
    """Fetch the listed issuer's original statements, sorted by fiscal close."""
    market = foreign_market(symbol) if isinstance(symbol, str) and symbol.isascii() else None
    if not market:
        raise ValueError("Expected a HK or US symbol")
    ticker = symbol[:-3].replace(".", "_").replace("-", "_")
    identity = f'(SECUCODE="{symbol}")' if market == "HK" else f'(SECURITY_CODE="{ticker}")'
    items = ",".join(f'"{code}"' for code in _INCOME[market])
    columns = _COLUMNS + _CURRENCY[market]
    income = _rows(f"RPT_{market}F10_FN_INCOME", identity + f"(STD_ITEM_CODE in ({items}))", columns, 220)
    code = income[0]["SECUCODE"]
    valid = code == symbol if market == "HK" else re.fullmatch(re.escape(ticker) + r"\.[ONAF]", code)
    if not valid:
        raise ValueError("Unexpected financial statement security")
    identity = f'(SECUCODE="{code}")'
    indicator = "" if market == "HK" else {"001": "B", "002": "I"}.get(income[0]["ORG_TYPE"], "G")
    fields = {"B": "ROE", "I": "ROE,DEBT_RATIO"}.get(indicator, "ROE_AVG,DEBT_ASSET_RATIO")
    with ThreadPoolExecutor(max_workers=2) as pool:
        cash = pool.submit(_optional, f"RPT_{market}SK_FN_CASHFLOW",
                           identity + '(STD_ITEM_CODE="003999")', columns)
        ratios = _optional(f"RPT_{market}F10_FN_{indicator}MAININDICATOR", identity,
                           "SECUCODE,ORG_CODE,START_DATE,REPORT_DATE,DATE_TYPE_CODE," + fields)
    currency, periods = _combine(market, income, cash.result(), ratios)
    return dict(currency=currency, source="东方财富", reports=_reports(periods, market))
