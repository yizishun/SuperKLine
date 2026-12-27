"""Event-only keyword search. Never add these hits to a listing's news feed."""

import json
import re
import unicodedata
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

import futu_client
import news_auth
import news_futu
from news_http import ArticleError
from news_publisher import plain, text_key

_QUERY = re.compile(r"[\u3400-\u9fffA-Za-z0-9 .&+-]{2,32}")
_STATUS = {401: "expired", 403: "forbidden", 429: "limited"}
_MAX_BYTES = 3_000_000


def matches(query, row):
    """Require every literal term. 'AI' can match 'AI芯片' but not 'chair'."""
    text = row["title"] + "\n" + row.get("summary", "")
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", text)
    words = unicodedata.normalize("NFKC", query).casefold().split()
    for word in words:
        pattern = re.escape(word)
        if word[0].isascii() and word[0].isalnum():
            pattern = r"(?<![a-z0-9])" + pattern
        if word[-1].isascii() and word[-1].isalnum():
            pattern += r"(?![a-z0-9])"
        if not re.search(pattern, text):
            return False
    return bool(words)


def _longbridge(path):
    token = news_auth.credential("longbridge")
    if not token:
        return "missing", {}
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
               "Accept-Language": "zh-CN", "User-Agent": "SuperKLine/1.0"}
    with closing(HTTPSConnection("openapi.longbridge.com", timeout=8)) as conn:
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                if response.status == 401:
                    news_auth.invalidate("longbridge", token)
                return _STATUS.get(response.status, "error"), {}
            data = response.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES or token.encode() in data:
        return "error", {}
    result = json.loads(data.decode("utf-8"))
    if (not isinstance(result, dict) or result.get("code") not in (0, "0")
            or not isinstance(result.get("data"), dict) or token in json.dumps(result, ensure_ascii=False)):
        return "error", {}
    return "ok", result["data"]


def _longbridge_card(raw):
    if not isinstance(raw, dict):
        return None
    key = str(raw.get("id"))
    stamp = str(raw.get("publish_at_timestamp"))
    if not re.fullmatch("[0-9]{1,20}", key) or not re.fullmatch("[0-9]{9,10}", stamp):
        return None
    # The search service inserts <mark> around individual characters.
    title = plain(raw.get("title") or raw.get("title_zh"), 512)
    if not title:
        return None
    return dict(id="longbridge:" + key, provider="longbridge", time=int(stamp), title=title,
                summary=plain(raw.get("description") or raw.get("description_zh"), 4096),
                publisher=plain(raw.get("source_name") or raw.get("source_name_zh"), 100),
                url=f"https://longbridge.com/zh-CN/news/{key}", _lb_search=True)


def search(provider, query, now):
    """Search one approved phrase. Return normalized cards with in-memory reading metadata."""
    if not isinstance(query, str) or not _QUERY.fullmatch(query) or not any(c.isalnum() for c in query):
        return "error", []
    try:
        if provider == "futu":
            rows = futu_client.news_search(query)
        elif provider == "longbridge":
            state, data = _longbridge("/v1/search/news?" + urlencode({"k": query}))
            if state != "ok":
                return state, []
            rows = data.get("news_list")
            if not isinstance(rows, list) or len(rows) > 500:
                return "error", []
        else:
            return "error", []
        results = []
        for raw in rows:
            card = news_futu._card(raw, query) if provider == "futu" else _longbridge_card(raw)
            if not card or not 946684800 <= card["time"] <= now + 300 or not matches(query, card):
                continue
            if provider == "futu":
                # Reuse this edition, including duplicate-ID detection, without
                # issuing a second search for each subsequent full-text read.
                card["_futu_rows"] = [item for item in rows if isinstance(item, dict)
                                      and str(item.get("news_id")) == str(raw["news_id"])]
            results.append(card)
        return "ok", results
    except futu_client.FutuError as exc:
        return _STATUS.get(exc.status, "error"), []
    except news_auth.AuthError as exc:
        return exc.state, []
    except (OSError, HTTPException, ValueError, TypeError, RecursionError, AssertionError):
        return "error", []


def read(article):
    """Check the exact edition before the common article length and preview checks."""
    if article["provider"] == "futu":
        rows = article.get("_futu_rows")
        if not isinstance(rows, list):
            raise ArticleError("stale")
        card = {k: article[k] for k in ("id", "title", "summary", "url", "publisher",
                                       "provider", "time", "_issuer", "_revision")}
        return news_futu.read(card, rows=rows)
    match = re.fullmatch(r"longbridge:([0-9]{1,20})", article["id"])
    if article["provider"] != "longbridge" or not match:
        raise ArticleError("mismatch")
    try:
        state, data = _longbridge("/v1/content/news/" + match[1])
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        raise ArticleError() from None
    if state != "ok":
        raise ArticleError({"forbidden": "restricted", "limited": "article_limited"}.get(
            state, "article_unavailable"))
    item = data.get("item")
    if (not isinstance(item, dict) or str(item.get("id")) != match[1]
            or str(item.get("published_at")) != str(article["time"])
            or not isinstance(item.get("title"), str) or text_key(item["title"]) != text_key(article["title"])):
        raise ArticleError("mismatch")
    body = item.get("body")
    if not isinstance(body, str) or not body.strip():
        raise ArticleError("incomplete")
    if re.search(r"(?:登录|订阅|付费|开通会员)后(?:查看|阅读)|解锁全文|开通会员阅读|"
                 r"(?:subscribe|sign in|log in) to (?:read|continue|access)", body, re.I):
        raise ArticleError("restricted")
    if re.search(r"继续阅读|查看全文|阅读全文|点击阅读原文|(?:…|\.{3}|continue reading)\s*$", body, re.I):
        raise ArticleError("incomplete")
    return re.sub(r"!?\[([^\]\n]*)\]\(https?://[^)\n]*\)", r"\1", body), "openapi.longbridge.com"
