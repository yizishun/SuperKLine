"""Resolve a server-side news record to article text for one explicit reading."""

import html
import re
from urllib.parse import urlsplit

import news_http
import news_futu
import news_finance_search
from news_publisher import extract, text_key
from news_http import ArticleError


_MAX_BYTES = 96_000
_LB_ID = re.compile(r"longbridge:([0-9]{1,20})")
_END = re.compile(r"^(?:(?:### 相关股票|## 相关资讯与研究)\s*$|---\s*\n> \*\*免责声明)", re.M)


def _longbridge(article):
    match = _LB_ID.fullmatch(article["id"])
    if not match:
        raise ArticleError()
    # The article's advertised text/markdown alternate. Its front matter has
    # only the teaser, while the body and related links are separate sections.
    url = f"https://longbridge.com/zh-CN/news/{match[1]}.md"
    final, markdown = news_http.download(url)
    if final != url:
        raise ArticleError("mismatch")
    meta, sep, page = markdown.replace("\r\n", "\n").partition("\n---\n")
    if not sep or not meta.startswith("---\n") or 'type: "News"' not in meta.splitlines():
        raise ArticleError("incomplete")
    if f'url: "{url}"' not in meta.splitlines():
        raise ArticleError("mismatch")
    heading, _, rest = page.strip().partition("\n")
    if not heading.startswith("# ") or not re.search(r"(?m)^---\s*\n> \*\*免责声明", rest):
        raise ArticleError("incomplete")
    if text_key(heading) != text_key(article["title"]):
        raise ArticleError("mismatch")
    body = _END.split(rest, maxsplit=1)[0].strip()
    if re.search(r"登录后(?:查看|阅读)|订阅后(?:查看|阅读)|开通会员阅读|解锁全文", body):
        raise ArticleError("restricted")
    if re.search(r"继续阅读|查看全文|点击阅读原文|(?:…|\.{3})\s*$", body):
        raise ArticleError("incomplete")
    # Keep headings, lists, captions and table cells. Never forward media URLs.
    return re.sub(r"!?\[([^\]\n]*)\]\(https?://[^)\n]*\)", r"\1", body)


def read(article, *, futu_rows=None):
    """Return normalized public text and display host. Never slice a long article."""
    if article.get("_lb_search") or "_futu_rows" in article:
        body, host = news_finance_search.read(article)
    elif article["provider"] == "longbridge":
        body = _longbridge(article)
        host = "longbridge.com"
    elif article["provider"] == "futu":
        body, host = news_futu.read(article, rows=futu_rows)
    elif article["provider"] == "finnhub" and article.get("url"):
        url, page = news_http.download(article["url"])
        host = urlsplit(url).hostname
        body = extract(page, article["title"], article["summary"])
    else:
        raise ArticleError()
    body = re.sub(r"https?://[^\s<>]+", "", html.unescape(body), flags=re.I)
    body = "\n".join(line.strip() for line in body.splitlines() if line.strip())
    if len(body.encode("utf-8")) > _MAX_BYTES:
        raise ArticleError("too_long")
    normalized = text_key(body)
    if (len(normalized) < 20 or normalized == text_key(article["title"]) or "\ufffd" in body
            or normalized in text_key(article["summary"])):
        raise ArticleError("incomplete")
    return body, host
