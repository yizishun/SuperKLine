"""Public, listing-specific news for the local portfolio panel."""

import hashlib
import json
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit

import news_auth
from holdings import HOME


_CACHE = HOME / "news-cache.sqlite3"
_FRESH = 600
_STALE = 86400
_LIMIT = 64
_MAX_BYTES = 3_000_000
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="news")
_LOCK = threading.Lock()
_INFLIGHT = {}


def _listing(symbol):
    # Never guess a mainland exchange from a bare code, or mix ADRs with HK listings.
    if not isinstance(symbol, str) or len(symbol) > 28:
        raise ValueError("Invalid symbol")
    code, _, market = symbol.rpartition(".")
    if market in {"XSHG", "XSHE", "SH", "SZ"} and re.fullmatch("[0-9]{6}", code):
        suffix = {"XSHG": "SH", "XSHE": "SZ"}.get(market, market)
        return f"{code}.{suffix}"
    if market == "HK" and re.fullmatch("[0-9]{1,5}", code) and int(code):
        return f"{int(code)}.HK"
    if market == "US" and re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*", code):
        return symbol
    raise ValueError("Unsupported symbol")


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


def _plain(value, limit):
    if not isinstance(value, str):
        return ""
    parser = _Text()
    parser.feed(value[:limit * 4])
    parser.close()
    text = " ".join("".join(parser.parts).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _link(url):
    if not isinstance(url, str) or len(url) > 4096 or re.search(r'[\s\\\x00-\x1f<>"\x7f]', url):
        return ""
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and "@" not in parts.netloc
                and parts.port in (None, 443)
                and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", parts.hostname or "")):
            return url
    except ValueError:
        pass
    return ""


def _article(provider, raw, now):
    if not isinstance(raw, dict):
        return None
    lb = provider == "longbridge"
    stamp = str(raw.get("published_at" if lb else "datetime"))
    if not re.fullmatch("[0-9]{9,10}", stamp) or not 946684800 <= int(stamp) <= now + 300:
        return None
    title = _plain(raw.get("title" if lb else "headline"), 512)
    summary = _plain(raw.get("description" if lb else "summary"), 4096)
    if not title and not summary:
        return None
    # Short flashes often have just a description. Keep it intact for the reader.
    if not title:
        title = summary if len(summary) <= 64 else summary[:63] + "…"
    url = _link(raw.get("url")) or _link(raw.get("source_url"))
    key = str(raw.get("id") or "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", key):
        key = hashlib.sha256((url or stamp + title).encode()).hexdigest()[:24]
    return dict(id=f"{provider}:{key}", title=title, summary=summary, url=url, time=int(stamp),
                publisher=_plain(raw.get("source"), 100), provider=provider)


def _group(rows):
    """Only group exact links or matching headlines close in time, never similar tickers."""
    groups = []
    seen, links, urls, titles = set(), set(), {}, {}
    for row in sorted(rows, key=lambda item: item["time"], reverse=True):
        url = row["url"].partition("#")[0]
        key = row["provider"], url
        if row["id"] in seen or (url and key in links):
            continue
        seen.add(row["id"])
        links.add(key)
        title = unicodedata.normalize("NFKC", row["title"]).casefold()
        group = urls.get(url)
        if not group and len(title) >= 8 and not title.endswith("…"):
            match = titles.get(title)
            if match and match["time"] - row["time"] < 86400:
                group = match
        if group:
            group["related"].append(row)
        else:
            group = dict(row, related=[])
            groups.append(group)
        titles[title] = group
        if url:
            urls[url] = group
    return groups


def _read(provider, listing, token, now):
    headers = {"Accept": "application/json", "User-Agent": "SuperKLine/1.0"}
    if provider == "longbridge":
        host = "openapi.longbridge.com"
        path = f"/v1/content/{listing}/news"
        headers.update({"Authorization": "Bearer " + token, "Accept-Language": "zh-CN"})
    else:
        host = "finnhub.io"
        today = datetime.fromtimestamp(now, timezone.utc).date()
        query = {"symbol": listing[:-3], "from": today - timedelta(days=6), "to": today}
        path = "/api/v1/company-news?" + urlencode(query)
        headers["X-Finnhub-Token"] = token

    # No redirects, proxying or secrets in URLs. Never relay error bodies.
    with closing(HTTPSConnection(host, timeout=7)) as conn:
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                return {401: "expired", 403: "forbidden", 429: "limited"}.get(response.status, "error"), []
            body = response.read(_MAX_BYTES + 1)
    if len(body) > _MAX_BYTES or token.encode() in body:
        return "error", []
    data = json.loads(body.decode("utf-8"))
    if provider == "longbridge":
        if not isinstance(data, dict) or data.get("code") not in (0, "0"):
            return "error", []
        data = data.get("data")
        data = data.get("items") if isinstance(data, dict) else None
    if not isinstance(data, list):
        return "error", []
    rows = [row for raw in data[:500] if (row := _article(provider, raw, now))]
    return ("error" if data and not rows else "ok"), rows


def _cache(provider, listing, now, rows=None):
    """Store one bounded, public snapshot per feed, separate from the broker database."""
    try:
        _CACHE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _CACHE.exists():
            _CACHE.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(_CACHE, timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS snapshots (provider TEXT, symbol TEXT, "
                       "updated INTEGER, body TEXT, PRIMARY KEY(provider, symbol))")
            if rows is None:
                record = db.execute("SELECT updated, body FROM snapshots WHERE provider=? AND symbol=?",
                                    (provider, listing)).fetchone()
                if record and 0 <= now - record[0] < _STALE:
                    return record[0], json.loads(record[1])
            else:
                db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?)",
                           (provider, listing, now, json.dumps(rows, ensure_ascii=False)))
                db.execute("DELETE FROM snapshots WHERE updated <= ? OR rowid IN (SELECT rowid FROM "
                           "snapshots ORDER BY updated DESC, rowid DESC LIMIT -1 OFFSET ?)",
                           (now - _STALE, _LIMIT))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass  # A cache failure must not take the online feed down.
    return None, []


