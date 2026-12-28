"""Forward-only validation of simulated decisions. Outputs are diagnostics, never order inputs."""

from collections import Counter, defaultdict
from statistics import median
import json
import math

import paper_records
import paper_store as store
from paper_outcomes import DELAYS, HORIZONS, pct, read
from paper_evidence import INDEXES

SCHEMA = """
CREATE TABLE IF NOT EXISTS study_baselines (
 account TEXT,version INTEGER,horizon INTEGER,stamp INTEGER,data TEXT NOT NULL,
 PRIMARY KEY(account,version,horizon));
CREATE TABLE IF NOT EXISTS study_forecasts (
 decision INTEGER REFERENCES decisions, horizon INTEGER, stamp INTEGER, data TEXT NOT NULL,
 PRIMARY KEY(decision,horizon));
PRAGMA user_version=7;
"""
BASE = "sh000300"
MIN_TRAIN = 30
MIN_CHECK = 30
MIN_DAYS = 10
GAP = 10


def _avg(values):
    use = [v for v in values if v is not None]
    return round(sum(use) / len(use), 5) if use else None


def _rate(values):
    return _avg([100 if x > 0 else 0 for x in values if x is not None])


def _interval(wins, n):
    # Wilson score interval under the independent Bernoulli approximation.
    if n == 0:
        return None
    p = wins / n
    z = 1.96
    a = p + z * z / (2 * n)
    b = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return [round(100 * max(0, min(1, (a + sign * b) / (1 + z * z / n))), 1) for sign in (-1, 1)]


def _checks(samples):
    rows = [r for r in samples if r["forecast"] and r["forecast"].get("estimate") is not None]
    predicted = [r["forecast"]["estimate"] for r in rows]
    actual = [r["net"] for r in rows]
    return dict(
        n=len(rows),
        days=len({r["start"] for r in rows}),
        expected=_avg(predicted),
        observed=_rate(actual),
        gap=round(abs(_avg(predicted) - _rate(actual)), 3) if rows else None,
        brier=_avg([(p / 100 - int(result > 0)) ** 2 for p, result in zip(predicted, actual)]),
    )


def calibration(rows):
    # Keep the first executed decision per security and day within one strategy version.
    unique = {}
    for r in sorted(rows, key=lambda x: (x["stamp"], x["id"])):
        if r["kind"] == "buy":
            unique.setdefault((r["start"], r["symbol"]), r)
    samples = [r for r in unique.values() if r["net"] is not None]
    n = len(samples)
    days = len({r["start"] for r in samples})
    wins = sum(r["net"] > 0 for r in samples)
    test = [r for r in samples if r["forecast"] and r["forecast"].get("estimate") is not None]
    check = _checks(test)
    recent = _checks(test[-MIN_CHECK:])
    estimate = None
    if n < MIN_TRAIN or days < MIN_DAYS:
        reason = "历史样本不足"
    else:
        estimate = round(100 * (wins + 1) / (n + 2), 2)
        if check["n"] < MIN_CHECK or check["days"] < MIN_DAYS:
            reason = "样本外验证中"
        elif max(check["gap"], recent["gap"]) > GAP:
            reason = "近期或累计校准偏差过大"
        else:
            reason = ""
    return dict(
        n=n,
        wins=wins,
        days=days,
        estimate=estimate,
        reason=reason,
        check=check,
        recent=recent,
        interval=_interval(wins, n),
        since=min((r["start"] for r in samples), default=None),
        through=max((r["end"] for r in samples), default=None),
    )


def _summary(rows):
    buys = [r for r in rows if r["action"] == "buy" and r["kind"] != "blocked"]
    trades = [r for r in buys if r["kind"] == "buy"]
    profits = [r["net"] for r in trades if r["net"] is not None]
    draw = [r["draw"] for r in trades if r["draw"] is not None]
    relative = [r["relative"] for r in trades if r["relative"] is not None and r["net"] is not None]
    return dict(
        orders=len(buys),
        filled=len(trades),
        unfilled=len(buys) - len(trades),
        pending=sum(r["status"] == "pending" for r in trades),
        missing=sum(r["status"] in ("missing", "calendar") for r in trades),
        manual=sum(r["status"] == "manual" for r in trades),
        done=len(profits),
        win=_rate(profits),
        wins=sum(p > 0 for p in profits),
        avg=_avg(profits),
        profit=_avg([p for p in profits if p > 0]),
        loss=_avg([p for p in profits if p < 0]),
        worst=min(draw, default=None),
        relative=_avg(relative),
        beat=_rate(relative),
        paired=len(relative),
    )


