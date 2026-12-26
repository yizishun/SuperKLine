"""Public ETF baskets and constituent quotes. No broker or portfolio state."""

import json
import math
import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tools import cn_quotes

FEED_ERRORS = (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, OverflowError)


def _read(url, form=None, limit=2_000_000):
    body = urlencode(form).encode() if form is not None else None
    req = Request(url, body, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=4) as response:
        return response.read(limit)


def listed_code(code):
    return isinstance(code, str) and re.fullmatch(r"(?:5[12368]|15)[0-9]{4}", code) is not None


def is_etf_name(name):
    return isinstance(name, str) and "ETF" in name.upper() and "联接" not in name


@lru_cache(maxsize=1)
def _directory(day):
    # Parse the public data array, never execute the script. Filter locally so
    # neither search terms nor the account's list are sent to the directory.
    raw = _read("https://fund.eastmoney.com/js/fundcode_search.js", limit=6_000_000)
    match = re.fullmatch(r"var r\s*=\s*(\[.*\]);?", raw.decode("utf-8-sig").strip(), re.S)
    if not match:
        raise ValueError("Invalid fund directory")
    funds = {}
    for row in json.loads(match[1]):
        if not isinstance(row, list) or len(row) < 3 or not is_etf_name(row[2]):
            continue
        code, _, name = row[:3]
        if listed_code(code):
            symbol = code + (".XSHG" if code.startswith("5") else ".XSHE")
            funds[symbol] = name
    if not funds:
        raise ValueError("No listed ETFs")
    return [{"symbol": symbol, "name": name} for symbol, name in funds.items()]


def directory():
    return {"items": _directory(datetime.now(cn_quotes.ZONE).date())}


def _identity(text, code):
    # Read only the two scalar fields. Never evaluate provider JavaScript.
    match = re.search(r'var fS_name\s*=\s*"([^"]+)";\s*var fS_code\s*=\s*"([0-9]{6})"', text)
    if not match or match[2] != code:
        raise ValueError("Unexpected fund identity")
    name = match[1]
    return name if is_etf_name(name) else ""


@lru_cache(maxsize=128)
def _profile(code, day):
    try:
        raw = _read(f"https://fund.eastmoney.com/pingzhongdata/{code}.js", limit=2048)
        return _identity(raw.decode("utf-8", "ignore"), code)
    except FEED_ERRORS:
        # A broker can abbreviate the ETF name. Verify against a second public name.
        symbol = code + (".XSHG" if code.startswith("5") else ".XSHE")
        name = cn_quotes.fetch_book(symbol)["name"]
        if not is_etf_name(name):
            raise ValueError("ETF identity unavailable")
        return name


def _stock(code, market):
    suffix = {"1": "XSHG", "0": "XSHE"}.get(market)
    if not suffix or not re.fullmatch(r"(?:60|68|00|30)[0-9]{4}", code):
        return None
    symbol = f"{code}.{suffix}"
    return symbol if cn_quotes.supports_symbol(symbol) else None


def _number(value):
    n = float(str(value).replace(",", ""))
    if not math.isfinite(n) or n < 0:
        raise ValueError("Invalid basket value")
    return n


def _basket(code, manager, day, data):
    if manager == "华夏":
        info = data["data"]
        base = {item["label"]: item["value"] for item in info["baseInfoContent"]}
        if base["基金代码"] != code or info["secondDate"] != day:
            raise ValueError("Wrong basket")
        nav = next((v["value"] for v in info["firstContent"] if "单位资产净值" in v["label"]), None)
        parts = ((r["stockCode"], r["stockName"], r["shareNumber"],
                  {"上海市场": "1", "深圳市场": "0", "上海证券交易所": "1",
                   "深圳证券交易所": "0"}.get(r["listingMarket"])) for r in info["stockResponseList"])
    else:
        info = data["pcf_info"][0]
        if info["FundID"] != code or info["TradingDay"] != day.replace("-", ""):
            raise ValueError("Wrong basket")
        nav = info["NAVperCU"]
        parts = ((r["secucode"], r["secuname"], r["secuno"],
                  {"101": "1", "102": "0", "XSHG": "1", "XSHE": "0"}.get(r["exchangeCode"])) for r in data["stock_info"])
    nav = _number(nav)
    if not nav:
        raise ValueError("Missing net assets")
    rows = []
    seen = set()
    for ticker, name, quantity, market in parts:
        symbol = _stock(ticker, market)
        if not symbol:  # Excludes cash (159900), non-equities and other markets.
            continue
        if not isinstance(name, str) or not name:
            raise ValueError("Invalid stock name")
        if symbol in seen:
            raise ValueError("Duplicate component")
        seen.add(symbol)
        rows.append(dict(symbol=symbol, name=name, shares=_number(quantity or 0)))
    if not rows or not any(r["shares"] for r in rows):
        raise ValueError("No mainland equities")
    return dict(source=manager + "基金", date=day, nav=nav, rows=rows)


