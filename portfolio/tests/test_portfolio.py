"""Synthetic records only. No broker files, matching keys or network access needed."""

import io
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from openpyxl import Workbook
except ModuleNotFoundError as exc:
    if exc.name != "openpyxl":
        raise
    raise unittest.SkipTest("Install portfolio/requirements.txt to run broker import tests") from exc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from holdings import annotations, connect, parse_statement, portfolio, save
from huatai import parse, symbol


def fixture(**changes):
    book = Workbook()
    tab = book.active
    tab.append(["普通账户电子对账单"])
    tab.append(["客户号：", "synthetic-account"])
    tab.append(["", "", "", "", "账单周期：", "2026年01月02日 - 2026年01月08日"])
    tab.append(["流水明细"])
    tab.append(
        "日期 币种 股东账号 证券代码 证券名称 摘要 成交数量 成交均价 佣金 印花税 其他费 发生金额 资金余额".split()
    )
    tab.append(["20260106", "人民币", "", None, None, "银行转存", 0, 0, 0, 0, 0, 800, 800])
    for cash in (599, 398):
        tab.append(
            [
                "20260108",
                "人民币",
                "never-save-id",
                "000001",
                "测试",
                "证券买入",
                "100.00",
                "2.000",
                1,
                0,
                0,
                -201,
                cash,
            ]
        )
    tab.append(["合计", "人民币", None, None, None, None, None, None, 2, 0, 0, 398])
    tab.append(["股票持仓"])
    tab.append(
        [
            "日期",
            "股东账号",
            None,
            "股票代码",
            "股票名称",
            None,
            "持仓数",
            "市值",
            None,
            "成本价",
            "现价",
            "持仓盈亏",
            "币种",
        ]
    )
    tab.append(
        [
            "20260108",
            "never-save-id",
            None,
            "000001",
            "测试",
            None,
            200,
            420,
            None,
            "2.01",
            "2.10",
            18,
            "人民币",
        ]
    )
    tab.append(["合计", "人民币", None, None, None, None, None, 420, None, None, None, 18])
    tab.append(["基金持仓"])
    tab.append(["基金代码", "基金名称"])
    tab.append(["配号信息"])
    for cell, value in changes.items():
        tab[cell] = value
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


class Checks(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = connect(Path(folder.name) / "unit.db")
        self.addCleanup(self.db.close)
        self.report = parse(fixture())

    def test_duplicate_and_identical_fills(self):
        self.assertEqual(save(self.db, self.report)["added"], 2)
        self.assertTrue(save(self.db, self.report)["duplicate"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM trades").fetchone(), (2,))
        dump = str(list(self.db.iterdump()))
        self.assertNotIn("never-save-id", dump)
        self.assertNotIn("synthetic-account", dump)
        self.assertNotIn("银行转存", dump)
        self.assertEqual(portfolio(self.db)["items"][0]["cost"], "2.01")

    def test_overlapping_and_out_of_order(self):
        t = ("2026-01-09", "000001.XSHE", "sell", 200, "2.2", "1", "0.2", "0", "438.8", "CNY")
        newer = replace(
            self.report, start="2026-01-07", end="2026-01-09", positions=[], trades=[*self.report.trades, t]
        )
        save(self.db, self.report)
        self.assertEqual(save(self.db, newer)["added"], 1)
        save(self.db, replace(self.report, start="2026-01-01"))
        self.assertEqual(portfolio(self.db), {"as_of": "2026-01-09", "items": []})
        self.assertEqual(self.db.execute("SELECT count(*) FROM trades").fetchone()[0], 3)

    def test_rollback(self):
        save(self.db, self.report)
        for changes in (
            dict(owner="another"),
            dict(positions=[]),
            dict(end="2026-01-09", trades=self.report.trades[:1]),
        ):
            with self.assertRaises(ValueError):
                save(self.db, replace(self.report, **changes))
        self.assertEqual(self.db.execute("SELECT count(*) FROM holdings").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM statements").fetchone()[0], 1)

    def test_reject_bad_workbook(self):
        for raw in [
            b"not XLSX",
            fixture(H13=100),
            fixture(I9=99),
            fixture(A7="20260101"),
            fixture(A12="20260107"),
            fixture(M12="港币"),
            fixture(J12="--"),
            fixture(D5="错位"),
        ]:
            with self.assertRaises(ValueError):
                parse(raw)

    def test_import_dispatch(self):
        self.assertEqual(parse_statement("huatai", fixture()), self.report)
        for broker in ("schwab", "invalid", None):
            with self.assertRaisesRegex(ValueError, "尚未支持"):
                parse_statement(broker, fixture())

    def test_same_symbol_two_brokers(self):
        # A synthetic second account exercises scoping, not Schwab file parsing.
        save(self.db, self.report)
        symbol, name, *_ = self.report.positions[0]
        second = replace(
            self.report,
            broker="schwab",
            owner="other",
            positions=[(symbol, name, "USD", 100, "3.01", "3.1", "310", "9")],
            trades=[("2026-01-08", symbol, "buy", 100, "3", "1", "0", "0", "-301", "USD")],
        )
        save(self.db, second)
        self.assertEqual(portfolio(self.db, "schwab")["items"][0]["currency"], "USD")
        self.assertEqual(portfolio(self.db, "huatai")["items"][0]["currency"], "CNY")
        # NY close falls on the following calendar day in Shanghai.
        t = int(datetime(2026, 1, 8, 16, tzinfo=ZoneInfo("America/New_York")).timestamp())
        chart = dict(
            symbol=symbol,
            interval="day",
            adjust="none",
            chartCommands=[dict(type="SET_CANDLES", rows=[{"time": t}])],
        )
        self.assertEqual([c["price"] for c in annotations(self.db, chart, "schwab")], [3.01, 3.0])
        self.assertEqual([c["price"] for c in annotations(self.db, chart, "huatai")], [2.01])

    def test_codes(self):
        self.assertEqual(symbol(1), "000001.XSHE")
        self.assertEqual(symbol("510300"), "510300.XSHG")
        self.assertEqual(symbol("159900"), "159900.XSHE")
        with self.assertRaises(ValueError):
            symbol("920123")

    def test_mark_only_actual_candle(self):
        save(self.db, self.report)
        close = int(datetime(2026, 1, 8, 15, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        chart = dict(
            symbol="000001.XSHE",
            interval="day",
            adjust="none",
            chartCommands=[dict(type="SET_CANDLES", rows=[{"time": close}])],
        )
        cost, buy = annotations(self.db, chart)
        self.assertEqual((cost["price"], buy["price"], buy["time"]), (2.01, 2.0, close))
        self.assertEqual(annotations(self.db, dict(chart, symbol="000001.XSHG")), [])
        self.assertEqual(annotations(self.db, dict(chart, adjust="pre")), [])
        chart["chartCommands"][0]["rows"][0]["time"] -= 86400
        self.assertEqual(annotations(self.db, chart), [cost])


if __name__ == "__main__":
    unittest.main()
