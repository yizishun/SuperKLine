"""MCP queries over the panel's public news sources and private, read-only event timelines."""

import hashlib
import re
import sqlite3
import time
from contextlib import closing

import news_analysis
import news_article
import news_events
import news_feed


def _error(code, message):
    return dict(ok=False, error=code, message=message)


def _valid_limit(limit):
    return type(limit) is int and 1 <= limit <= 100


def _card(symbol, row):
    # Only public display fields. Preserve the panel's edition-specific identifier,
    # including Futu revisions, without exposing the internal lookup metadata.
    return dict(news_events.snapshot(row), ref=news_analysis._ref(symbol, row))


def feed(symbol, limit=20):
    """Read the same grouped articles and cache age as the chart, without AI notes."""
    if not _valid_limit(limit):
        return _error("invalid_limit", "资讯条数应为 1 至 100。")
    try:
        symbol = news_events._symbol(symbol)
    except ValueError:
        return _error("unsupported_news", "请提供含市场后缀的证券代码。")
    try:
        data = news_feed.fetch(symbol)
        now = int(time.time())
        sources = []
        for status in data["sources"]:
            source = {k: status[k] for k in ("provider", "state", "updated", "count", "stale")}
            stamp = source["updated"]
            source["ageSeconds"] = max(0, now - stamp) if stamp is not None else None
            sources.append(source)
        items = [dict(_card(symbol, group), related=[_card(symbol, r) for r in group["related"]])
                 for group in data["items"][:limit]]
        if not items and not any(s["state"] == "ok" for s in sources):
            return dict(_error("news_unavailable", "资讯源暂不可用，不能据此判断没有报道。"),
                        symbol=symbol, sources=sources)
        return dict(ok=True, symbol=symbol, sources=sources, updated=data["updated"],
                    items=items, total=len(data["items"]))
    except (ValueError, KeyError, TypeError, OSError, news_events.EventError):
        return _error("news_unavailable", "暂时无法核对资讯列表，请稍后重试。")


_ARTICLE_ERRORS = {
    "stale": "资讯记录已更新或过期，请重新查询该证券的资讯列表。",
    "mismatch": "原文与所选版本不一致，请重新查询资讯列表。",
    "restricted": "原文有访问限制，无法取得公开全文。",
    "incomplete": "未能核验完整正文，不以摘要代替全文。",
    "too_long": "原文超过读取上限。",
    "article_limited": "资讯源请求受限，请稍后重试。",
    "futu_login": "请在面板中重新连接富途。",
    "article_unavailable": "暂时无法核验原文。",
}


def article(symbol, ref):
    """Resolve a cached edition under this listing. Never accept a caller-supplied URL."""
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{64}", ref):
        return _error("invalid_ref", "请使用该证券资讯列表中的 ref。")
    try:
        symbol = news_events._symbol(symbol)
    except ValueError:
        return _error("unsupported_news", "请提供含市场后缀的证券代码。")
    try:
        for row in news_feed.cached_articles(symbol):
            if news_analysis._ref(symbol, row) == ref:
                card = _card(symbol, row)
                body, host = news_article.read(row)
                return dict(card, ok=True, symbol=symbol, host=host, body=body, bodyChars=len(body),
                            bodySha256=hashlib.sha256(body.encode()).hexdigest(), verifiedAt=int(time.time()))
        code = "stale"
    except news_article.ArticleError as exc:
        code = exc.code if exc.code in _ARTICLE_ERRORS else "article_unavailable"
    except (ValueError, KeyError, TypeError, OSError, news_events.EventError):
        code = "article_unavailable"
    return _error(code, _ARTICLE_ERRORS[code])


# Keep personal notes, search phrases, candidates and model explanations outside
# the projection, even if the event center adds fields or new user settings.
_EVENTS = """
SELECT e.id, e.title, s.symbol, s.name, e.created, e.updated, e.archived,
       min(a.time) AS first, max(a.time) AS last, count(a.id) AS count,
       count(*) OVER () AS total
FROM events e JOIN event_symbols s ON s.event_id=e.id
LEFT JOIN event_articles a ON a.event_id=e.id AND a.symbol=s.symbol
WHERE (? IS NULL OR s.symbol=?) AND (? IS NULL OR e.id=?)
GROUP BY e.id,s.symbol ORDER BY e.updated DESC,e.rowid DESC LIMIT ?
"""


def events(symbol=None, event_id=None, limit=20):
    """List tracked events, or the latest linked snapshots in chronological order."""
    if not _valid_limit(limit):
        return _error("invalid_limit", "事件或报道条数应为 1 至 100。")
    if event_id is not None and (not isinstance(event_id, str) or not re.fullmatch("[0-9a-f]{32}", event_id)):
        return _error("invalid_event", "请提供事件列表中的事件编号。")
    if symbol is not None:
        try:
            symbol = news_events._symbol(symbol)
        except ValueError:
            return _error("unsupported_news", "请提供含市场后缀的证券代码。")
    missing = _error("not_found", "未找到对应事件，请核对证券和事件编号。")
    try:
        path = news_events.DATABASE
        if not path.exists():
            return missing if event_id else dict(ok=True, events=[], total=0)
        # The regular event handler can migrate storage or mark articles as read.
        # Open an independent, read-only transaction across the list and detail.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            rows = db.execute(_EVENTS, (symbol, symbol, event_id, event_id, limit)).fetchall()
            results = []
            for row in rows:
                event = dict(row, archived=bool(row["archived"]))
                del event["total"]
                results.append(event)
            if event_id is None:
                return dict(ok=True, events=results, total=rows[0]["total"] if rows else 0)
            if not results:
                return missing
            event = results[0]
            articles = db.execute("""
                SELECT id, title, time, publisher, provider, url, summary
                FROM event_articles WHERE event_id=? AND symbol=?
                ORDER BY time DESC,id DESC LIMIT ?
            """, (event_id, event["symbol"], limit)).fetchall()
            event["articles"] = [news_events.snapshot(a) for a in reversed(articles)]
            return dict(ok=True, event=event)
    except (sqlite3.Error, OSError, TypeError, ValueError, news_events.EventError):
        return _error("event_storage", "暂时无法读取本机事件记录。")
