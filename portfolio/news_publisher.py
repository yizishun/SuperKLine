"""Extract the article behind a news link, rejecting previews and unrelated pages."""

import json
import re
import unicodedata
from html import unescape
from html.parser import HTMLParser

from news_http import ArticleError

_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_SKIP = set("aside footer nav form script style noscript template svg iframe figure button address".split())
_BLOCK = set("p h2 h3 h4 h5 h6 li blockquote tr".split())
_NOISE = re.compile(r"(?:^|[ _-])(?:ads?|advertisement|inarticle-ad|related|promo|social|share|"
                    r"newsletter|recommended|comments?|byline|sidebar|metadata)(?:$|[ _-])")
_LOCKED = re.compile(r"(?:subscribe|sign in|register|log in) (?:now )?to (?:keep reading|continue|read|access|unlock)"
                     r"|(?:unlock|subscribe for) (?:this|the full) article|(?:登录|订阅)后(?:查看|阅读)", re.I)
_CUT = re.compile(r"(?:\.{3}|…)[\s\])]*$|(?:read (?:the )?full (?:story|article)|continue reading|"
                  r"view (?:the )?full (?:story|article)|阅读全文|继续阅读)[\s.→»]*$", re.I)


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = True
        if tag in {"br", "p", "li", "div"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = False


def plain(value, limit):
    if not isinstance(value, str):
        return ""
    parser = _Text()
    parser.feed(value[:limit * 4])
    parser.close()
    text = " ".join("".join(parser.parts).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def text_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", unescape(value)).casefold() if c.isalnum())


def _structured(data):
    if isinstance(data, list):
        for child in data:
            yield from _structured(child)
    elif isinstance(data, dict):
        types = data.get("@type", [])
        if isinstance(types, str):
            types = [types]
        if isinstance(types, list) and any(str(t).endswith(("Article", "BlogPosting")) for t in types):
            yield data
        for key in ("@graph", "mainEntity"):
            yield from _structured(data.get(key))


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.headlines = []
        self.schema = []
        self.bodies = []
        self.stack = []
        self.skip = False
        self.region = None
        self.target = None
        self.locked = self.next_page = False

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        if tag in _VOID:
            if tag == "meta" and attrs.get("property") == "og:title":
                self.headlines.append(attrs.get("content", ""))
            if tag == "link" and attrs.get("rel") == "next":
                self.next_page = True
            if tag == "br" and not self.skip and self.target is not None:
                self.target.append("\n")
            return
        if len(self.stack) >= 256:
            raise ArticleError("incomplete")
        self.stack.append((tag, self.skip, self.region, self.target))
        if self.skip:
            return
        flags = " ".join(attrs.get(k, "") for k in ("class", "id", "data-testid")).lower()
        continuation = attrs.get("data-testid") == "read-more" or "read-more-wrapper" in flags
        if self.region and ("paywall" in flags or "subscription-gate" in flags):
            self.locked = True
        if tag == "script" and attrs.get("type", "").lower().startswith("application/ld+json"):
            self.target = "json"
        elif tag == "button" and self.region and ("readmore" in flags or
                                                 attrs.get("aria-label", "").lower() == "story continues"):
            self.region["expand"] = True
            self.skip = True
        elif (tag in _SKIP or _NOISE.search(flags) or "hidden" in attrs or attrs.get("aria-hidden") == "true"
              or (not continuation and "display:none" in attrs.get("style", "").replace(" ", "").lower())):
            self.skip = True
        elif tag in ("h1", "title"):
            self.target = []
        elif tag == "article" and self.region:
            self.skip = True  # Embedded previews of other stories
        elif self.region and continuation:
            # Yahoo publishes the second half inline behind its expansion button.
            self.region["continued"] = len(self.region["text"])
        elif (attrs.get("itemprop") == "articleBody" or
              set(flags.split()).intersection(("article-body", "article__body", "entry-content"))):
            self.region = {"body": True, "text": []}
            self.target = self.region["text"]
        elif tag == "article" or (not self.region and "article-content" in flags.split()):
            self.region = {"body": False, "text": []}
            self.target = None
        elif self.region:
            if tag in _BLOCK:
                self.target = self.region["text"]
                self.target.append("\n")
            elif tag in ("td", "th") and self.target is not None:
                self.target.append(" ")

    def handle_data(self, data):
        if not self.skip and self.target == "json":
            try:
                self.schema.extend(_structured(json.loads(data)))
            except (ValueError, RecursionError):
                pass
        elif not self.skip and self.target is not None:
            self.target.append(data)

    def handle_endtag(self, tag):
        if not any(entry[0] == tag for entry in self.stack):
            return
        while self.stack:
            name, skip, region, target = self.stack.pop()
            if not self.skip:
                if name in ("h1", "title") and isinstance(self.target, list):
                    self.headlines.append("".join(self.target))
                if name in _BLOCK and self.region:
                    self.region["text"].append("\n")
                if self.region is not region and name == tag:
                    self.bodies.append(self.region)
            self.skip, self.region, self.target = skip, region, target
            if name == tag:
                break


def _text(lines):
    return "\n\n".join(" ".join(line.split()) for line in lines if line.strip())


def _locked(node):
    parts = node.get("hasPart", [])
    for section in [node, *(parts if isinstance(parts, list) else [parts])]:
        if isinstance(section, dict) and str(section.get("isAccessibleForFree", "")).lower() in ("false", "0"):
            return True
    return False


def extract(html: str, title: str, summary: str) -> str:
    """Return one complete public story. Never use a page description as a body."""
    page = _Page()
    try:
        page.feed(html)
        page.close()
    except (ValueError, AssertionError, RecursionError):
        raise ArticleError("incomplete") from None

    wanted = text_key(title)
    matches = [d for d in page.schema if isinstance(d.get("headline"), str) and text_key(d["headline"]) == wanted]
    if page.locked or any(_locked(d) for d in matches):
        raise ArticleError("restricted")
    if not wanted or not (matches or any(text_key(h) == wanted for h in page.headlines)):
        raise ArticleError("mismatch")
    if page.next_page or page.region:
        raise ArticleError("incomplete")

    bodies = [d for d in page.bodies if d["body"]] or page.bodies
    candidates = set()
    for region in bodies:
        parts = region["text"]
        if region.get("expand") and not "".join(parts[region.get("continued", len(parts)):]).strip():
            raise ArticleError("incomplete")
        content = _text("".join(parts).splitlines())
        if _LOCKED.search(content):
            raise ArticleError("restricted")
        if content:
            candidates.add(content)
    structured = [_text(unescape(d["articleBody"]).splitlines()) for d in matches if isinstance(d.get("articleBody"), str)]
    if len(candidates) == 1:
        body = candidates.pop()
    elif structured:
        body = max(structured, key=len)
    else:
        raise ArticleError("incomplete")
    if _LOCKED.search(body):
        raise ArticleError("restricted")
    normalized = text_key(body)
    if (_CUT.search(body) or len(normalized) < 180 or normalized in text_key(summary)
            or any(len(text_key(text)) > len(normalized) * 1.15 for text in structured)):
        raise ArticleError("incomplete")
    for article in matches:
        count = str(article.get("wordCount", ""))
        if re.fullmatch(r"[0-9]{1,8}", count) and len(body.split()) < int(count) * .8:
            raise ArticleError("incomplete")
    return body
