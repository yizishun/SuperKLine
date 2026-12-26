"""On-demand mainland company profiles, financial statements and valuation history."""

import asyncio
import gzip
import io
import json
import math
import re
import zlib
from datetime import date, datetime
from http.client import HTTPException
from statistics import median
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import etf
from tools.cn_quotes import ZONE

_STOCK = re.compile(r"(?:(?:60|68)[0-9]{4}\.XSHG|(?:00|30)[0-9]{4}\.XSHE)")
_F10 = "https://emweb.eastmoney.com/PC_HSF10"
_LIMIT = 2_000_000
_cache = {}


def _read(url, referer):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": referer, "Accept-Encoding": "gzip"})
    with urlopen(req, timeout=5) as response:
        raw = response.read(_LIMIT + 1)
    if len(raw) <= _LIMIT and raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("Oversize company response")
    return json.loads(raw.decode("utf-8-sig"))


def _rows(doc, key, secucode):
    if not isinstance(doc, dict) or not isinstance(doc.get(key), list):
        raise ValueError("Missing company data")
    rows = doc[key]
    if any(not isinstance(r, dict) or r.get("SECUCODE") != secucode for r in rows):
        raise ValueError("Unexpected issuer")
    return rows


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() not in ("-", "--") else ""


def _date(value):
    if not value:
        return ""
    day = date.fromisoformat(value[:10])
    if day > datetime.now(ZONE).date():
        raise ValueError("Future reporting date")
    return day.isoformat()


def _number(value):
    if value in (None, "", "--", "-"):
        return None
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("Invalid company figure")
    return n


def _profile(doc, code):
    info = _rows(doc["result"], "data", code)[0]
    if not _text(info.get("ORG_NAME")):
        raise ValueError("Missing company name")
    products = _text(info.get("PRODUCT_NAME")).split("、")
    return dict(name=_text(info["ORG_NAME"]), shortName=_text(info.get("SECURITY_NAME_ABBR")),
                market=_text(info.get("TRADE_MARKET")),
                industry=_text(info.get("EM2016")) or _text(info.get("CSRC_INDUSTRY_NAME")),
                founded=_date(info.get("FOUND_DATE")), listed=_date(info.get("LISTING_DATE")),
                employees=_number(info.get("TOTAL_NUM")), website=_text(info.get("ORG_WEB")),
                business=_text(info.get("MAIN_BUSINESS")), products="、".join(dict.fromkeys(v.strip() for v in products if v.strip())),
                description=_text(info.get("ORG_PROFIE")) or _text(info.get("ORG_PROFILE")))


def _business(doc, code):
    segments = _rows(doc, "zygcfx", code)
    scope = _rows(doc, "zyfw", code) if doc.get("zyfw") else []
    kinds = {"2": "product", "3": "region", "1": "industry"}
    groups = {}
    for row in segments:
        kind = kinds.get(str(row.get("MAINOP_TYPE")))
        name = _text(row.get("ITEM_NAME"))
        if not kind or not name or re.match(r"^(其中[：:]|合计$|总计$)", name):
            continue
        day = _date(row.get("REPORT_DATE"))
        if not day or day < groups.get(kind, {}).get("date", ""):
            continue
        if kind not in groups or day > groups[kind]["date"]:
            groups[kind] = {"date": day, "rows": []}
        groups[kind]["rows"].append(dict(
            name=name, amount=_number(row.get("MAIN_BUSINESS_INCOME")),
            share=_number(row.get("MBI_RATIO")), margin=_number(row.get("GROSS_RPOFIT_RATIO"))))
    for group in groups.values():
        group["rows"].sort(key=lambda r: r["share"] if r["share"] is not None else -math.inf, reverse=True)
    return dict(scope=_text(scope[0].get("BUSINESS_SCOPE")) if scope else "",
                groups={k: groups[k] for k in kinds.values() if k in groups})


def _caps(doc, code):
    row = _rows(doc["result"], "data", code)[0]
    day = _date(row.get("TRADE_DATE"))
    if not day:
        raise ValueError("Undated market cap")
    return dict(date=day, total=_number(row.get("TOTAL_MARKET_CAP")), floating=_number(row.get("NOTLIMITED_MARKETCAP_A")))


