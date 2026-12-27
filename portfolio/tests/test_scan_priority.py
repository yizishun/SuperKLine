"""Synthetic statements and chart instances. No broker or browser required."""

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import scan_priority as priority
from codex_runtime.state import CodexChartStore


class Store(priority.WatchlistMixin, CodexChartStore):
    def open(self, broker, *symbols):
        state = self.create({})
        state.portfolio_broker = broker
        state.watchlist.update(revision=1, groups=[dict(id=broker, name="测试")],
                               items=[dict(symbol=s, name="测试", groupId=broker) for s in symbols])
        priority.restore(state.watchlist, broker)
        return state

    def save(self, state, *symbols, revision=None):
        broker = state.portfolio_broker
        payload = dict(state.watchlist, items=[dict(symbol=s, name="测试", groupId=broker) for s in symbols])
        if revision is not None:
            payload["revision"] = revision
        return self.save_watchlist(state.context_ref, payload, app_instance=state.context_ref)


class PriorityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        paths = patch.multiple(holdings, HOME=home, DATABASE=home / "test.sqlite3")
        paths.start()
        self.addCleanup(paths.stop)
        self.store = Store()

    def test_latest_snapshot_per_broker_without_account_fields(self):
        self.assertEqual(priority.load_priority(), [])
        self.assertFalse(holdings.DATABASE.exists())
        with closing(sqlite3.connect(holdings.DATABASE)) as db:
            db.executescript("""
                CREATE TABLE statements (broker TEXT, end TEXT);
                CREATE TABLE holdings (broker TEXT, as_of TEXT, symbol TEXT, name TEXT);
                INSERT INTO statements VALUES ('one','01'),('one','02'),('two','01'),('gone','01'),('gone','03');
                INSERT INTO holdings VALUES
                    ('one','01','000002.XSHE','旧'),('one','02','600000.SH','持有'),
                    ('two','01','600000.XSHG','重复'),('two','01','700.HK','港股'),
                    ('gone','01','GONE.US','清仓');
            """)
        before = holdings.DATABASE.read_bytes()
        self.store.save(self.store.open("one"), "600000.XSHG", "DEMO.US", "600000", "00700.HK", "BAD?/X.US")
        self.assertEqual(priority.load_priority(), [
            dict(symbol="600000.XSHG", name="持有", kind="holding"),
            dict(symbol="00700.HK", name="港股", kind="holding"),
            dict(symbol="DEMO.US", name="测试", kind="watchlist"),
        ])
        self.assertEqual(holdings.DATABASE.read_bytes(), before)
        self.assertEqual(priority._path().stat().st_mode & 0o777, 0o600)

    def test_holdings_not_pinned_and_conflict_not_persisted(self):
        first = self.store.open("one", "600000.XSHG")
        self.store.save(first, "600000.XSHG")
        self.assertFalse(priority._path().exists())
        self.assertFalse(self.store.save(first, "IGNORED.US", revision=1)["ok"])
        self.store.save(first, "DEMO.US", "600000.XSHG")
        self.store.close(first.context_ref)
        self.assertEqual(priority.load_priority(), [dict(symbol="DEMO.US", name="测试", kind="watchlist")])
        restored = Store().open("one", "000001.XSHE")
        self.assertEqual([row["symbol"] for row in restored.watchlist["items"]], ["DEMO.US", "000001.XSHE"])
        self.assertEqual(Store().open("two").watchlist["items"], [])
        self.assertFalse(holdings.DATABASE.exists())

    def test_interleaved_windows_and_broker_scopes(self):
        first, second = self.store.open("one"), self.store.open("one")
        self.store.save(first, "DEMO.US")
        self.store.save(second, "700.HK")
        self.assertEqual({row["symbol"] for row in priority.load_priority()}, {"DEMO.US", "00700.HK"})
        third = self.store.open("two")
        self.store.save(third, "DEMO.US")
        self.store.save(first)
        self.assertEqual({row["symbol"] for row in priority.load_priority()}, {"DEMO.US", "00700.HK"})
        self.store.save(third)
        self.assertEqual([row["symbol"] for row in priority.load_priority()], ["00700.HK"])
        self.store.save(second)
        self.assertEqual(priority.load_priority(), [])

    def test_storage_error_does_not_advance_the_saved_revision(self):
        state = self.store.open("one")
        with patch.object(priority, "_update", side_effect=sqlite3.OperationalError):
            self.assertFalse(self.store.save(state, "DEMO.US")["ok"])
        self.assertEqual(state.watchlist["revision"], 1)
        self.assertFalse(state.watchlist["items"])
        self.assertTrue(self.store.save(state, "DEMO.US", revision=1)["ok"])
