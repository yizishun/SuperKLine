"""Optional mainland industry paths and explained themes from Tonghuashun F10."""

import asyncio
import re
from datetime import datetime
from html import unescape
from http.client import HTTPException
from urllib.request import Request, urlopen

from company import _STOCK
from tools.cn_quotes import ZONE

_LIMIT = 1_000_000
_cache = {}

# The provider also lists regional, index and ownership tags as "concepts".
_NON_THEME = re.compile(
    r"同花顺|指数|成份股|成分股|MSCI|标普|富时|中国AI\s*50|沪深300|沪股通|深股通|融资融券|"
    r"高股息精选|基金重仓|持股$|参股|国企改革|板块$|自贸区|大湾区|新区$|特区$|西部大开发|"
    r"京津冀|长三角一体化|东北振兴|自由贸易港", re.I
)


def _plain(fragment):
    return " ".join(unescape(re.sub(r"<[^>]*>", "", fragment)).split())


def _path(page):
    match = re.search(r"三级行业分类[：:]\s*<span\b[^>]*>([^<（(]+)", page)
    if not match:
        raise ValueError("Missing industry hierarchy")
    levels = [s.strip() for s in unescape(match[1]).split("--")]
    if len(levels) != 3 or any(not s or len(s) > 40 for s in levels):
        raise ValueError("Invalid industry hierarchy")
    return levels


def _concepts(page, issuer):
    if 'class="gnContent"' not in page:
        raise ValueError("Missing concept table")
    # Pair only adjacent concept and explanation rows. Never pick the leader stocks
    # from the other columns or attach the next concept's explanation.
    rows = re.findall(r"<tr\b([^>]*)>(.*?)</tr>", page, re.S)
    concepts = {}
    for (_, row), (attrs, detail) in zip(rows, rows[1:]):
        if 'class="extend_content"' not in attrs:
            continue
        match = re.search(r'<td\b[^>]*class="gnName"[^>]*>(.*?)</td>', row, re.S)
        if not match:
            continue
        name = _plain(match[1])
        reason = _plain(detail)
        if not name or len(name) > 32 or name == issuer + "概念" or _NON_THEME.search(name):
            continue
        if reason in ("", "-", "--", "暂无", "暂无解析") or re.search(r"(?:注册|办公)地址|公司地址|公司注册地", reason):
            continue
        excerpt = reason if len(reason) <= 72 else reason[:71].rstrip() + "…"
        concepts.setdefault(name, excerpt)
        if len(concepts) == 6:
            break
    return [dict(name=k, reason=v) for k, v in concepts.items()]


def _read(url, code, section):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=5) as response:
        raw = response.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("Oversize industry response")
    page = raw.decode("gb18030")
    title = re.search(r"<title>([^<]+?)\(([0-9]{6})\)\s*(行业对比|概念题材)_F10", page)
    if not title or title[2] != code or title[3] != ("行业对比" if section == "field" else "概念题材"):
        raise ValueError("Unexpected issuer or F10 section")
    return _path(page) if section == "field" else _concepts(page, title[1].strip())


async def fetch(symbol, refresh=False):
    if not isinstance(symbol, str) or not _STOCK.fullmatch(symbol):
        return {"ok": False}
    code = symbol[:6]
    base = f"https://basic.10jqka.com.cn/{code}/"
    today = datetime.now(ZONE).date()
    result = dict(symbol=symbol, path=[], concepts=[], stale=False, pathUrl=base + "field.html",
                  conceptUrl=base + "concept.html")

    async def load(section, key, url):
        cache_key = (symbol, section)
        saved = _cache.get(cache_key)
        if not refresh and saved and saved[0] == today:
            result[key] = saved[1]
            return
        try:
            values = await asyncio.wait_for(asyncio.to_thread(_read, url, code, section), timeout=6)
        except (OSError, HTTPException, EOFError, ValueError, asyncio.TimeoutError):
            if saved:
                result[key] = saved[1]
                result["stale"] = True
            return
        if len(_cache) >= 256 and cache_key not in _cache:
            _cache.pop(next(iter(_cache)))
        _cache[cache_key] = (today, values)
        result[key] = values

    await asyncio.gather(load("field", "path", result["pathUrl"]), load("concept", "concepts", result["conceptUrl"]))
    result["ok"] = bool(result["path"] or result["concepts"])
    return result