@lru_cache(maxsize=48)
def _daily(code, manager, day):
    if manager == "华夏":
        raw = _read("https://www.chinaamc.com/front/front/out/etf/tradeList",
                    dict(fundCode=code, queryDate=day, instType=""))
    else:
        raw = _read("https://www.jsfund.cn/servlet/json",
                    dict(funcNo="742002", product_code=code, query_date=day))
    return _basket(code, manager, day, json.loads(raw))


@lru_cache(maxsize=64)
def _report(code, today):
    url = ("https://fundmobapi.eastmoney.com/FundMNewApi/FundMNInverstPosition"
           f"?FCODE={code}&deviceid=Wap&plat=Wap&product=EFund&version=2.0.0")
    doc = json.loads(_read(url))
    day = date.fromisoformat(doc["Expansion"])
    if day > today or not doc["Success"]:
        raise ValueError("Invalid disclosure")
    rows = []
    for r in doc["Datas"]["fundStocks"]:
        symbol = _stock(r["GPDM"], r["NEWTEXCH"])
        if symbol and isinstance(r["GPJC"], str) and r["GPJC"]:
            rows.append(dict(symbol=symbol, name=r["GPJC"], weight=_number(r["JZBL"])))
    if len({r["symbol"] for r in rows}) != len(rows) or sum(r["weight"] for r in rows) > 101:
        raise ValueError("Invalid portfolio")
    return dict(source="天天基金", date=day.isoformat(), rows=rows)


def _quotes(tickers, now):
    result = {}
    for start in range(0, len(tickers), 80):
        batch = tickers[start:start + 80]
        text = cn_quotes.free_sources._http_get_text(cn_quotes.free_sources.TENCENT_SOURCE_URL + "/q=" + ",".join(batch))
        if not text:
            continue
        for key, value in re.findall(r'v_((?:sh|sz)[0-9]{6})="([^"]+)"', text):
            fields = value.split("~")
            if key not in batch or len(fields) < 31 or fields[2] != key[2:]:
                continue
            try:
                stamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=cn_quotes.ZONE)
                last, prev = _number(fields[3] or 0), _number(fields[4])
            except ValueError:
                continue
            if prev and stamp <= now + timedelta(minutes=1):
                result[key] = (stamp, prev, last)
    return result


def _snapshot(basket, now):
    tickers = [("sh" if row["symbol"].endswith("XSHG") else "sz") + row["symbol"][:6]
               for row in basket["rows"]]
    quotes = _quotes(tickers, now)
    latest = max((q[0] for q in quotes.values()), default=None)
    daily = "nav" in basket
    # A previous session's close cannot value today's basket using its own prior close.
    session = date.fromisoformat(basket["date"]) if daily else latest.date() if latest else None
    rows = []
    for ticker, part in zip(tickers, basket["rows"]):
        weight, change = part.get("weight"), None
        quote = quotes.get(ticker)
        if quote and quote[0].date() == session:
            _, prev, last = quote
            if daily and part["shares"]:
                weight = 100 * part["shares"] * prev / basket["nav"]
            if last:
                change = 100 * (last / prev - 1)
        contribution = weight * change / 100 if weight is not None and change is not None else None
        rows.append(dict(symbol=part["symbol"], name=part["name"], weight=weight,
                         change=change, contribution=contribution))
    status, delay = cn_quotes._book_timing(now, latest or now)
    if not latest or latest.date() != session:
        latest = None
        delay = max(60, delay)
    return dict(source=basket["source"], date=basket["date"], daily=daily, rows=rows,
                as_of=latest.strftime("%Y-%m-%d %H:%M:%S") if latest else None,
                status=status, refresh_after=max(10, delay) if rows else max(3600, delay))


def fetch(symbol, *, profile=False):
    if not isinstance(symbol, str) or not re.fullmatch(r"(?:5[12368][0-9]{4}\.XSHG|15[0-9]{4}\.XSHE)", symbol):
        return {"etf": False}
    now = datetime.now(cn_quotes.ZONE)
    today = now.date()
    code = symbol[:6]
    name = _profile(code, today)
    if profile or not name:
        return {"etf": bool(name)}
    return dict(name=name, **_snapshot(basket(code, name, today), now))


def basket(code, name, today):
    """Pick one dated basket, without requesting quotes for reported weights."""
    manager = next((m for m in ("华夏", "嘉实") if m in name), None)
    day = today - timedelta(days=max(0, today.weekday() - 4))
    if manager:
        try:
            return _daily(code, manager, day.isoformat())
        except FEED_ERRORS:
            pass  # The fallback has a separate date and disclosure label.
    return _report(code, today)