def _query(report, condition, sort, size, *, columns="ALL"):
    base = ("https://datacenter.eastmoney.com/securities" if report.startswith("RPT_F10_")
            else "https://datacenter-web.eastmoney.com")
    params = urlencode(dict(reportName=report, columns=columns, filter=condition, pageNumber=1,
                            pageSize=size, sortColumns=sort, sortTypes=-1, source="WEB", client="WEB"))
    return _read(base + "/api/data/v1/get?" + params, "https://data.eastmoney.com/")


_FLOWS = {"revenue": "TOTALOPERATEREVE", "profit": "PARENTNETPROFIT",
          "adjusted": "KCFJCXSYJLR", "cash": "NETCASH_OPERATE_PK"}
_MULTIPLES = {"pe": "PE_TTM", "pb": "PB_MRQ", "ps": "PS_TTM"}


def _reports(doc, code):
    periods = {}
    for row in _rows(doc["result"], "data", code):
        day = _date(row["REPORT_DATE"])
        if day[5:] not in ("03-31", "06-30", "09-30", "12-31") or row.get("CURRENCY") != "CNY":
            continue
        index = int(day[:4]) * 4 + int(day[5:7]) // 3 - 1
        if index in periods:
            raise ValueError("Duplicate reporting period")
        periods[index] = dict(date=day, margin=_number(row.get("XSMLL")), roe=_number(row.get("ROEJQ")),
                              debt=_number(row.get("ZCFZL")),
                              **{k: _number(row.get(v)) for k, v in _FLOWS.items()})
    if not periods or not any(r["revenue"] is not None or r["profit"] is not None for r in periods.values()):
        raise ValueError("Missing CNY reports")
    # Keep an extra year for same-period comparisons. Q4 needs both FY and Q3.
    reports, quarters = [], []
    for index, row in sorted(periods.items()):
        quarter = dict(date=row["date"], debt=row["debt"])
        for key in _FLOWS:
            before = periods.get(index - 1, {}).get(key) if index % 4 else 0
            quarter[key] = row[key] - before if before is not None and row[key] is not None else None
        reports.append(row)
        quarters.append(quarter)
    return dict(annual=[r for r in reports if r["date"].endswith("-12-31")][-6:],
                cumulative=reports[-24:], quarterly=quarters[-24:])


def _history(doc, code):
    rows = _rows(doc["result"], "data", code)
    points = [dict(date=_date(r["TRADE_DATE"]), **{k: _number(r.get(v)) for k, v in _MULTIPLES.items()})
              for r in rows]
    if not points or any(not p["date"] for p in points) or any(
            a["date"] <= b["date"] for a, b in zip(points, points[1:])):
        raise ValueError("Invalid valuation dates")
    latest = rows[0]
    if not any(latest.get(k) is not None for k in _MULTIPLES.values()):
        raise ValueError("Missing latest multiples")
    return dict(points=points[::-1], date=points[0]["date"], close=_number(latest.get("CLOSE_PRICE")),
                board=_text(latest.get("BOARD_CODE")), industry=_text(latest.get("BOARD_NAME")))


def _peers(code, board, day):
    if not re.fullmatch(r"[0-9]+", board):
        raise ValueError("Invalid industry")
    result = _query("RPT_VALUEANALYSIS_DET", f"""(BOARD_CODE="{board}")(TRADE_DATE='{day}')""",
                    "TRADE_DATE", 1500)["result"]
    rows = result["data"]
    if not isinstance(rows, list) or not rows or len(rows) != result["count"] or any(
            r["BOARD_CODE"] != board or _date(r["TRADE_DATE"]) != day for r in rows):
        raise ValueError("Incomplete peer comparison")
    peers = {r["SECUCODE"]: r for r in rows if r["SECUCODE"] != code}
    stats = {}
    for key, field in _MULTIPLES.items():
        sample = [v for r in peers.values() if (v := _number(r.get(field))) is not None and v > 0]
        stats[key] = dict(count=len(sample), median=median(sample) if sample else None)
    return stats


def _dividends(doc, code):
    if isinstance(doc, dict) and doc.get("code") == 9201 and doc.get("result") is None:
        return []
    return [dict(date=_date(r["EX_DIVIDEND_DATE"]), cash=_number(r.get("PRETAX_BONUS_RMB")),
                 shares=_number(r.get("BONUS_IT_RATIO")) or 0)
            for r in _rows(doc["result"], "data", code)
            if r.get("EX_DIVIDEND_DATE") and r["EX_DIVIDEND_DATE"][:10] <= datetime.now(ZONE).date().isoformat()]