def refresh(ts):
    """Freeze only information already recorded before a future decision. No back-fitting."""
    ledger = read(ts)
    if not ledger or not ledger.orders:
        return
    version = paper_records.STRATEGY_VERSION
    values = []
    for h in HORIZONS:
        groups = defaultdict(list)
        for r in ledger.orders:
            if r["version"] == version and r["action"] == "buy" and r["order_id"]:
                groups[r["account"]].append(ledger.result(r, h, BASE))
        for key in paper_records.ACCOUNTS:
            rows = groups[key]
            data = calibration(rows)
            data["performance"] = _summary(rows)
            values.append((key, version, h, ts, json.dumps(data, ensure_ascii=False)))
    with store.transaction(ts) as db:
        db.executemany(
            """INSERT INTO study_baselines VALUES(?,?,?,?,?)
          ON CONFLICT(account,version,horizon) DO UPDATE SET stamp=excluded.stamp,data=excluded.data
          WHERE excluded.stamp>study_baselines.stamp""",
            values,
        )


def freeze(db, job):
    # A sample first observed after the job started can never enter its prediction.
    db.execute(
        """INSERT OR IGNORE INTO study_forecasts(decision,horizon,stamp,data)
         SELECT d.id,b.horizon,b.stamp,b.data FROM decisions d JOIN study_baselines b
         ON d.account=b.account AND d.version=b.version
         WHERE d.job=? AND d.action='buy' AND d.order_id IS NOT NULL AND b.stamp<? AND b.stamp>=?""",
        (job["id"], job["started"], job["started"] - 86400),
    )


def feedback(db, ts):
    return {
        r["account"]: json.loads(r["data"])["performance"]
        for r in db.execute(
            """SELECT * FROM study_baselines WHERE version=? AND horizon=5 AND stamp BETWEEN ? AND ?""",
            (paper_records.STRATEGY_VERSION, ts - 86400, ts),
        )
    }


def associate(links, items, ts):
    """A read is an exposure, not proof of adoption or an independent return."""
    if not links:
        return
    samples = defaultdict(list)
    ledger = read(ts)
    if not ledger:
        return
    included = {(account, job) for _, account, job in links}
    for r in ledger.orders:
        key = r["account"], r["job"]
        if (
            r["version"] == paper_records.STRATEGY_VERSION
            and key in included
            and r["action"] == "buy"
            and r["order_id"]
        ):
            samples[key].append(ledger.result(r, 5, BASE))
    related = defaultdict(list)
    for identity, account, job in links:
        related[identity].extend(samples[account, job])
    for item in items:
        rows = related[item["id"]]
        if rows:
            summary = _summary(rows)
            item["outcomes"] = {k: summary[k] for k in ("filled", "pending", "done", "win", "avg")}


def message_estimates(db, job, symbol):
    rows = []
    for r in db.execute(
        """SELECT d.account,f.data FROM decisions d LEFT JOIN study_forecasts f
                  ON f.decision=d.id AND f.horizon=5 WHERE d.job=? AND d.symbol=?
                  AND d.action='buy' AND d.order_id IS NOT NULL""",
        (job, symbol),
    ):
        b = json.loads(r["data"] or "{}")
        reason = b.get("reason", "决策前没有可用验证记录")
        rows.append(
            dict(
                name=paper_records.ACCOUNTS[r["account"]],
                estimate=None if reason else b["estimate"],
                n=b.get("n", 0),
                reason=reason,
                checked=b.get("check", {}).get("n", 0),
                interval=b.get("interval"),
            )
        )
    return rows


def _alternative(rows):
    result = []
    for key in ("buy", "hold", "blocked", "unfilled", "sell"):
        group = [r for r in rows if r["kind"] == key]
        values = [r["move"] for r in group if r["move"] is not None]
        result.append(
            dict(
                kind=key,
                n=len(group),
                mature=len(values),
                up=_rate(values),
                move=_avg(values),
                relative=_avg([r["relative"] for r in group]),
                edge=_avg([r["edge"] for r in group]),
            )
        )
    return result


