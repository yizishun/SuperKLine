"""Local, single-owner portfolio. Brokers provide immutable dated snapshots."""

import argparse
import hashlib
from importlib import import_module
import json
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

HOME = Path.home() / "Library" / "Application Support" / "StocksPortfolio"
DATABASE = HOME / "portfolio.sqlite3"
DEFAULT_BROKER = "huatai"


@dataclass(frozen=True)
class Broker:
    name: str
    timezone: str
    parser: str | None = None
    description: str = "暂未支持导入"
    accept: str = ""


# The panel, CLI and importer share this allowlist. The panel runs in the plugin
# environment, so load the actual Excel reader only in the import process.
BROKERS = {
    "huatai": Broker("华泰证券", "Asia/Shanghai", "huatai", "普通账户电子对账单 · Excel (.xlsx)", ".xlsx"),
    "schwab": Broker("嘉信理财", "America/New_York"),
}


def parse_statement(broker, raw):
    spec = BROKERS.get(broker)
    if not spec or not spec.parser:
        raise ValueError("该券商尚未支持导入，请选择已支持的对账单格式。")
    report = import_module(spec.parser).parse(raw)
    if report.broker != broker:
        raise ValueError("账单与所选券商不匹配。")
    return report


@dataclass(frozen=True)
class Statement:
    broker: str
    start: str
    end: str
    positions: list
    trades: list
    # Transient only. Never log or store the original account number.
    owner: str = field(repr=False)


SCHEMA = """
CREATE TABLE IF NOT EXISTS brokers(
 broker TEXT PRIMARY KEY, salt BLOB NOT NULL, owner_check BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS statements(
 broker TEXT REFERENCES brokers, start TEXT NOT NULL, end TEXT NOT NULL,
 PRIMARY KEY(broker,start,end), CHECK(start<=end));
CREATE TABLE IF NOT EXISTS holdings(
 broker TEXT REFERENCES brokers, as_of TEXT, symbol TEXT, name TEXT NOT NULL,
 currency TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty>0), cost TEXT NOT NULL,
 price TEXT NOT NULL, market_value TEXT NOT NULL, pnl TEXT NOT NULL,
 PRIMARY KEY(broker,as_of,symbol));
CREATE TABLE IF NOT EXISTS trades(
 broker TEXT REFERENCES brokers, day TEXT, symbol TEXT, side TEXT, qty INTEGER,
 price TEXT, commission TEXT, stamp TEXT, other TEXT, net TEXT, currency TEXT,
 occurrence INTEGER,
 PRIMARY KEY(broker,day,symbol,side,qty,price,commission,stamp,other,net,currency,occurrence));
CREATE VIEW IF NOT EXISTS latest AS SELECT * FROM holdings h
 WHERE h.as_of=(SELECT MAX(end) FROM statements s WHERE s.broker=h.broker);
"""


def connect(path=DATABASE):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    return db


def save(db, report):
    """Compare complete overlapping days as multisets, including identical fills."""
    b, start, end = report.broker, report.start, report.end
    with db:
        db.execute("BEGIN IMMEDIATE")
        owner = db.execute("SELECT salt,owner_check FROM brokers WHERE broker=?", (b,)).fetchone()
        salt = owner[0] if owner else os.urandom(16)
        check = hashlib.pbkdf2_hmac("sha256", report.owner.encode(), salt, 400000)
        if owner and owner[1] != check:
            raise ValueError("该券商的客户号与已导入账户不同，未合并。")
        if not owner:
            db.execute("INSERT INTO brokers VALUES(?,?,?)", (b, salt, check))
        coverage = db.execute("SELECT start,end FROM statements WHERE broker=?", (b,)).fetchall()
        if any(last == end for _, last in coverage):
            old = db.execute(
                """SELECT symbol,name,currency,qty,cost,price,market_value,pnl
                              FROM holdings WHERE broker=? AND as_of=?""",
                (b, end),
            )
            if sorted(old) != sorted(report.positions):
                raise ValueError("同一日期的持仓与原记录不一致，请核实账单。")
        else:
            db.executemany(
                "INSERT INTO holdings VALUES(?,?,?,?,?,?,?,?,?,?)", [(b, end, *p) for p in report.positions]
            )
        existing = Counter(
            db.execute(
                """SELECT day,symbol,side,qty,price,commission,stamp,other,net,currency
                                      FROM trades WHERE broker=? AND day BETWEEN ? AND ?""",
                (b, start, end),
            )
        )
        trades = Counter(report.trades)
        overlap = {t: count for t, count in trades.items() if any(a <= t[0] <= z for a, z in coverage)}
        if existing != overlap:
            raise ValueError("重叠日期的成交明细不一致，已回滚，请核实两份账单。")
        new = trades - existing
        db.executemany(
            "INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [(b, *t, i) for t, count in new.items() for i in range(count)],
        )
        db.execute("INSERT OR IGNORE INTO statements VALUES(?,?,?)", (b, start, end))
    return {
        "as_of": end,
        "holdings": len(report.positions),
        "trades": len(report.trades),
        "added": sum(new.values()),
        "duplicate": (start, end) in coverage,
    }


