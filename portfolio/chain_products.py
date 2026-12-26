"""Issuer-stated inputs and uses from the latest Tonghuashun F10 operating review."""

from datetime import date
from html import unescape
import re


def _review(page, number):
    title = re.search(r"<title>([^<]+?)\(([0-9]{6})\)\s*经营分析_F10", page)
    start = re.search(r"""<div\b[^>]*\bid=["']observe["'][^>]*>""", page)
    if not title or title[2] != number or not start:
        raise ValueError("Unexpected issuer or missing operating review")
    section = page[start.end():].split("<!-- 产品价格", 1)[0]
    tabs = re.findall(r'<a\b[^>]*class="operateTab"[^>]*>\s*([^<]*?)\s*</a>', section)
    panels = re.split(r'<div\b[^>]*class="[^"]*\bm_tab_content2\b[^"]*"[^>]*>', section)[1:]
    if not tabs or len(tabs) != len(panels) or len(tabs) != len(set(tabs)):
        raise ValueError("Unpaired review dates and texts")
    dates = [date.fromisoformat(v) for v in tabs]
    latest = max(dates)
    # The first <p> is a truncated preview. A missing full text in the latest
    # panel must never make a previous report appear under this date.
    panel = panels[dates.index(latest)]
    body = re.search(r'<p\b[^>]*class="f14 none clearfix pr"[^>]*>(.*?)</p>', panel, re.S)
    if not body:
        raise ValueError("Missing full operating review")
    text = re.sub(r"<br\s*/?>", "\n", body[1], flags=re.I)
    text = unescape(re.sub(r"<[^>]*>", "", text)).strip()
    if not text or text in ("--", "暂无数据"):
        raise ValueError("Empty operating review")
    return title[1].strip(), latest.isoformat(), text


_INPUT = re.compile(r"(?:主要)?原材?料(?:及零部件)?(?:主要)?(?:包括|为|是|有)")
_USE = re.compile(r"(?:广泛|主要)(?:应用于|用于|服务于)|应用于")
_CUSTOMER = re.compile(r"(?:主要客户(?:为|是|包括)|客户主要(?:为|是|包括))")
_INDIRECT = re.compile(
    r"行业|同行|竞争|产业|市场|上游|下游|供应商|客户|其他企业|通常|预计|计划|拟|未来|有望|可能|"
    r"未|不|并非|认为|如果|假设|潜在|预期|有待|研究|投资"
)
_PRODUCT = r"(?:产品|设备|解决方案|材料|模块|组件|系统)"
_PREFIXES = {
    _INPUT: re.compile(rf"(?:^|生产|经营|制造|所需|采购|所用|{_PRODUCT})的?$"),
    _USE: re.compile(rf"{_PRODUCT}(?:已被|被|已|可通过[^，,]{{1,35}}[，,])?$"),
    _CUSTOMER: re.compile(rf"(?:^|业务|{_PRODUCT})的?$"),
}
_TYPE = re.compile(r"(?:企业|厂商|提供商|制造商|运营商|集成商|经销商|生产商|设计公司|制造公司)$")
_GENERIC = re.compile(
    r"价格|成本|风险|波动|增长|采购|需求|供应|影响|销售|包括|以及|领域|市场|其他|各类|多种|部分|相关|"
    r"上述|某|等|主要|多个|众多|全球|龙头|知名|一线|领先|客户|有限|股份|第[一二三四五0-9]|加工的"
)


def _labels(value, customer):
    # Keep lists of types separate from named counterparties and anonymous ranks.
    value = re.sub(r"(?:等?(?:各个|多个)?(?:领域及场景|领域|行业|市场|场景)|等)$", "", value)
    if re.search(r"研发|尚未|不再|不能|存在|出现|上升|下降|未来|预计|增长|价格|有望|趋势", value):
        return
    for item in value.split("、"):
        item = re.sub(r"^(?:全球|国内外|境内外|各种等级的)(?:大型的)?", "", item.strip())
        parts = re.split(r"以及|(?<!饱)和|及", item)
        if customer and not all(_TYPE.search(s) for s in parts):
            parts = [item]
        for term in parts:
            name = term.strip()
            if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9+ -]{2,18}", name) or _GENERIC.search(name):
                continue
            if customer and not _TYPE.search(name):
                continue
            if name in ("公司", "集团", "企业", "厂商", "材料", "原材料", "产品", "设备", "客户", "物料",
                        "国内", "境内", "海外", "国际", "国外", "境外", "设计", "制造", "生产"):
                continue
            yield name


def extract(page, number):
    """Return dated evidence from this issuer only. An unsubstantiated side stays empty."""
    if not isinstance(page, str):
        raise ValueError("Expected a decoded operating page")
    issuer, day, text = _review(page, number)
    subject = re.compile(rf"^(?:{re.escape(issuer)}|本?公司|本?集团)")
    up, down = {}, {}
    for row in re.split(r"[。；;！？\n]", text):
        line = re.sub(r"^(?:报告期内|目前|其中|此外)[，,]", "", row.strip())
        actor = subject.match(line)
        if not actor:
            continue
        for pattern, side in ((_INPUT, up), (_USE, down), (_CUSTOMER, down)):
            found = pattern.search(line, actor.end(), 64)
            if not found or len(side) >= 6:
                continue
            before = line[actor.end():found.start()]
            if _INDIRECT.search(before) or re.search(r"[，,].+", before) or not _PREFIXES[pattern].search(before):
                continue
            value, *rest = re.split(r"[，,]", line[found.end():], maxsplit=2)
            examples = pattern is _USE and bool(rest) and rest[0].startswith("包括")
            end = found.end() + len(value) + (1 + len(rest[0]) if examples else 0)
            evidence = line[:end]
            if len(evidence) > 96:
                continue
            customer = pattern is _CUSTOMER or found[0].endswith("服务于")
            for phrase in ([value, rest[0][2:]] if examples else [value]):
                for name in _labels(phrase, customer):
                    if len(side) < 6:
                        side.setdefault(name, evidence)

    def nodes(items):
        return [dict(name=name, evidence=evidence) for name, evidence in items.items()]

    return dict(date=day, up=nodes(up), down=nodes(down))
