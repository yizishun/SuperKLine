"""Manual end-of-day chart reviews. Only public prices and verified news can reach the model."""

import math
import re
from datetime import datetime, timedelta

import foreign_bars
import market_indices
import news_analysis
import news_benchmark
import news_feed
import news_model
import news_review_evidence
import news_review_model
from tools import cn_quotes

_MAX_DAYS = 60
_MAX_TEXT = 120_000


def _row(raw, now, close_hour):
    if not isinstance(raw, dict) or type(raw.get("time")) is not int:
        raise ValueError
    stamp = datetime.fromtimestamp(raw["time"], now.tzinfo)
    if (stamp > now or stamp.weekday() >= 5 or stamp.year < 1970 or
            (stamp.hour, stamp.minute, stamp.second) != (close_hour, 0, 0)):
        raise ValueError
    row = {k: raw[k] for k in ("open", "high", "low", "close", "volume")}
    if not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1e16 for v in row.values()):
        raise ValueError
    if not (0 < row["low"] <= min(row["open"], row["close"]) <=
            max(row["open"], row["close"]) <= row["high"] <= 1e10):
        raise ValueError
    return dict(row, date=stamp.date().isoformat())


def _prepare(args):
    symbol, mode, adjust = args["symbol"], args["mode"], args["adjust"]
    suffix = news_feed._listing(symbol).rsplit(".", 1)[1]
    market = "CN" if suffix in ("SH", "SZ") else suffix
    now = datetime.now(market_indices._ZONES[market])
    close_hour = 15 if market == "CN" else 16
    rows = args["rows"]
    if (mode not in ("day", "range") or adjust not in ("none", "forward", "backward") or
            not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_DAYS or (mode == "day") != (len(rows) == 1)):
        raise ValueError
    days = [_row(r, now, close_hour) for r in rows]
    previous = args.get("previous")
    prior = _row(previous, now, close_hour) if previous is not None else None
    times = [r["time"] for r in rows]
    # Same assignment as news_time: the prior close is inclusive, the new
    # close is exclusive. Without a prior bar do not infer missing sessions.
    start = previous["time"] if prior else times[0] - close_hour * 3600
    if any(a >= b for a, b in zip([start] + times, times)):
        raise ValueError
    refs = args["refs"]
    if (not isinstance(refs, list) or len(refs) > 6 or
            any(not isinstance(r, str) or not re.fullmatch(r"[0-9a-f]{64}", r) for r in refs)
            or len(set(refs)) != len(refs)):
        raise ValueError
    chosen = []
    if refs:
        cache = {news_analysis._ref(symbol, a): a for a in news_feed.cached_articles(symbol)}
        for ref in refs:
            article = cache.get(ref)
            if not article or not start <= article["time"] < times[-1]:
                raise LookupError("stale")
            day = next(d["date"] for t, d in zip(times, days) if article["time"] < t)
            published = datetime.fromtimestamp(article["time"], now.tzinfo).isoformat()
            chosen.append((ref, article, day, published))
    data = dict(symbol=symbol, mode=mode, market=market, adjust=adjust, days=days,
                benchmark=news_benchmark._INDEX[market][0], articles=[])
    return data, prior, chosen, now


def _change(start, end):
    return round((end / start - 1) * 100, 4) if start and end else None


def _returns(start, end, prices):
    stock = _change(start["close"], end["close"])
    index = _change(prices.get(start["date"]), prices.get(end["date"]))
    return dict(change=stock, index=index, spread=round(stock - index, 4) if index is not None else None)


def _statistics(data, prior, now):
    result = news_benchmark.fetch(data["symbol"], 0)
    valid = result.get("ok") and result.get("market") == data["market"] and result.get("step") == 0
    prices = {datetime.fromtimestamp(r["time"], now.tzinfo).date().isoformat(): r["close"]
              for r in result["rows"]} if valid else {}
    days = data["days"]
    previous = prior
    base = prior["close"] if prior else days[0]["open"]
    peak, drawdown = base, 0
    for d in days:
        if previous:
            d.update(_returns(previous, d, prices))
            d["previousClose"] = previous["close"]
            if previous["volume"]:
                d["volumeMultiple"] = round(d["volume"] / previous["volume"], 3)
        else:
            d.update(change=None, index=None, spread=None)
        peak = max(peak, d["close"])
        drawdown = min(drawdown, _change(peak, d["close"]))
        previous = d
    total = _returns(prior, days[-1], prices) if prior else dict(
        change=_change(base, days[-1]["close"]), index=None, spread=None)
    data["stats"] = dict(**total, startPrice=base, endPrice=days[-1]["close"],
                         base="previousClose" if prior else "firstOpen", tradingDays=len(days),
                         high=max(d["high"] for d in days), low=min(d["low"] for d in days),
                         maxCloseDrawdown=drawdown)
    return result.get("source", "") if prices else ""