def portfolio(db, broker=DEFAULT_BROKER):
    end = db.execute("SELECT MAX(end) FROM statements WHERE broker=?", (broker,)).fetchone()[0]
    items = []
    for symbol, name, qty, cost, currency in db.execute(
        "SELECT symbol,name,qty,cost,currency FROM holdings WHERE broker=? AND as_of=? ORDER BY symbol",
        (broker, end),
    ):
        items.append(dict(symbol=symbol, name=name, qty=qty, cost=cost, currency=currency))
    return {"as_of": end, "items": items}


def annotations(db, payload, broker=DEFAULT_BROKER):
    """Use the exact exchange date, unadjusted trading prices and actual fill averages."""
    if payload.get("adjust") != "none":
        return []
    symbol = payload["symbol"]
    data = portfolio(db, broker)
    item = next((p for p in data["items"] if p["symbol"] == symbol), None)
    if not item:
        return []
    marks = []
    cost = float(item["cost"])
    if cost > 0:
        marks.append(
            dict(
                type="DRAW_HORIZONTAL_LINE",
                id="portfolio-cost",
                price=cost,
                label="持仓成本",
                color="info",
                interval=payload["interval"],
            )
        )
    if payload["interval"] != "day":
        return marks
    candles = next(c["rows"] for c in payload["chartCommands"] if c["type"] == "SET_CANDLES")
    zone = ZoneInfo(BROKERS[broker].timezone)
    times = {datetime.fromtimestamp(row["time"], zone).date().isoformat(): row["time"] for row in candles}
    if not times:
        return marks
    fills = db.execute(
        """SELECT day,qty,price FROM trades WHERE broker=? AND symbol=? AND currency=?
                       AND side='buy' AND day BETWEEN ? AND ? ORDER BY day""",
        (broker, symbol, item["currency"], min(times), max(times)),
    )
    by_day = {}
    for day, qty, price in fills:
        total, shares = by_day.get(day, (Decimal(0), 0))
        by_day[day] = total + Decimal(price) * qty, shares + qty
    for day, (total, shares) in by_day.items():
        if day in times:
            marks.append(
                dict(
                    type="DRAW_AGENT_ANNOTATION",
                    id="buy-" + day,
                    interval="day",
                    time=times[day],
                    price=float(total / shares),
                    kind="icon_annotation",
                    icon="arrow_up",
                    label="买入 " + day[5:],
                    color="danger",
                )
            )
    return marks


def main():
    parser = argparse.ArgumentParser(description="本地持仓与 Super K-Line")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show").add_argument("--broker", choices=BROKERS, default=DEFAULT_BROKER)
    sub.add_parser("serve")
    importer = sub.add_parser("import")
    importer.add_argument("file", help="券商对账单，- 表示标准输入")
    importer.add_argument("--broker", choices=BROKERS, default=DEFAULT_BROKER)
    args = parser.parse_args()
    if args.cmd == "serve":
        runtime = Path.home() / ".cache/ft-kline/venv/bin/python"
        if not runtime.is_file():
            raise SystemExit("请先在 Codex 启动 Super K-Line 以安装运行环境。")
        os.execv(runtime, [str(runtime), str(Path(__file__).with_name("panel.py")), sys.executable])
    try:
        if args.cmd == "import":
            if args.file == "-":
                raw = sys.stdin.buffer.read(16_777_217)
            else:
                with Path(args.file).open("rb") as f:
                    raw = f.read(16_777_217)
            report = parse_statement(args.broker, raw)
            with closing(connect()) as db:
                result = save(db, report)
        else:
            with closing(connect()) as db:
                result = portfolio(db, args.broker)
        print(json.dumps(result, ensure_ascii=False))
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(str(exc) if isinstance(exc, ValueError) else "无法读取文件或数据库。", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