def _lags(ledger, accepted, h):
    counts = {delay: Counter() for delay in DELAYS}
    returns = defaultdict(list)
    slippage = defaultdict(list)
    paired = defaultdict(list)
    for r in accepted:
        path = ledger.path(r["symbol"], r["day"], h, BASE)
        end = path["end"] if path["status"] != "pending" else ""
        original = instant = None
        for delay in DELAYS:
            state, value, price = ledger.delayed(r, delay, end)
            counts[delay][state] += 1
            if delay == 0:
                original, instant = price, value
            if price and original:
                slippage[delay].append(pct(price, original))
            if value is not None:
                returns[delay].append(value)
                if instant is not None:
                    paired[delay].append(value - instant)
    return [
        dict(
            delay=d,
            counts=dict(counts[d]),
            n=len(accepted),
            pairs=len(slippage[d]),
            slip=_avg(slippage[d]),
            mature=len(returns[d]),
            avg=_avg(returns[d]),
            matched=len(paired[d]),
            delta=_avg(paired[d]),
        )
        for d in DELAYS
    ]


def _intentions(ledger, accepted, h, benchmark):
    unique = {r["message"]: r for r in accepted if r["message"]}
    items = []
    for mid, r in unique.items():
        replies = ledger.replies[mid]
        state = ledger.messages[mid]
        choice = state["choice"]
        group = choice if choice in ("yes", "no") else state["status"]
        if group == "snoozed":
            group = "later"
        path = ledger.path(r["symbol"], r["day"], h, benchmark)
        end = ledger.prices.get((r["symbol"], path["end"])) if path["status"] != "pending" else None
        items.append(
            dict(
                job=r["job"],
                symbol=r["symbol"],
                stamp=r["stamp"],
                group=group,
                first=replies[0]["choice"] if replies else "",
                changes=max(0, len(replies) - 1),
                seconds=replies[0]["stamp"] - r["stamp"] if replies else None,
                last=replies[-1]["stamp"] - r["stamp"] if replies else None,
                gain=pct(end, r["reference"]),
                reference=r["reference"] / 1000,
                end=path["end"],
            )
        )
    summary = []
    for key in ("yes", "no", "later", "pending", "expired", "cancelled"):
        group = [i for i in items if i["group"] == key]
        outcomes = [i["gain"] for i in group if i["gain"] is not None]
        seconds = [i["seconds"] for i in group if i["seconds"] is not None]
        summary.append(
            dict(
                choice=key,
                n=len(group),
                mature=len(outcomes),
                avg=_avg(outcomes),
                up=_rate(outcomes),
                changed=sum(i["changes"] > 0 for i in group),
                seconds=median(seconds) if seconds else None,
            )
        )
    return dict(n=len(items), rows=summary, items=items[:100])


def snapshot(ts, account="", horizon="5", benchmark=BASE, version=""):
    version = version or str(paper_records.STRATEGY_VERSION)
    if (
        account
        and account not in paper_records.ACCOUNTS
        or horizon not in {str(h) for h in HORIZONS}
        or benchmark not in dict(INDEXES)
        or not version.isascii()
        or not version.isdecimal()
        or len(version) > 5
    ):
        raise ValueError("请选择受支持的策略、期限、版本和指数。")
    h = int(horizon)
    ledger = read(ts, full=True)
    records = ledger.orders if ledger else []
    versions = sorted({paper_records.STRATEGY_VERSION} | {r["version"] for r in records}, reverse=True)
    if int(version) not in versions:
        raise ValueError("没有该策略版本。")
    choices = {account: paper_records.ACCOUNTS[account]} if account else paper_records.ACCOUNTS
    selected = [r for r in records if r["account"] in choices and r["version"] == int(version)]
    accepted = [r for r in selected if r["action"] == "buy" and r["order_id"]]
    rows = [ledger.result(r, h, benchmark) for r in selected]
    strategies = []
    for key, name in choices.items():
        group = [r for r in rows if r["account"] == key]
        strategies.append(dict(id=key, name=name, check=calibration(group), **_summary(group)))
    details = []
    by_kind = Counter()
    for r in rows:
        if by_kind[r["kind"]] < 100:
            details.append({k: v for k, v in r.items() if k != "forecast"})
            by_kind[r["kind"]] += 1
    return dict(
        now=ts,
        accounts=paper_records.ACCOUNTS,
        versions=versions,
        indices=dict(INDEXES),
        version=int(version),
        account=account,
        horizon=h,
        benchmark=benchmark,
        strategies=strategies,
        totals=_summary(rows),
        opportunities=len({(r["job"], r["symbol"]) for r in selected}),
        n=len(rows),
        since=rows[-1]["stamp"] if rows else 0,
        details=details,
        alternatives=_alternative(rows),
        delays=_lags(ledger, accepted, h),
        intentions=_intentions(ledger, accepted, h, benchmark),
        thresholds=dict(train=MIN_TRAIN, test=MIN_CHECK, days=MIN_DAYS, gap=GAP),
    )
