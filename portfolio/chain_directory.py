"""Match public disclosures to current mainland equity issuers locally.

Only fixed pages of the public issuer directory leave the process. Neither
the supplied names, the selected product nor any portfolio data enter a URL.
"""

import asyncio
from datetime import date, datetime
import re
from urllib.parse import urlencode

import company
import market
from tools.cn_quotes import ZONE

_SIZE = 500
_cache = {}
_pending = {}


def _page(number):
    params = urlencode(dict(
        reportName="RPT_F10_ORG_BASICINFO",
        columns="SECUCODE,SECURITY_NAME_ABBR,ORG_NAME,TRADE_MARKET,SECURITY_TYPE,LISTING_STATE,LISTING_DATE,PRODUCT_NAME",
        filter='(SECURITY_TYPE_CODE in ("058001001","058001008"))(LISTING_STATE="0")',
        pageSize=_SIZE, pageNumber=number, sortColumns="SECUCODE", sortTypes=1, source="WEB", client="WEB"))
    url = "https://datacenter.eastmoney.com/securities/api/data/v1/get?" + params
    result = company._read(url, "https://data.eastmoney.com/")["result"]
    count, pages, rows = result["count"], result["pages"], result["data"]
    if (not 1 <= number <= pages <= 24 or pages != (count + _SIZE - 1) // _SIZE
            or not isinstance(rows, list) or len(rows) != min(_SIZE, count - (number - 1) * _SIZE)):
        raise ValueError("Incomplete issuer directory page")
    return count, rows


def _legal(name):
    # Require a complete legal name, not a stock short name or an anonymized
    # counterparty. Never remove qualifiers, group clauses or subsidiary names.
    return (isinstance(name, str) and 6 <= len(name) <= 120 and name.endswith(("有限公司", "股份公司"))
            and not re.search(r"客户|供应商|关联方|下属公司|及其|某|匿名|保密|第[一二三四五六七八九十0-9]+名|[×*、,，;；/\s]", name)
            and not re.fullmatch(r"(?:公司)?[A-Z0-9甲乙丙丁戊]+(?:集团)?(?:股份)?有限公司", name))


def _index(pages, today):
    count = pages[0][0]
    issuers, seen, previous = {}, set(), ""
    if sum(len(rows) for _, rows in pages) != count:
        raise ValueError("Missing issuer pages")
    for total, rows in pages:
        if total != count:
            raise ValueError("Issuer directory changed during download")
        for row in rows:
            if row["SECUCODE"] <= previous:
                raise ValueError("Duplicate or unordered security")
            previous = row["SECUCODE"]
            full = row["ORG_NAME"]
            if not _legal(full):
                continue
            if full in seen:
                issuers.pop(full, None)
                continue
            seen.add(full)
            symbol = market._symbol(row)
            name = company._text(row["SECURITY_NAME_ABBR"])
            # The public Shanghai/Shenzhen table also lists STAR Market CDRs.
            expected = "中国存托凭证" if symbol and symbol.startswith("689") else "A股"
            if (not symbol or not name or row["SECURITY_TYPE"] != expected or row["LISTING_STATE"] != "0"
                    or not row["LISTING_DATE"] or date.fromisoformat(row["LISTING_DATE"][:10]) > today
                    or not row["TRADE_MARKET"].startswith("上交所" if symbol.endswith("XSHG") else "深交所")):
                continue
            tokens = company._text(row["PRODUCT_NAME"]).split("、")
            products = tuple(dict.fromkeys(token.strip() for token in tokens if token.strip()))
            issuers[full] = (dict(symbol=symbol, name=name, fullName=full), products)
    return issuers


async def _fetch(today):
    gate = asyncio.Semaphore(3)

    async def page(n):
        async with gate:
            try:
                return await asyncio.to_thread(_page, n)
            except (TimeoutError, ConnectionError):
                # Retry only the affected page, under the original overall deadline.
                return await asyncio.to_thread(_page, n)

    first = await page(1)
    pages = (first[0] + _SIZE - 1) // _SIZE
    remaining = await asyncio.gather(*(page(n) for n in range(2, pages + 1)))
    return _index([first, *remaining], today)


async def _directory(refresh=False):
    today = datetime.now(ZONE).date()
    if not refresh and today in _cache:
        return _cache[today]
    loop = asyncio.get_running_loop()
    task = _pending.get(loop)
    if task is None:
        task = loop.create_task(asyncio.wait_for(_fetch(today), timeout=15))
        _pending[loop] = task
        task.add_done_callback(lambda _: _pending.pop(loop, None))
    try:
        data = await asyncio.shield(task)
    except market._ERRORS + (AttributeError, asyncio.TimeoutError):
        return None
    _cache.clear()
    _cache[today] = data
    return data


async def resolve(names, refresh=False):
    """Only unique, exact, complete legal names produce a company link."""
    if isinstance(names, str):
        names = [names]
    wanted = [name for name in names or () if _legal(name)]
    if not wanted:
        return {}
    issuers = await _directory(refresh) or {}
    return {name: dict(issuers[name][0]) for name in wanted if name in issuers}


# Explicit F10 product terms only. Blind suffix matching would, for example,
# pull 激光器件 into 光器件 or 工程机械设备结构件 into a component search.
_VARIANTS = {
    "光器件": ("有源光器件", "无源光器件", "光通信器件"),
    "集成电路芯片": ("集成电路",),
    "结构件": ("电子精密结构件", "精密结构件", "光模块结构件"),
    "PCB": ("印制电路板", "印刷电路板"),
    "正极材料": ("锂离子电池正极材料", "锂电池正极材料", "三元正极材料", "磷酸铁锂正极材料"),
    "负极材料": ("锂离子电池负极材料", "锂电池负极材料", "石墨负极材料"),
    "隔膜": ("锂电池隔膜", "电池隔膜", "锂离子电池隔膜"),
    "电解液": ("锂电池电解液", "锂离子电池电解液"),
    "氢氧化锂": ("电池级氢氧化锂",),
    "碳酸锂": ("电池级碳酸锂",),
    "铜箔": ("锂电铜箔", "电解铜箔"),
}
_GENERIC = {
    "其他", "产品", "原料", "材料", "原材料", "机械", "部件", "零部件", "元器件", "设备", "配件",
    "能源", "新能源", "服务", "技术服务", "贸易", "物流", "商品", "行业", "应用", "芯片", "业务",
    "电池", "电子", "电子产品", "半导体", "金属", "化工", "化工产品", "半成品", "零配件", "汽车",
}


async def related(product, exclude=""):
    """Return product examples, [] if no match, or None if the directory failed."""
    if (not isinstance(product, str) or not re.fullmatch(r"[A-Za-z0-9一-龥]{2,32}", product)
            or product in _GENERIC or product.isdigit()
            or re.search(r"其他|上游|下游|客户|供应商|采购|销售|厂商|提供商|公司|企业|方向|领域|及|或", product)):
        return []
    options = (product, *_VARIANTS.get(product, ()))
    matches = []
    directory = await _directory()
    if directory is None:
        return None
    for issuer, products in directory.values():
        if issuer["symbol"] == exclude:
            continue
        for rank, term in enumerate(options):
            if term in products:
                matches.append((rank, products.index(term), issuer["symbol"], dict(issuer, product=term)))
                break
    return [row[-1] for row in sorted(matches)[:6]]
