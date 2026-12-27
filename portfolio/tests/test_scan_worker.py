"""Local and deterministic. No broker, network, private browser or running panel."""
import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import scan_store as store
import scan_worker as worker

CODE = "600000.XSHG"


def ts(clock="10:00", date="2026-06-01", market="CN"):
    return int(datetime.fromisoformat(date + "T" + clock).replace(tzinfo=store.ZONES[market]).timestamp())


def quote(now, price=106, symbol=CODE):
    return dict(symbol=symbol, name="测试证券", price=price, previous=100, stamp=now, source="样例")


class Scanner(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(holdings, "HOME", self.home))
        self.enterContext(patch.object(holdings, "DATABASE", self.home / "synthetic.sqlite3"))
        self.stop = threading.Event()
        self.now = ts()
        self.enterContext(patch.object(worker, "_now", lambda: self.now))
        self.priority = self.enterContext(patch.object(worker.scan_priority, "load_priority", return_value=[]))
        self.quotes = self.enterContext(patch.object(worker.scan_feeds, "quotes", return_value={}))
        self.directory = self.enterContext(patch.object(worker.scan_feeds, "directory", return_value={
            "items": {CODE: "测试"}, "source": "公开", "note": "测试目录"}))

    def enable(self, revision=0, **overrides):
        settings = dict(store.DEFAULTS, enabled=True)
        settings.update(overrides)
        store.update(dict(op="settings", settings=settings, revision=revision), self.now)

    def sample(self, price, offset=0, **overrides):
        self.now += offset
        q = dict(quote(self.now, price), **overrides)
        with store.transaction(True) as db:
            return store.observe(db, "CN", [CODE], {CODE: q}, {CODE}, store.DEFAULTS, self.now)

    def tick(self, offset=0, market="CN"):
        self.now += offset
        worker._run(market, self.stop)
        return next(row for row in worker.snapshot()["markets"] if row["market"] == market)

    def test_default_off_closed_market_and_read_only_query_do_no_io(self):
        self.assertEqual(self.tick()["status"], "已关闭")
        self.assertFalse(worker.snapshot(readonly=True)["enabled"])
        self.assertFalse(list(self.home.iterdir()))
        self.enable()
        self.now = ts("11:30")
        self.assertFalse(self.tick()["open"])
        self.assertEqual(self.tick()["next"], ts("13:00"))
        self.assertTrue(self.tick(market="HK")["open"])
        self.directory.assert_called_once_with("HK")
        self.quotes.assert_not_called()

    def test_market_boundaries_dst_and_weekend(self):
        for market, local, expected in (("CN","09:29",False), ("CN","09:30",True),
                                        ("CN","15:00",False), ("HK","12:00",False),
                                        ("HK","13:00",True), ("US","16:00",False)):
            self.assertEqual(bool(store.window(market, ts(local, market=market))[0]), expected)
        for date, china_time in (("2026-01-12","22:30"), ("2026-06-01","21:30")):
            start, end = store.window("US", ts(china_time, date))
            self.assertEqual(start, ts("09:30", date, "US"))
            self.assertEqual(end, ts("16:00", date, "US"))
        self.assertEqual(store.window("US", ts("13:00","2026-03-07","US")), (0, ts("09:30","2026-03-09","US")))

    def test_switches_control_both_directory_and_focus_without_losing_stars(self):
        self.enable(markets=dict(CN=True, HK=False, US=False))
        self.priority.return_value = [
            dict(symbol="00700.HK", name="样例一", kind="holding"),
            dict(symbol="ABC.US", name="样例二", kind="watchlist"),
        ]
        for market in ("HK", "US"):
            self.now = ts(market=market)
            p = self.tick(market=market)
            self.assertTrue(p["open"])
            self.assertEqual((p["enabled"],p["status"],p["next"]), (False,"已关闭",0))
        self.assertFalse(worker.snapshot()["priority"])
        self.directory.assert_not_called()
        self.quotes.assert_not_called()
        self.tick(market="US")
        self.enable(1,markets=dict(CN=True, HK=False, US=True))
        self.tick(market="US")
        self.quotes.assert_called_once_with("US",["ABC.US"])
        self.assertEqual(store.market_scope(),{"CN":0,"US":self.now})
        self.assertEqual(worker.snapshot()["priority"][0]["symbol"],"ABC.US")
        self.assertEqual([row["enabled"] for row in worker.snapshot(readonly=True)["markets"]],
                         [True,False,True])

    def test_switches_are_strict_and_legacy_saves_preserve_market_selection(self):
        legacy = dict(enabled=True,rise=6,fall=4,move=1,cooldown=12)
        with store.transaction(True) as db:
            db.execute("UPDATE config SET settings=?", (json.dumps(legacy),))
        self.assertEqual(worker.snapshot()["settings"]["markets"],dict(CN=True,HK=True,US=True))
        for wrong in (None, [], {"HK":True}, dict(CN=True,HK=1,US=True), dict(CN=True,HK=True,US=False,JP=True)):
            with self.assertRaises(ValueError):
                self.enable(markets=wrong)
        self.enable(markets=dict.fromkeys(store.ZONES,False))
        store.update(dict(op="settings",settings=legacy,revision=1),self.now)
        self.assertEqual(store.market_scope(),{})
        self.assertFalse(self.tick()["enabled"])
        self.directory.assert_not_called()

    def test_pausing_market_in_flight_discards_quote_and_keeps_previous_records(self):
        self.enable()
        self.sample(106)
        self.tick()
        def pause(market, batch):
            self.enable(1,markets=dict(CN=False,HK=True,US=True))
            return {CODE:quote(self.now,90)}
        self.quotes.side_effect = pause
        self.assertEqual(self.tick(5)["checked"],0)
        self.assertEqual(worker.snapshot()["totalCount"],1)
        self.assertEqual(store.market_scope(),{"HK":0,"US":0})

    def test_settings_strict_and_concurrent_edits(self):
        for invalid in ({"enabled":1}, {"move":0}, {"rise":2.25}, {"fall":float("nan")},
                        {"cooldown":1.5}, {"unknown":True}):
            with self.assertRaises(ValueError):
                self.enable(**invalid)
        self.enable()
        with self.assertRaises(store.Conflict):
            self.enable(rise=20)
        self.assertEqual(worker.snapshot()["revision"], 1)
        self.assertEqual((self.home / "market-monitor.sqlite3").stat().st_mode & 0o077, 0)

    def test_first_focus_before_directory_public_batch_and_cursor(self):
        self.enable()
        self.priority.return_value = [dict(symbol=CODE, name="样例", kind="watchlist")]
        self.quotes.return_value = {CODE: quote(self.now)}
        self.assertEqual(self.tick()["priorityValid"], 1)
        self.directory.assert_not_called()
        self.directory.return_value["items"] = {"60%04d.XSHG"%i: "样例" for i in range(83)}
        self.assertEqual(self.tick(1)["total"], 83)
        self.assertEqual(self.tick(1)["checked"], 80)
        self.assertEqual(len(self.quotes.call_args.args[1]), 80)
        p = self.tick(4)
        self.assertEqual((p["checked"],p["valid"],p["failed"],p["stale"]), (83,1,82,0))
        self.assertEqual(len(self.quotes.call_args.args[1]), 3)
        self.assertEqual(self.tick(24)["round"], 1)
        self.assertEqual(self.quotes.call_args.args[1], [CODE])
        self.assertEqual(self.tick(6)["round"], 2)
        self.assertEqual(worker.snapshot()["totalCount"], 1)

    def test_unavailable_feed_retries_same_batch_then_advances_and_recovers(self):
        self.enable()
        self.tick()
        self.quotes.side_effect = OSError("private test data")
        self.assertEqual(self.tick(1)["checked"], 0)
        self.assertEqual(self.tick(15)["checked"], 0)
        self.assertEqual(self.tick(30)["failed"], 1)
        self.assertNotIn("private test data", json.dumps(worker.snapshot()))
        self.quotes.side_effect = None
        self.quotes.return_value = {CODE: quote(self.now + 30)}
        self.assertEqual(self.tick(30)["valid"], 1)
        self.assertEqual(worker.snapshot()["activeCount"], 1)

    def test_directory_failure_does_not_stop_priority(self):
        self.enable()
        self.directory.side_effect = OSError()
        self.priority.return_value = [dict(symbol=CODE, name="样例", kind="holding")]
        self.tick()
        self.assertIn("不可用", self.tick(1)["status"])
        self.quotes.return_value = {CODE: quote(self.now + 30)}
        self.assertEqual(self.tick(30)["priorityValid"], 1)
        self.assertEqual(self.directory.call_count, 1)

    def test_disable_in_flight_discards_response(self):
        self.enable()
        self.tick()
        def disable(market, batch):
            self.enable(1, enabled=False)
            return {CODE:quote(self.now)}
        self.quotes.side_effect = disable
        self.assertEqual(self.tick(1)["checked"], 0)
        self.assertEqual(worker.snapshot()["signals"], [])

    def test_stale_future_missing_and_out_of_order_do_not_change_baseline(self):
        for delay in (181, 86400, -1):
            self.assertEqual(self.sample(108, stamp=self.now-delay)["stale"], 1)
        self.assertEqual(self.sample(0)["failed"], 1)
        self.sample(100)
        self.assertEqual(self.sample(108, stamp=self.now-1)["stale"], 1)
        self.sample(108)
        self.assertEqual(worker.snapshot()["totalCount"], 0)
        self.sample(105, 10)
        self.assertEqual(worker.snapshot()["activeCount"], 1)
        self.assertTrue(store.valid_time("US", ts("10:00",market="US"), ts("10:20",market="US")))
        self.assertFalse(store.valid_time("HK", ts("10:00"), ts("10:21")))

    def test_persistent_expiry_on_source_time_and_no_sleep_replay(self):
        self.sample(106, stamp=self.now-120)
        row = worker.snapshot()["signals"][0]
        self.assertEqual(row["expires"], self.now-120+store.TTL)
        self.assertTrue(store.has_candidate(str(row["id"]), CODE))
        self.assertFalse(store.has_candidate(str(row["id"]), "600001.XSHG"))
        self.sample(106, store.TTL-120)
        self.assertEqual((worker.snapshot()["activeCount"],worker.snapshot()["totalCount"]), (0,1))
        self.sample(100, 30)
        self.sample(107, 1900)
        self.assertEqual(worker.snapshot()["totalCount"], 1)
        self.now += 8*86400
        worker._maintenance()
        self.assertFalse(store.has_candidate(str(row["id"]), CODE))

    def test_crossings_cooldown_lunch_and_new_day(self):
        self.sample(106)
        self.sample(104, 30)
        self.sample(106, 30)
        self.sample(94, 30)
        self.sample(100, 870)
        self.sample(106, 900)
        self.now = ts("11:29")
        self.sample(106)
        self.now = ts("13:01")
        self.sample(106)
        self.assertEqual([r["rule"] for r in worker.snapshot()["signals"]], ["rise","fall","rise"])
        self.now = ts("09:31", "2026-06-02")
        self.sample(106)
        self.assertEqual(worker.snapshot()["totalCount"], 4)

    def test_five_minute_move_needs_continuous_focus(self):
        self.sample(100)
        self.sample(103, 300)
        self.assertEqual(worker.snapshot()["totalCount"], 0)
        for i in range(1,11):
            self.sample(103 if i < 10 else 100, 30)
        row, = worker.snapshot()["signals"]
        self.assertEqual((row["rule"],row["base"],row["price"]), ("move",103,100))
        self.assertLess(row["change"], -2)
        self.assertTrue(row["priority"])
        self.priority.reset_mock()
        data = worker.snapshot(readonly=True, market="CN", symbol=CODE, active_only=True)
        self.priority.assert_not_called()
        self.assertNotIn("priority", data["signals"][0])
        self.assertNotIn("test", data)
        self.assertFalse(worker.snapshot(readonly=True, market="US")["signals"])

    def test_background_test_is_durable_private_and_isolated(self):
        store.update({"op":"test"}, self.now)
        self.now += 29
        store.update({"op":"test"}, self.now)
        self.assertEqual(worker._maintenance(), 1)
        self.assertFalse(worker.snapshot()["test"])
        self.now += 1
        worker._maintenance()
        state = worker.snapshot()
        self.assertEqual((state["test"]["change"],state["testDue"],state["signals"]), (6,0,[]))
        self.assertFalse(state["test"]["missed"])
        store.update({"op":"test"}, self.now)
        self.now += 2000
        worker._maintenance()
        self.assertTrue(worker.snapshot()["test"]["missed"])
        self.quotes.assert_not_called()
        self.directory.assert_not_called()

    def test_private_route_origin_and_mcp_separation(self):
        try:
            import httpx
            import mcp
        except ModuleNotFoundError:
            self.skipTest("Use the panel runtime for transport tests.")
        with patch.dict(os.environ):
            import panel
        host = "127.0.0.1:50003"
        origin = "http://" + host
        app = panel.application(host, "/fake/")
        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
                self.assertEqual((await client.get("/monitor")).status_code, 404)
                self.assertEqual((await client.post("/fake/monitor",json={"op":"test"})).status_code, 403)
                client.headers.update({"origin":origin})
                self.assertEqual((await client.post("/fake/monitor",json={"op":"bad"})).status_code, 400)
                self.assertEqual((await client.get("/fake/monitor")).json()["settings"], store.DEFAULTS)
                self.assertGreater((await client.post("/fake/monitor",json={"op":"test"})).json()["testDue"],0)
                self.enable()
                body = dict(op="settings",revision=0,settings=store.DEFAULTS)
                self.assertEqual((await client.post("/fake/monitor",json=body)).status_code,409)
                client.headers.update({"x-portfolio-client":"readonly-mcp"})
                path = "/fake/read/market_signals"
                self.assertEqual((await client.post(path,json={"op":"test"})).status_code,400)
                self.sample(106)
                data = (await client.post(path,json={"symbol":"600000.SH"})).json()
                self.assertEqual(data["signals"][0]["symbol"], CODE)
                self.assertEqual(data["meta"]["query"], "market_signals")
                self.assertNotIn("test",data)
        asyncio.run(check())