def _dividend_yield(history, events):
    close = history["close"]
    if not events or not close or close < 0:
        return None
    end = date.fromisoformat(history["date"])
    start = end.replace(year=end.year - 1, day=28 if end.month == 2 and end.day == 29 else end.day)
    # Provider reports dividends and bonus shares per ten shares, newest events first.
    shares, cash = 10, 0
    for event in sorted(events, key=lambda r: r["date"], reverse=True):
        if start.isoformat() < event["date"] <= end.isoformat():
            if event["cash"] is None and not event["shares"]:
                return None
            shares *= 1 + event["shares"] / 10
            cash += (event["cash"] or 0) / shares
    return dict(perShare=cash, percent=100 * cash / close)


def _leaders(doc, code, key, day):
    field = "HOLD_NUM_RATIO" if key == "sdgd" else "FREE_HOLDNUM_RATIO"
    leaders = []
    for row in _rows(doc, key, code):
        if not day or _date(row["END_DATE"]) != day:
            raise ValueError("Mismatched shareholder period")
        name = _text(row.get("HOLDER_NAME"))
        rank = int(row["HOLDER_RANK"])
        ratio = _number(row.get(field))
        if not name or not 1 <= rank <= 10 or (ratio is not None and not 0 <= ratio <= 100):
            raise ValueError("Invalid shareholder")
        change = row.get("HOLD_NUM_CHANGE")
        leaders.append(dict(name=name, rank=rank, shares=_number(row.get("HOLD_NUM")), ratio=ratio,
                            change=change if change in ("不变", "新进") else _number(change)))
    return sorted(leaders, key=lambda r: r["rank"])


def _ownership(doc, code):
    # Interim announcements can contain only one shareholder. Use regular reports for the ranking.
    dates = [_date(r["END_DATE"]) for r in _rows(doc, "sdgd_date", code) if str(r.get("IS_REPORTDATE")) == "1"]
    day = max(dates, default="")
    top = _rows(doc, "sdgd", code)
    regular = day and top and _date(top[0]["END_DATE"]) == day
    free = _rows(doc, "sdltgd", code)
    free_day = _date(free[0]["END_DATE"]) if free else ""
    counts = []
    for row in _rows(doc, "gdrs", code):
        count = _number(row.get("HOLDER_TOTAL_NUM"))
        end = _date(row["END_DATE"])
        if end and count and count > 0:
            counts.append(dict(date=end, count=count, change=_number(row.get("TOTAL_NUM_RATIO"))))
    controllers = [_text(r.get("HOLDER_NAME")) for r in _rows(doc, "sjkzr", code)] if doc.get("sjkzr") else []
    return dict(date=day, top=_leaders(doc, code, "sdgd", day) if regular else [],
                freeDate=free_day, free=_leaders(doc, code, "sdltgd", free_day),
                counts=sorted(counts, key=lambda r: r["date"])[-10:],
                controller="、".join(dict.fromkeys(filter(None, controllers))))


def _related(code):
    condition = f'(SECUCODE="{code}")(ORG_TYPE="01")'
    report = "RPT_MAIN_ORGHOLDDETAIL"
    first = _query(report, condition, "REPORT_DATE", 1)
    if isinstance(first, dict) and first.get("code") == 9201 and first.get("result") is None:
        return dict(date="", rows=[])
    day = _date(_rows(first["result"], "data", code)[0]["REPORT_DATE"])
    if not day:
        raise ValueError("Missing fund reporting period")
    # Limit the download to the code range containing listed funds, then check listings locally.
    filters = condition + f"""(REPORT_DATE='{day}')(HOLDER_CODE>="150000")(HOLDER_CODE<"590000")"""
    doc = _query(report, filters, "HOLD_VALUE", 5000,
                 columns="SECUCODE,REPORT_DATE,HOLDER_CODE,HOLDER_NAME,FUND_DERIVECODE,TOTAL_SHARES,HOLD_VALUE,NETVALUE_RATIO")
    if isinstance(doc, dict) and doc.get("code") == 9201 and doc.get("result") is None:
        return dict(date=day, rows=[])
    rows = _rows(doc["result"], "data", code)
    if len(rows) != doc["result"]["count"]:
        raise ValueError("Incomplete fund list")
    funds = {}
    for row in rows:
        if _date(row["REPORT_DATE"]) != day:
            raise ValueError("Unexpected fund reporting period")
        number, name = _text(row.get("HOLDER_CODE")), _text(row.get("HOLDER_NAME"))
        if not etf.listed_code(number) or not etf.is_etf_name(name):
            continue
        exchange = "SH" if number.startswith("5") else "SZ"
        if row.get("FUND_DERIVECODE") != number + "." + exchange:
            continue
        shares = _number(row.get("TOTAL_SHARES"))
        if shares is None or shares <= 0:
            continue
        symbol = number + (".XSHG" if exchange == "SH" else ".XSHE")
        weight = _number(row.get("NETVALUE_RATIO"))
        if symbol in funds or (weight is not None and not 0 <= weight <= 100):
            raise ValueError("Invalid fund disclosure")
        funds[symbol] = dict(symbol=symbol, name=name, shares=shares, value=_number(row.get("HOLD_VALUE")), weight=weight)
    return dict(date=day, rows=list(funds.values()))


