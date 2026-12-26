"""Tonghuashun F10 counterparty disclosures and matching CNINFO filings."""

import asyncio
import html
import json
import re
import time
import unicodedata
from datetime import date, datetime
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import chain_products
import company
from tools.cn_quotes import ZONE

_cache = {}
_reports = {}
_pending = {}
_ERRORS = (OSError, HTTPException, EOFError, ValueError, TypeError, IndexError, KeyError, OverflowError)
_LABELS = {"客户": "customer", "供应商": "supplier"}


def _anonymous(name):
    # Preserve the source's label. Never infer an identity from a rank or alias.
    text = re.sub(r"[\s,，、:：#()（）._-]", "", unicodedata.normalize("NFKC", name))
    if re.search(r"未披露|不披露|未公开|不公开|未具名|保密|匿名|某|[*×]{2,}", text):
        return True
    if re.fullmatch(r"(客户|供应商|供货商|customer|supplier|client)(代号|编号)?[A-Z\d]+", text, re.I):
        return True
    token = re.sub(r"客户|供应商|供货商|厂商|单位|公司|企业|集团|关联方|及其|采购商|"
                   r"关联|子公司|下属|及|customer|supplier|client|代号|编号|排名|名称|第|前|大|名|家|号",
                   "", text, flags=re.I)
    return not token or bool(re.fullmatch(r"[一二三四五六七八九十甲乙丙丁戊零\d]+|[A-Za-z]{1,2}\d*|[Xx]{3,}", token))


def _text(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", s)).split())


def _amount(s):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(亿|万)?元?", s)
    if not match:
        raise ValueError("Missing disclosure amount")
    unit = {"亿": 100_000_000, "万": 10_000, None: 1}[match[2]]
    return company._number(match[1]) * unit, unit * .005


def _share(s):
    if not re.fullmatch(r"\d+(?:\.\d+)?%", s) or float(s[:-1]) > 100:
        raise ValueError("Invalid disclosure percentage")
    return float(s[:-1])


def _group(block, chart):
    header, _, table = block.partition("</div>")
    title = re.match(r"\s*前([1-5])大(客户|供应商)", header)
    if not title:
        raise ValueError("Missing disclosure title")
    side = _LABELS[title[2]]
    items = chart[side]
    if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get("name"), str)
                                              for item in items):
        raise ValueError("Unexpected disclosure chart")
    if items and items[-1]["name"] == "其他":
        items = items[:-1]
    body = re.search(r"<tbody\b[^>]*>(.*?)</tbody>", table, re.S)
    lines = re.findall(r"<tr\b[^>]*>(.*?)</tr>", body[1], re.S) if body else []
    if len(lines) != len(items) or len(lines) != int(title[1]):
        raise ValueError("Incomplete disclosure rows")
    rows = []
    for line, item in zip(lines, items):
        name, shown, ratio = [_text(v) for v in re.findall(r"<td\b[^>]*>(.*?)</td>", line, re.S)]
        if not name or name == "其他" or name != " ".join(item["name"].split()) or len(name) > 200:
            raise ValueError("Mismatched counterparty")
        # The chart reports 万元. Compare against the rounded visible table
        # before using the extra digits. Only the table contains the percentages.
        amount = company._number(item["y"]) * 10_000
        visible, tolerance = _amount(shown)
        if not 0 < amount < 1e16 or abs(visible - amount) > tolerance + 50:
            raise ValueError("Mismatched disclosure amount")
        rows.append(dict(name=name, amount=round(amount, 2), share=_share(ratio), anonymous=_anonymous(name)))
    amount = sum(r["amount"] for r in rows)
    share = sum(r["share"] for r in rows)
    if share > 100.03:
        raise ValueError("Impossible disclosure coverage")
    # Some issuers give a top-five total but only one or two individual rows.
    # Never present the wider total as the sum of those displayed names.
    totals = re.findall(r"<i>([^<]+)</i>", header)
    complete, reported = False, None
    if len(totals) == 2 and all(company._text(v) for v in totals):
        displayed, tolerance = _amount(totals[0])
        reported = _share(totals[1])
        complete = abs(amount - displayed) <= tolerance + 50 * len(rows) and abs(share - reported) <= .030001
    unnamed = [r for r in rows if r["anonymous"]]
    anonymous_share = reported if complete and len(unnamed) == len(rows) else round(sum(r["share"] for r in unnamed), 2)
    return side, dict(rows=rows, complete=complete, amount=amount if complete else None,
                      share=reported if complete else None, anonymousCount=len(unnamed), anonymousShare=anonymous_share)


