"""One bounded scanner per market, owned by the local panel's lifespan."""

import json
import sqlite3
import threading
import time
from contextlib import asynccontextmanager

import scan_feeds
import scan_priority
import scan_store as store

BATCH = 80
INTERVAL = 3
FOCUS_INTERVAL = 30
_WAKE = {key: threading.Event() for key in (*store.ZONES, "test")}
_ERRORS = set()
SCOPE = {
    "CN": ("东方财富", "沪深 A 股和场内 ETF，不含北交所"),
    "HK": ("港交所", "股票、交易所买卖产品及房托基金"),
    "US": ("Nasdaq Trader", "美国上市证券，含 ETF 及部分权证，不含场外市场"),
}


def wake():
    for event in _WAKE.values():
        event.set()


def _now():
    return int(time.time())


def _priority():
    try:
        return scan_priority.load_priority(), ""
    except (sqlite3.Error, OSError):
        return [], "重点名单读取失败，仍可独立扫描公开目录。"


def _reset(p):
    p.update(checked=0, valid=0, stale=0, failed=0, lag=0, round=p["round"] + 1)


def _run(market, stop):
    now = _now()
    with store.transaction() as db:
        revision, settings, _, _ = store.config(db)
        if not settings["enabled"] or not settings["markets"][market]:
            return 120
        start, end = store.window(market, now)
        if not start:
            return min(60, end - now)
        p = store.progress(db, market)
        today = store.day(market, now)
        if p["day"] != today:
            p.update(day=today, round=0, total=0, due=0, focusDue=0, focusIndex=0, retry=0,
                     source="", note="", last=0, warning="", focusWarning="", issues=0)
            _reset(p)
        due = min(p["due"], p["focusDue"])
        if due > now:
            return min(due - now, FOCUS_INTERVAL)
        universe = []
        if p["total"]:
            universe = json.loads(db.execute("SELECT symbols FROM progress WHERE market=?", (market,)).fetchone()[0])

    focus, _ = _priority()
    focus = [r["symbol"] for r in focus if scan_feeds.market_for(r["symbol"]) == market]
    if not focus:
        p.update(focusIndex=0, focusDue=now + FOCUS_INTERVAL)
    focused = bool(focus) and p["focusDue"] <= now
    if focused:
        index = p["focusIndex"] % len(focus)
        batch = focus[index:index + BATCH]
        p["focusIndex"] = (index + len(batch)) % len(focus)
    elif p["due"] > now:
        # No focus securities: avoid waking every second just to re-read an empty list.
        with store.transaction(True) as db:
            if revision == store.config(db)[0]:
                store.save(db, market, p)
        return min(FOCUS_INTERVAL, p["due"] - now)
    elif universe:
        if p["checked"] == len(universe):
            _reset(p)
        batch = universe[p["checked"]:p["checked"] + BATCH]
    else:
        batch = []

    # No write transaction spans a public request. A settings change or a
    # session boundary invalidates work already in flight, even on resume.
    feed, quotes = None, None
    try:
        if batch:
            quotes = scan_feeds.quotes(market, batch)
        else:
            feed = scan_feeds.directory(market)
    except Exception:
        # Provider exceptions may include a request URL. Expose only fixed messages.
        pass
    ended = _now()
    if stop.is_set() or not start <= ended < end:
        return 1
    with store.transaction(True) as db:
        if revision != store.config(db)[0]:
            return 1
        if not batch:
            if not feed or not feed["items"]:
                p.update(due=ended + 300, warning="目录暂不可用，5 分钟后重试")
                store.save(db, market, p)
            else:
                symbols = sorted(feed["items"])
                p.update(total=len(symbols), source=feed["source"], note=feed["note"], warning="", due=ended)
                store.save(db, market, p, symbols)
            return 1

        stats = store.observe(db, market, batch, quotes or {}, set(focus), settings, ended)
        p["last"] = ended
        if focused:
            p["focusDue"] = ended + (INTERVAL if p["focusIndex"] else FOCUS_INTERVAL)
            p["focusWarning"] = ("重点报价暂不可用" if quotes is None else
                                 "部分重点报价缺失或过期" if stats["valid"] < len(batch) else "")
        elif quotes is None and p["retry"] < 2:
            p["retry"] += 1
            p.update(due=ended + 15 * p["retry"], warning="行情请求失败，将重试本批")
        else:
            p["retry"] = 0
            p["checked"] += len(batch)
            for key in ("valid", "failed", "stale"):
                p[key] += stats[key]
            p["lag"] = max(p["lag"], stats["lag"])
            p["issues"] = min(5, p["issues"] + 1) if quotes is None else 0
            p["warning"] = "重试失败，本批计入缺报" if quotes is None else ""
            delay = 15 * 2 ** (p["issues"] - 1) if p["issues"] else INTERVAL
            p["due"] = ended + max(delay, FOCUS_INTERVAL if p["checked"] == len(universe) else 0)
        store.save(db, market, p)
    return max(1, min(p["focusDue"], p["due"]) - ended)


