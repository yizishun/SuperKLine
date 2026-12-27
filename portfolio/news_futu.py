"""Mainland stock news via Futu WebAPI news.search, using the existing quote:read grant."""

import hashlib
import re
from html.parser import HTMLParser

import futu_client
import news_tencent
from news_http import ArticleError
from news_publisher import plain, text_key

STOCK = re.compile(r"(?:(?:60|68)[0-9]{4}\.SH|(?:00|30)[0-9]{4}\.SZ)")
_BLOCKS = set("p div h1 h2 h3 h4 h5 h6 ul ol li blockquote tr".split())
_INLINE = set("span a strong em b i u s sub sup font table tbody thead tfoot td th".split())


def _issuer(listing):
    if not STOCK.fullmatch(listing):
        raise ValueError("Unsupported stock")
    code, market = listing.split(".")
    # A bare number as a news keyword misses most A-share stories. Resolve it
    # independently of the UI and require the exact exchange, code and type.
    data = futu_client.request("stock-search", code)
    rows = data.get("items") if isinstance(data, dict) else None
    if isinstance(rows, list):
        for row in rows:
            if (isinstance(row, dict) and row.get("code") == f"{market}.{code}"
                    and row.get("sec_type") == "STOCK" and isinstance(row.get("sc_name"), str)):
                return row["sc_name"].strip()
    raise futu_client.FutuError("富途未能确认证券简称。")


def _card(raw, name):
    if not isinstance(raw, dict) or raw.get("news_type") not in ("POST", "FLASH", "REPORT"):
        return None
    key, stamp = str(raw.get("news_id")), str(raw.get("publish_time"))
    if not re.fullmatch("[0-9]{1,20}", key) or not re.fullmatch("[0-9]{13}", stamp):
        return None
    if raw.get("files"):
        return None  # The attached document may contain the rest of the story.
    title = plain(raw.get("title"), 512)
    if not title:
        return None
    url = raw.get("source_url")
    if not isinstance(url, str) or not news_tencent.LINK.fullmatch(url):
        # source_url on FLASH often points at the same rolling live feed.
        path = "flash" if raw["news_type"] == "FLASH" else "post"
        url = f"https://news.futunn.com/{path}/{key}"
    content = raw.get("content")
    content = content if isinstance(content, str) else ""
    summary = plain(raw.get("abstract"), 4096)
    # Short flashes often repeat the whole body as their abstract. Do not
    # persist that duplicate, or mistake a cached abstract for the full text.
    if summary and text_key(summary) == text_key(plain(content, 4097)):
        summary = ""
    publisher = plain(raw.get("source"), 100)
    if raw["news_type"] == "REPORT":
        publisher = (publisher + " · 研报资讯") if publisher else "研报资讯"
    return dict(id="futu:" + key, provider="futu", time=int(stamp) // 1000, title=title,
                publisher=publisher, url=url, summary=summary,
                _issuer=name, _revision=hashlib.sha256(content.encode()).hexdigest())


def fetch(listing, now):
    name = _issuer(listing)
    rows = futu_client.news_search(name)
    result = []
    code = listing[:6]
    malformed = False
    for raw in rows:
        if isinstance(raw, dict) and (raw.get("files") or
                                      raw.get("news_type") in ("NOTICE", "VIDEO", "FEED", "OTHER")):
            continue
        card = _card(raw, name)
        if not card or not 946684800 <= card["time"] <= now + 300:
            malformed = True
            continue
        # news.search is a keyword search. Do not turn loose search hits or
        # HK-only trading flows into news about the corresponding A share.
        title = card["title"]
        if text_key(name) not in text_key(title) and code not in title:
            continue
        if code not in title and re.search(r"南向资金|北水|港股异动|港股通[持净]|港股卖空", title):
            continue
        result.append(card)
    if malformed and not result:
        raise futu_client.FutuError("富途资讯格式异常。")
    return result


class _Body(HTMLParser):
    """Parse a single content fragment. Unclosed paragraphs or hidden text fail closed."""

    def __init__(self):
        super().__init__()
        self.tags = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        props = dict(attrs)
        if ("hidden" in props or props.get("aria-hidden") == "true" or
                re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", props.get("style") or "", re.I)):
            raise ArticleError("incomplete")
        if tag in ("br", "img", "hr"):
            self.parts.append("\n")
            return
        if len(self.tags) >= 128 or tag not in _BLOCKS | _INLINE:
            raise ArticleError("incomplete")
        if tag in _BLOCKS:
            self.parts.append("\n")
        self.tags.append(tag)

    def handle_endtag(self, tag):
        if not self.tags or self.tags.pop() != tag:
            raise ArticleError("incomplete")
        if tag in _BLOCKS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("\t")

    def handle_startendtag(self, tag, attrs):
        if tag in ("br", "img", "hr"):
            self.handle_starttag(tag, attrs)
        else:
            super().handle_startendtag(tag, attrs)

    def handle_data(self, data):
        self.parts.append(data)


def _body(raw, card):
    content = raw.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ArticleError("incomplete")
    parser = _Body()
    try:
        parser.feed(content)
        parser.close()
    except (ValueError, AssertionError, RecursionError):
        raise ArticleError("incomplete") from None
    body = "".join(parser.parts).strip()
    if re.search(r"(?:登录|订阅|付费|开通会员)后(?:查看|阅读)|解锁全文|开通会员阅读", body):
        raise ArticleError("restricted")
    if (parser.tags or not content.rstrip().endswith(">") or
            re.search(r"继续阅读|查看全文|阅读全文|点击阅读原文|(?:…|\.{3})\s*$", body)):
        raise ArticleError("incomplete")
    # FLASH has a dedicated full content field, sometimes identical to its
    # abstract. Accept that form only for a complete, punctuated flash.
    abstract = text_key(plain(raw.get("abstract"), 4096))
    if text_key(body) in abstract and not (raw["news_type"] == "FLASH" and text_key(body) == abstract
                                          and re.search(r"[。！？.!?][）】”」]?$", body)):
        raise ArticleError("incomplete")
    if (news_tencent.REPORT.search(card["title"]) and "<table" not in content and
            (news_tencent.LINK.fullmatch(card["url"]) or "腾讯自选股" in body)):
        # The syndicated copy omits Tencent's tabular rankings. Require all
        # original paragraphs in order, in addition to the verified table.
        full = news_tencent.read(card["url"], card["title"])
        remaining = text_key(full)
        for line in body.splitlines():
            part = text_key(line)
            if part:
                _, found, remaining = remaining.partition(part)
                if not found:
                    raise ArticleError("mismatch")
        return full, "gu.qq.com"
    return body, "webapi.futunn.com"


def requery(issuer):
    """Retrieve a fresh list for one server-resolved name, without caching its bodies."""
    try:
        return futu_client.news_search(issuer)
    except futu_client.FutuError as exc:
        raise ArticleError({401: "futu_login", 403: "restricted", 429: "article_limited"}.get(
            exc.status, "article_unavailable")) from None


def read(article, *, rows=None):
    """Check the selected edition, even when several readings share one fresh response."""
    if rows is None:
        rows = requery(article["_issuer"])
    matches = [r for r in rows if isinstance(r, dict) and "futu:" + str(r.get("news_id")) == article["id"]]
    if not matches:
        raise ArticleError("stale")
    if len(matches) != 1 or _card(matches[0], article["_issuer"]) != article:
        raise ArticleError("mismatch")
    return _body(matches[0], article)