def _parse(page, number):
    if not re.search(rf"<title>[^<]*\({number}\)\s*经营分析", page):
        raise ValueError("Wrong issuer or unavailable F10 page")
    panel = re.search(r'<div\b[^>]*\bid\s*=\s*"provider"[^>]*>', page)
    if not panel:
        if 'id="observe"' in page and "providerflash" not in page:
            return dict(ok=False, reason="empty")
        raise ValueError("Missing provider section")
    content = page[panel.end():]
    data = re.search(r'<div\b[^>]*\bid\s*=\s*"providerflash"[^>]*>(.*?)</div>', content, re.S)
    if not data:
        raise ValueError("Missing disclosure dates")
    chart = json.loads(data[1])
    first = re.search(r'<a\b[^>]*class="operateTab"[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</a>', content)
    day = company._date(first[1]) if first else ""
    if not day or not isinstance(chart, dict) or day != max(chart) or not isinstance(chart[day], dict):
        raise ValueError("Unverified disclosure period")
    # Only the first, visible tab belongs to this date. An absent side must
    # not silently inherit a supplier or customer from a previous report.
    current = re.split(r'<div class="m_tab_content\b[^"]*\bnone\b', content[:data.start()], maxsplit=1)[0]
    blocks = re.split(r'<div class="m_charts_tit">', current)[1:]
    groups = dict(_group(block, chart[day]) for block in blocks)
    if not groups or len(groups) != len(blocks) or set(groups) != set(chart[day]):
        raise ValueError("Mismatched disclosure groups")
    return dict(ok=True, date=day, customers=groups.get("customer"), suppliers=groups.get("supplier"))


def _download(url, timeout=5):
    req = Request(url, headers={"User-Agent": "SuperKLine/1.0"})
    with urlopen(req, timeout=timeout) as response:
        raw = response.read(company._LIMIT + 1)
    if len(raw) > company._LIMIT:
        raise ValueError("Oversize disclosure response")
    return raw


def _request(url, number):
    raw = _download(url)
    encoding = "utf-8-sig" if b"utf-8" in raw[:1024].lower() else "gb18030"
    page = raw.decode(encoding)
    # The transaction tables and management review are separate disclosures
    # on one public page. They can have different dates and fail independently.
    try:
        data = _parse(page, number)
    except _ERRORS:
        data = dict(ok=False, reason="unavailable")
    try:
        products = chain_products.extract(page, number)
        if not company._date(products["date"]):
            raise ValueError("Missing review date")
    except _ERRORS:
        products = {}
    return dict(data, products=products)


async def _shared(key, fn, *args):
    task = _pending.get(key)
    if not task:
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        _pending[key] = task
        task.add_done_callback(lambda _: _pending.pop(key, None))
    return await asyncio.shield(task)


def _matching_reports(doc, number, day, title):
    matches = {}
    for row in doc["announcements"] or []:
        if not isinstance(row, dict) or row.get("secCode") != number or row.get("adjunctType") != "PDF":
            continue
        # Shenzhen typically returns just the title, Shanghai prefixes the issuer.
        # Exclude summaries, foreign-language versions, notices and other periods.
        issuer = company._text(row.get("secName")).replace(" ", "")
        text = _text(company._text(row.get("shortTitle"))).replace(" ", "")
        if not text:
            full = _text(company._text(row.get("announcementTitle"))).replace(" ", "")
            text = full.removeprefix(issuer).lstrip("：:")
        text = text.removeprefix(issuer).lstrip("：:")
        match = re.fullmatch(title + r"(?:全文)?([（(](?:修订|更新|更正)(?:后|版|稿)?[）)])?", text)
        path = company._text(row.get("adjunctUrl"))
        file = re.fullmatch(r"finalpage/(\d{4}-\d{2}-\d{2})/([0-9]+)\.PDF", path)
        if not match or not file or file[2] != str(row.get("announcementId")):
            continue
        try:
            published = datetime.fromtimestamp(row["announcementTime"] / 1000, ZONE).date().isoformat()
            if published != file[1] or company._date(published) <= day:
                continue
        except _ERRORS:
            continue
        key = (published, bool(match[1]))
        matches.setdefault(key, {})[path] = dict(reportUrl="https://static.cninfo.com.cn/" + path,
                                                reportTitle=text, reportPublished=published)
    return matches[max(matches)] if matches else {}