def _request(section, code, *params):
    number, market = code.split(".")
    issuer = f'(SECUCODE="{code}")'
    security = f'(SECURITY_CODE="{number}")'
    if section == "related":
        return _related(code)
    if section in ("ownership", "top"):
        url = f"{_F10}/ShareholderResearch"
        ref = f"{url}/Index?code={market}{number}&type=web"
        if section == "ownership":
            return _ownership(_read(f"{url}/PageAjax?code={market}{number}", ref), code)
        day, = params
        doc = _read(f"{url}/PageSDGD?code={market}{number}&date={day}", ref)
        return _leaders(doc, code, "sdgd", day)
    if section == "profile":
        return _profile(_query("RPT_F10_ORG_BASICINFO", issuer, "SECUCODE", 1), code)
    if section == "reports":
        return _reports(_query("RPT_F10_FINANCE_MAINFINADATA", issuer, "REPORT_DATE", 28), code)
    if section in ("caps", "history"):
        parse = _caps if section == "caps" else _history
        return parse(_query("RPT_VALUEANALYSIS_DET", security, "TRADE_DATE", 1 if section == "caps" else 1300), code)
    if section == "dividends":
        return _dividends(_query("RPT_SHAREBONUS_DET", security, "EX_DIVIDEND_DATE", 30), code)
    if section == "peers":
        return _peers(code, *params)
    url = f"{_F10}/BusinessAnalysis"
    doc = _read(f"{url}/PageAjax?code={market}{number}", f"{url}/Index?code={market}{number}&type=web")
    return _business(doc, code)


async def fetch(symbol, refresh=False, page="overview"):
    if not isinstance(symbol, str) or not _STOCK.fullmatch(symbol):
        return {"ok": False}
    code = symbol[:6] + (".SH" if symbol.endswith("XSHG") else ".SZ")
    now = datetime.now(ZONE)
    result = {"symbol": symbol, "failed": [], "stale": []}

    async def load(section, *params):
        key = (code, section, *params)
        saved = _cache.get(key)
        if not refresh and saved and saved[0].date() == now.date() and (
                section not in ("caps", "history", "peers") or (now - saved[0]).total_seconds() < 900):
            result[section] = saved[1]
            return
        try:
            data = await asyncio.to_thread(_request, section, code, *params)
        except (OSError, HTTPException, EOFError, zlib.error, ValueError, TypeError, KeyError, IndexError, OverflowError):
            if saved:
                result[section] = saved[1]
                result["stale"].append(section)
            else:
                result["failed"].append(section)
            return
        if len(_cache) >= 384 and key not in _cache:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (now, data)
        result[section] = data

    if page in ("ownership", "related"):
        await load(page)
        result["ok"] = page in result
        owners = result.get("ownership")
        if owners and owners["date"] and not owners["top"]:
            await load("top", owners["date"])
            if "top" in result:
                result["ownership"] = dict(owners, top=result.pop("top"))
    elif page == "financials":
        await load("reports")
        result["ok"] = "reports" in result
    elif page == "chain":
        await asyncio.gather(load("profile"), load("business"))
        result["ok"] = "profile" in result or "business" in result
    elif page == "valuation":
        await asyncio.gather(load("history"), load("dividends"))
        result["ok"] = "history" in result
        if result["ok"]:
            history = result["history"]
            if "dividends" in result:
                result["dividend"] = _dividend_yield(history, result.pop("dividends"))
            if history["board"]:
                await load("peers", history["board"], history["date"])
    else:
        await asyncio.gather(load("profile"), load("business"), load("caps"))
        result["ok"] = len(result["failed"]) < 3
    return result