def _intraday(data, now):
    """Optional recent 5m context. Never blend a different close or adjustment into a review."""
    if data["mode"] != "day":
        return []
    day = data["days"][0]
    if day["date"] < (now.date() - timedelta(days=10)).isoformat():
        return []
    cn = data["market"] == "CN"
    try:
        fetch = cn_quotes.fetch if cn else foreign_bars.fetch
        quote = fetch(data["symbol"], interval="minute", interval_value=5, session_count=5,
                      limit=240 if cn else 390, adjust=data["adjust"], **({"mode": "auto"} if cn else {}))
        if not quote or not quote.get("ok") or quote.get("adjust") != data["adjust"]:
            return []
        bars = []
        for row in quote["rows"]:
            stamp = datetime.fromtimestamp(row["time"], now.tzinfo)
            if stamp.date().isoformat() == day["date"] and stamp.strftime("%H:%M") != "09:30":
                bars.append([stamp.strftime("%H:%M"), row["close"]])
        sessions = {"CN": [(570, 690), (780, 900)], "HK": [(570, 720), (780, 960)], "US": [(570, 960)]}
        expected = [f"{m // 60:02}:{m % 60:02}" for start, end in sessions[data["market"]]
                    for m in range(start + 5, end + 1, 5)]
        if ([b[0] for b in bars] != expected
                or not math.isclose(bars[-1][1], day["close"], rel_tol=1e-6)
                or not all(day["low"] <= price <= day["high"] for _, price in bars)):
            return []
        return bars
    except market_indices._ERRORS:
        return []


def _evidence(data, chosen):
    evidence = []
    if not chosen:
        return evidence
    texts = news_review_evidence.read([item[1] for item in chosen])
    remaining = _MAX_TEXT
    for n, ((ref, article, date, published), (body, host)) in enumerate(zip(chosen, texts), 1):
        item = dict(n=n, ref=ref, date=date)
        evidence.append(item)
        if body is None or len(body.encode()) > remaining:
            item["error"] = host if body is None else "too_long"
            continue
        remaining -= len(body.encode())
        # Keep numbering stable even when an intervening article was unavailable.
        item.update(chars=len(body), host=host)
        title = re.sub(r"https?://\S+", "", article["title"], flags=re.I)
        data["articles"].append(dict(n=n, date=date, published=published, title=title, body=body))
    return evidence


def review(args):
    if not news_model.MODEL:
        return dict(ok=False, error="configuration")
    if not news_analysis._BUSY.acquire(blocking=False):
        return dict(ok=False, error="busy")
    try:
        try:
            data, prior, chosen, now = _prepare(args)
        except (KeyError, ValueError, TypeError, OSError, OverflowError):
            return dict(ok=False, error="review_input")
        except LookupError:
            return dict(ok=False, error="stale")
        evidence = _evidence(data, chosen)
        if chosen and not data["articles"]:
            return dict(ok=False, error="no_full_text", evidence=evidence)
        source = _statistics(data, prior, now)
        intraday = _intraday(data, now)
        if intraday:
            data["fiveMinuteCloses"] = intraday
        try:
            report = news_review_model.generate(data)
        except news_review_model.ReviewError as exc:
            return dict(ok=False, error=str(exc), evidence=evidence)
        except news_model.NewsModelError as exc:
            code = "review_format" if exc.code == "invalid" else exc.code
            return dict(ok=False, error=code, **({"evidence": evidence} if evidence else {}))
        return dict(ok=True, symbol=data["symbol"], mode=data["mode"], model=news_model.MODEL,
                    report=report, stats=data["stats"], benchmark=data["benchmark"], source=source,
                    days=data["days"], intraday=bool(intraday), evidence=evidence)
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, OSError, AttributeError):
        return dict(ok=False, error="unavailable")
    finally:
        news_analysis._BUSY.release()