def _find_report(number, day):
    kind = "年度报告" if day.endswith("-12-31") else "半年度报告"
    title = day[:4] + "年" + kind
    # The year-specific search occasionally returns only a summary. Try the
    # issuer's public list, retaining exactly the same period and title checks.
    for phrase in (title, kind):
        query = urlencode(dict(searchkey=f"{number} {phrase}", pageNum=1, pageSize=20))
        doc = json.loads(_download("https://www.cninfo.com.cn/new/fulltextSearch/full?" + query, timeout=2))
        latest = _matching_reports(doc, number, day, title)
        if latest:
            break
    return next(iter(latest.values())) if len(latest) == 1 else {}


async def report(symbol, day, refresh=False):
    """Find a full annual or interim filing for this issuer and this exact period."""
    if (not isinstance(symbol, str) or not company._STOCK.fullmatch(symbol) or not isinstance(day, str)
            or not re.fullmatch(r"(?:19|20)[0-9]{2}-(?:06-30|12-31)", day)
            or day >= datetime.now(ZONE).date().isoformat()):
        return {}
    key = (symbol, day)
    saved = _reports.get(key)
    if not refresh and saved and time.monotonic() - saved[0] < (21_600 if saved[1] else 300):
        return dict(saved[1])
    try:
        link = await _shared(key, _find_report, symbol[:6], day)
    except _ERRORS:
        link = {}
    if not link and saved and saved[1]:
        return dict(saved[1])
    if len(_reports) >= 256 and key not in _reports:
        _reports.pop(next(iter(_reports)))
    _reports[key] = time.monotonic(), link
    return dict(link)


async def fetch(symbol, refresh=False):
    if not isinstance(symbol, str) or not company._STOCK.fullmatch(symbol):
        return dict(ok=False, reason="unavailable", products={})
    url = f"https://basic.10jqka.com.cn/{symbol[:6]}/operate.html"
    result = dict(symbol=symbol, source="同花顺 F10", url=url + "#provider", stale=False, historical=False,
                  date="", customers=None, suppliers=None, products={},
                  reportUrl="", reportTitle="", reportPublished="")
    saved = _cache.get(symbol)
    if not refresh and saved and time.monotonic() < saved[0]:
        data = saved[1]
    else:
        try:
            data = await _shared(symbol, _request, url, symbol[:6])
        except _ERRORS:
            data = dict(ok=False, reason="unavailable", products={})
        if saved and data.get("reason") == "unavailable" and saved[1]["ok"]:
            result["stale"] = True
            data = dict(saved[1], products=data.get("products", {}))
        if saved and not data.get("products") and saved[1].get("products"):
            result["stale"] = True
            data = dict(data, products=saved[1]["products"])
        if data.get("reason") != "unavailable" or data.get("products"):
            if len(_cache) >= 128 and symbol not in _cache:
                _cache.pop(next(iter(_cache)))
            ttl = 300 if result["stale"] or data.get("reason") == "unavailable" else 21_600
            data = dict(data, stale=result["stale"])
            _cache[symbol] = time.monotonic() + ttl, data
    if data["ok"]:
        period, today = date.fromisoformat(data["date"]), datetime.now(ZONE).date()
        months = (today.year - period.year) * 12 + today.month - period.month
        result["historical"] = (months, today.day) > (18, period.day)
        result.update(await report(symbol, data["date"], refresh=refresh and not result["stale"]))
    return {**result, **data}
