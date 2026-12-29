"""Recheck explicit observation criteria. No unattended general market searches."""

import json
import math
import time

import research_store as store
import research_positions as positions
import research_watch as watch
import research_watch_news as news
import scan_feeds
import scan_store
from tools import free_sources, foreign_daily

PRICE = {"price_above", "price_below", "price_range", "rise", "fall", "volume"}


def _volume(symbol, ts):
    """Compare six bars from one provider. Quote and daily volumes may have different units."""
    market = scan_feeds.market_for(symbol)
    if market == "CN":
        number, exchange = symbol.split(".")
        code = ("sh" if exchange == "XSHG" else "sz") + number
        data = free_sources._http_get_json(
            f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,8,", referer=None)
        if not data or set(data.get("data") or {}) != {code}:
            return None
        rows = free_sources._parse_tencent_kline_payload(data, "Asia/Shanghai", "day")
    else:
        data = foreign_daily.fetch_foreign_daily(symbol, limit=8)
        rows = (data or {}).get("rows", [])
    last = rows[-6:]
    dates = [scan_store.day(market, row["time"]) for row in last]
    volumes = [row["volume"] for row in last]
    if (len(last) != 6 or dates != sorted(set(dates)) or dates[-1] != scan_store.day(market, ts)
            or not all(math.isfinite(x) and x > 0 for x in volumes)):
        return None
    return 5 * volumes[-1] / sum(volumes[:-1])


def _matches(c, price, base, ratio):
    kind, v = c["kind"], c["value"]
    return {"price_above": price >= v, "price_below": price <= v,
            "price_range": v <= price <= c["upper"],
            "rise": scan_store._pct(price, base) >= v, "fall": scan_store._pct(price, base) <= -v,
            "volume": ratio is not None and ratio >= v}[kind]


def _valid(market, code, quote, since, ts):
    return (quote and quote.get("symbol") == code and quote["stamp"] >= since
            and math.isfinite(quote["price"]) and quote["price"] > 0
            and scan_store.valid_time(market, quote["stamp"], ts))


def check_retry_quote(lead, ts):
    """Defer a catch-up until the market provides a current, in-session quote."""
    market, code = lead["market"], lead["symbol"]
    quote = scan_feeds.quotes(market, [code]).get(code)
    if not _valid(market, code, quote, 0, max(ts, int(time.time()))):
        raise OSError("补查需要本交易时段的有效报价")


def research_quote(lead, ts, clock):
    """Only research may use the verified morning close. Never pass this to the matcher."""
    market, code = lead["market"], lead["symbol"]
    close, resume = scan_store.lunch_window(market, ts)
    since = lead.get("quoteAt", lead["stamp"])
    if close <= ts < resume:
        if market == "CN":
            from paper_market import fetch_morning_close
            bar = fetch_morning_close(code)
            if (bar and bar.get("symbol") == code and bar.get("stamp") == close
                    and type(bar.get("price")) is int and bar["price"] > 0 and since <= close):
                return dict(symbol=code, stamp=close, price=bar["price"]/1000)
        else:
            # No mainland minute feed for HK. Only accept a snapshot actually
            # timestamped at the break, never a restamped indicative price.
            q = scan_feeds.quotes(market, [code]).get(code)
            if (q and q["symbol"] == code and since <= q["stamp"] == close
                    and math.isfinite(q["price"]) and q["price"] > 0):
                return q
        raise OSError("等待复市行情核验")
    if not scan_store.window(market, ts)[0]:
        return None
    q = scan_feeds.quotes(market, [code]).get(code)
    ended = clock()
    if _valid(market, code, q, since, ended):
        # Only the outbox supplies this in-memory receipt on a private lead copy.
        # The later execution book must be at least as recent as the trigger.
        if "_resumeCheck" in lead:
            lead["_resumeCheck"]["stamp"] = q["stamp"]
        return q
    if close and (ts < close <= ended or since <= close and ts >= resume):
        # A lunch quote can still be cached in the first seconds after reopen.
        raise OSError("等待开盘后的新行情")
    return None


def matches_price(lead, price, ratio=None):
    """Match one fresh price against the original thresholds, without I/O."""
    if lead["kind"] == "market":
        delta = round((price / lead["base"] - 1) * 100, 8)
        return delta * lead["change"] > 0 and abs(delta) >= lead["threshold"]
    if lead["kind"] == "position":
        return any(positions.matches(c, price, lead["cost"], lead["high"], ratio)
                   for c in lead["criteria"])
    return any(_matches(c, price, lead["base"], ratio) for c in lead["criteria"])


def price_trigger(lead, ts, clock):
    q = research_quote(lead, ts, clock)
    if not q:
        return False
    if matches_price(lead, q["price"]):
        return True
    if any(c["kind"] == "volume" for c in lead["criteria"]):
        ratio = _volume(lead["symbol"], ts)
        if ratio is None:
            raise OSError("暂时无法核对成交量")
        if "_resumeCheck" in lead:
            lead["_resumeCheck"]["ratio"] = ratio
        return matches_price(lead, q["price"], ratio)
    return False


def refresh(lead, ts):
    with store.transaction() as db:
        if not watch.allowed(db, lead, ts):
            return False
    if lead["trigger"] != "price":
        return True
    return price_trigger(lead, ts, lambda: int(time.time()))


def _scheduled(db, w, ts):
    market = w["market"]
    for c in w["conditions"]:
        if c["kind"] != "time":
            continue
        stamp = watch.deadline(market, w["updated"], c["value"], morning=True)
        close = watch.deadline(market, w["updated"], c["value"])
        if w["since"] <= stamp <= ts < close:
            key = f"follow:{w['id']}:{w['version']}:{stamp}"
            if watch.queue(db, w, ts, "time", key, watch.label(c), stamp=stamp):
                return True
    return False


def _prices(db, w, ts, quote, volumes):
    code, market, data = w["symbol"], w["market"], w["runtime"]
    if not _valid(market, code, quote, w["since"], ts):
        return
    if data.get("since") != w["since"]:
        data = dict(since=w["since"])
    stamp, price = quote["stamp"], quote["price"]
    if w.get("management"):
        positions.prices(db,w,ts,price,stamp,volumes.get(code))
        if code in volumes:
            data["volumeAt"]=ts
            db.execute("UPDATE watches SET runtime=? WHERE id=?",(json.dumps(data),w["id"]))
        return
    if stamp < data.get("stamp", 0):
        return
    data["stamp"] = stamp
    base = data.setdefault("base", price)
    if code in volumes:
        data["volumeAt"] = ts
        data["volume"] = volumes[code]
    hits = {}
    for i, c in enumerate(w["conditions"]):
        kind = c["kind"]
        if kind not in PRICE:
            continue
        if kind == "volume" and volumes.get(code) is None:
            continue
        key = str(i)
        value = _matches(c, price, base, volumes.get(code))
        if value and not data.get(key):
            hits[key] = c
        if not value:
            data[key] = False
    if hits:
        key = f"threshold:{w['id']}:{w['version']}:{stamp}"
        title = "、".join(map(watch.label, hits.values()))
        if watch.queue(db, w, ts, "price", key, title, stamp=stamp,
                       price=price, base=base, criteria=list(hits.values())):
            data.update(dict.fromkeys(hits, True))
    db.execute("""UPDATE watches SET runtime=?,quote=CASE WHEN quoteAt<=? THEN ? ELSE quote END,
                  quoteAt=max(quoteAt,?),entryPrice=CASE WHEN entryPrice=0 THEN ? ELSE entryPrice END
                  WHERE id=?""", (json.dumps(data), stamp, price, stamp, price, w["id"]))


def _collect(rows, ts, stop):
    quotes, volumes = {}, {}
    for market in scan_store.ZONES:
        codes = [w["symbol"] for w in rows if w["market"] == market]
        for offset in range(0, len(codes), 80):
            if stop.is_set():
                return {}, {}
            try:
                quotes.update(scan_feeds.quotes(market, codes[offset:offset+80]))
            except (ValueError, OSError):
                continue
    # Round-robin expensive daily reads. Never perform I/O inside a DB transaction.
    for w in sorted(rows, key=lambda x: x["runtime"].get("volumeAt", 0)):
        if stop.is_set() or len(volumes) >= 3:
            break
        code = w["symbol"]
        if (_valid(w["market"], code, quotes.get(code), max(w["since"], w["runtime"].get("stamp", 0)),
                   int(time.time())) and ts - w["runtime"].get("volumeAt", 0) >= 300
                and any(c["kind"] == "volume" for c in w["conditions"])):
            try:
                volumes[code] = _volume(code, ts)
            except (ValueError, OSError, TypeError, AttributeError, KeyError):
                volumes[code] = None
    return quotes, volumes


def poll(stop):
    ts = int(time.time())
    with store.transaction(True) as db:
        watch.expire(db, ts)
        rows = watch.active(db, ts)
        if not rows:
            return
        by_id = {w["id"]: w for w in watch.eligible(db,ts)}
        pricing = []
        with scan_store.transaction() as conn:
            monitor=scan_store.config(conn)[1]["enabled"]
        for w in rows:
            article = by_id.get(w["id"])
            if w.get("management"):
                positions.timers(db,w,ts,news.pending(db,article,ts) if article else [])
                if monitor:
                    if scan_store.window("CN",ts)[0]:
                        pricing.append(w)
                    else:
                        r=w["management"][0]
                        if r["price"] and r["quoteAt"]:
                            positions.prices(db,w,ts,r["price"]/1000,r["quoteAt"],closing=True)
                continue
            if article and any(watch.queue(db, w, ts, "news", a["key"], a["title"], stamp=a["stamp"])
                               for a in news.pending(db, article, ts) if a["stamp"] > w["lastTrigger"]):
                continue
            if _scheduled(db, w, ts):
                continue
            if scan_store.window(w["market"], ts)[0] and any(c["kind"] in PRICE for c in w["conditions"]):
                pricing.append(w)
        revision = config_revision(db)
    if not pricing:
        return
    with scan_store.transaction() as conn:
        previous, settings, _, _ = scan_store.config(conn)
    if not settings["enabled"]:
        return
    quotes, volumes = _collect(pricing, ts, stop)
    if stop.is_set():
        return
    ended = int(time.time())
    with store.transaction(True) as db:
        with scan_store.transaction() as conn:
            if previous != scan_store.config(conn)[0] or revision != config_revision(db):
                return
        sampled = {(w["id"], w["version"], w["since"]) for w in pricing}
        for w in watch.active(db, ended):
            if (w["id"], w["version"], w["since"]) in sampled:
                _prices(db, w, ended, quotes.get(w["symbol"]), volumes)


def config_revision(db):
    return (store.config(db)["revision"], watch.config(db)["revision"])