def _maintenance():
    now = _now()
    with store.transaction() as db:
        _, _, due, _ = store.config(db)
        trim = db.execute("SELECT 1 FROM signals WHERE stamp<? LIMIT 1", (now - store.HISTORY,)).fetchone()
        trim = trim or db.execute("SELECT 1 FROM observations WHERE stamp<? LIMIT 1",
                                  (now - store.HISTORY,)).fetchone()
    if trim:
        with store.transaction(True) as db:
            db.execute("DELETE FROM signals WHERE stamp<?", (now - store.HISTORY,))
            db.execute("DELETE FROM observations WHERE stamp<?", (now - store.HISTORY,))
    if due and due <= now:
        store.run_test(now)
    return min(600, due - now) if due > now else 600


def _poll(key, stop):
    event = _WAKE[key]
    while not stop.is_set():
        event.clear()
        if stop.is_set():
            break
        try:
            delay = _maintenance() if key == "test" else _run(key, stop)
            _ERRORS.discard(key)
        except Exception:
            _ERRORS.add(key)
            delay = 30
        event.wait(max(1, delay))


@asynccontextmanager
async def lifespan(_app):
    stop = threading.Event()
    for key in _WAKE:
        threading.Thread(target=_poll, args=(key, stop), daemon=True, name="market-" + key).start()
    try:
        yield
    finally:
        stop.set()
        wake()


def _coverage(market, now, settings, p, focus):
    selected = settings["markets"][market]
    enabled = settings["enabled"] and selected
    start, end = store.window(market, now)
    current = p["day"] == store.day(market, now)
    if not enabled:
        status = "已关闭"
    elif market in _ERRORS:
        status = "扫描异常，正在重试"
    elif not start:
        status = "常规时段外"
    elif not current:
        status = "等待本日扫描"
    elif p["warning"]:
        status = p["warning"]
    elif not p["total"]:
        status = "正在加载目录"
    elif p["checked"] == p["total"]:
        status = "本轮完成"
    else:
        status = "扫描中"
    if enabled and current and start and p.get("focusWarning") and focus:
        status += " · " + p["focusWarning"]
    due = max(now, min(p["due"], p["focusDue"]) if focus else p["due"]) if current else now
    result = {k: p[k] for k in ("source", "note", "total", "checked", "valid", "failed", "stale",
                               "round", "lag", "last", "day")}
    source, note = SCOPE[market]
    result.update(source=p["source"] or source, note=p["note"] or note)
    return dict(result, market=market, open=bool(start), enabled=selected, status=status, priority=len(focus),
                priorityValid=sum(store.valid_time(market, row["stamp"], now) for row in focus) if enabled else 0,
                next=(due if start else end) if enabled else 0)


def snapshot(*, readonly=False, **filters):
    now = _now()
    focus, error = _priority() if not readonly else ([], "")
    with store.transaction() as db:
        revision, settings, due, test = store.config(db)
        focus = [r for r in focus if settings["markets"].get(scan_feeds.market_for(r["symbol"]))]
        for item in focus:
            row = db.execute("SELECT stamp FROM observations WHERE symbol=?", (item["symbol"],)).fetchone()
            item["stamp"] = row[0] if row else 0
        markets = [_coverage(m, now, settings, store.progress(db, m),
                             [r for r in focus if scan_feeds.market_for(r["symbol"]) == m])
                   for m in store.ZONES]
        result = store.candidates(db, now, **filters)
    if readonly:
        for m in markets:
            del m["priority"], m["priorityValid"]
        for item in result["signals"]:
            del item["priority"]
        return dict(ok=True, enabled=settings["enabled"], markets=markets, **result,
                    source="本机盯盘 · 腾讯行情", observed_at=now)
    if test:
        test["active"] = test["expires"] > now
    if "test" in _ERRORS:
        error = "本机测试或清理暂不可用，正在重试。"
    return dict(now=now, settings=settings, revision=revision, markets=markets, priority=focus,
                **result, testDue=due, test=test, error=error)