def _source(provider, listing, refresh):
    now = int(time.time())
    updated, rows = None, []
    try:
        token = news_auth.credential(provider)
        state = "ok" if token else "missing"
        if token:
            updated, rows = _cache(provider, listing, now)
            if refresh or updated is None or now - updated >= _FRESH:
                state, fresh = _read(provider, listing, token, now)
                if state == "ok":
                    updated, rows = int(time.time()), fresh
                    _cache(provider, listing, updated, rows)
                elif state == "expired":
                    news_auth.invalidate(provider, token)
    except news_auth.AuthError as exc:
        state = exc.state
        if state != "missing":
            updated, rows = _cache(provider, listing, now)
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        state = "error"
    return dict(provider=provider, state=state, updated=updated, count=len(rows),
                stale=state != "ok" and updated is not None), rows


def _providers(listing):
    return ("longbridge", "finnhub") if listing.endswith(".US") else ("longbridge",)


def cached_articles(symbol):
    """Resolve analysis selections against our own public snapshots, without network I/O."""
    listing = _listing(symbol)
    now = int(time.time())
    return [row for key in _providers(listing) for row in _cache(key, listing, now)[1]]


def fetch(symbol, *, refresh=False):
    listing = _listing(symbol)
    providers = _providers(listing)
    with _LOCK:
        batch = _INFLIGHT.get(listing)
        if not batch:
            batch = [_POOL.submit(_source, key, listing, refresh) for key in providers]
            _INFLIGHT[listing] = batch
    try:
        results = [job.result() for job in batch]
    finally:
        with _LOCK:
            if _INFLIGHT.get(listing) is batch:
                del _INFLIGHT[listing]
    sources = [status for status, _ in results]
    articles = [row for _, items in results for row in items]
    return dict(symbol=symbol, sources=sources, items=_group(articles),
                updated=max((s["updated"] for s in sources if s["updated"]), default=None))
