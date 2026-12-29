"""Synthetic exchange times and isolated queues. No live prices or model calls."""

from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]
import holdings
import research_conditions as rules
import research_store as store
import research_watch as watch
import scan_store as scan


def stamp(clock, day="2026-06-01"):
    return int(datetime.fromisoformat(f"{day}T{clock}+08:00").timestamp())


class LunchClock(unittest.TestCase):
    def test_break_by_exchange_and_trading_date(self):
        for market, close in (("CN", "11:30"), ("HK", "12:00")):
            for clock in ("09:45", "12:05", "14:00"):
                with self.subTest(market=market, clock=clock):
                    self.assertEqual(scan.lunch_window(market, stamp(clock)), (stamp(close), stamp("13:00")))
        for market, day in (
            ("US", "2026-06-01"), ("CN", "2026-06-06"), ("CN", "2026-10-01"),
            ("HK", "2026-12-24"), ("CN", "2099-06-01"),
        ):
            with self.subTest(market=market, day=day):
                at = stamp("23:50" if market == "US" else "11:50", day)
                self.assertEqual(scan.lunch_window(market, at), (0, 0))
                self.assertEqual(scan.market_expiry(market, at), at + 1800)

    def test_dispatch_close_matches_local_trading_calendar(self):
        self.assertEqual(scan.day_close("CN", stamp("11:29")),stamp("15:00"))
        self.assertEqual(scan.day_close("CN", stamp("12:00","2026-10-01")),0)
        self.assertEqual(scan.day_close("HK", stamp("11:59","2026-12-24")),stamp("12:00","2026-12-24"))
        self.assertEqual(scan.day_close("US", stamp("23:59","2026-12-24")),stamp("02:00","2026-12-25"))

    def test_only_unspent_seconds_survive_the_break(self):
        for market, at, expires in (
            ("CN", "11:00", "11:30"), ("CN", "11:00:01", "13:00:01"),
            ("CN", "11:29:59", "13:29:59"), ("CN", "11:30", "13:30"),
            ("CN", "12:37", "13:30"), ("CN", "13:00", "13:30"),
            ("CN", "14:59", "15:29"), ("HK", "11:30", "12:00"),
            ("HK", "11:40", "13:10"), ("HK", "12:20", "13:30"),
        ):
            with self.subTest(market=market, at=at):
                self.assertEqual(scan.market_expiry(market, stamp(at)), stamp(expires))
        self.assertEqual(scan.market_expiry("CN", stamp("11:29"), 90), stamp("13:00:30"))
        self.assertEqual(scan.market_expiry("CN", stamp("12:00"), 0), stamp("12:00"))


class LunchQueue(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(holdings, HOME=home, DATABASE=home / "private.sqlite"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Unexpected network")))
        self.db = self.enterContext(store.transaction(True))
        self.w = dict(id=1, symbol="600000.XSHG", market="CN", name="样例证券", version=1,
                      since=stamp("09:30"), until=stamp("15:00"), quoteAt=0, lastTrigger=0,
                      conditions=[dict(kind="price_below", value=10, upper=0, text="")], runtime={})
        self.db.execute("""INSERT INTO watches(id,symbol,market,name,since,until,status)
                           VALUES(:id,:symbol,:market,:name,:since,:until,'active')""", self.w)

    def pending(self):
        job, = self.db.execute("SELECT * FROM jobs WHERE status='queued'")
        lead, = store.evidence(self.db, job["id"])
        self.assertEqual(job["expires"], lead["expires"])
        return lead

    def test_market_signal_uses_quote_time_and_does_not_extend_quote_freshness(self):
        code = self.w["symbol"]
        q = dict(symbol=code, name="样例证券", price=11, previous=10, stamp=stamp("11:26"), source="test")
        with scan.transaction(True) as db:
            def observe(clock):
                return scan.observe(db, "CN", [code], {code: q}, set(), scan.DEFAULTS, stamp(clock))
            self.assertEqual(observe("11:27")["valid"], 1)
            self.assertEqual(observe("13:00")["stale"], 1)
            row, = db.execute("SELECT stamp,detected,expires FROM signals")
            self.assertEqual(tuple(row), (stamp("11:26"), stamp("11:27"), stamp("13:26")))

    def test_position_alarm_preserves_quote_time_and_threshold(self):
        w = self.w
        w["management"] = [dict(account="trend", symbol=w["symbol"], origin=1, version=1,
                                stamp=w["since"], initial=10000, basis=1000000, qty=100,
                                plan=dict(conditions=w["conditions"]))]
        q = dict(symbol=w["symbol"], price=9.5, stamp=stamp("11:26"))
        rules._prices(self.db, w, stamp("11:27"), q, {})
        lead = self.pending()
        self.assertEqual((lead["kind"], lead["quoteAt"], lead["expires"]),
                         ("position", stamp("11:26"), stamp("13:26")))
        self.assertEqual(lead["criteria"], [dict(kind="price_below", value=10)])
        store.recover(self.db, stamp("13:25:59"))
        self.assertEqual(self.pending(), lead)
        store.recover(self.db, stamp("13:26"))
        self.assertEqual(self.db.execute("SELECT message FROM jobs").fetchone()[0], store.EXPIRED)

    def test_watch_price_clock_obeys_observation_deadline(self):
        self.w["until"] = stamp("13:05")
        q = dict(symbol=self.w["symbol"], price=9.5, stamp=stamp("11:26"))
        rules._prices(self.db, self.w, stamp("11:27"), q, {})
        lead = self.pending()
        self.assertEqual((lead["kind"], lead["trigger"], lead["expires"]), ("watch", "price", stamp("13:05")))

    def test_hk_watch_price_counts_from_quote_before_noon(self):
        self.w.update(symbol="00700.HK", market="HK")
        self.db.execute("UPDATE watches SET symbol=:symbol,market=:market WHERE id=:id", self.w)
        q = dict(symbol=self.w["symbol"], price=9.5, stamp=stamp("11:45"))
        rules._prices(self.db, self.w, stamp("11:47"), q, {})
        lead = self.pending()
        self.assertEqual((lead["stamp"], lead["detected"], lead["expires"]),
                         (stamp("11:45"), stamp("11:47"), stamp("13:15")))

    def test_watch_news_keeps_wall_clock(self):
        now = stamp("11:26")
        self.assertTrue(watch.queue(self.db, self.w, now, "news", "article", "公告", stamp=now))
        self.assertEqual(self.pending()["expires"], stamp("11:56"))

    def test_only_fresh_appointment_retry_pauses_and_original_is_unchanged(self):
        db, w = self.db, self.w
        at = stamp("10:00")

        def schedule(ts):
            return watch.queue(db, w, ts, "time", "follow:1", "定时复核", stamp=at)

        original = schedule(at)
        w.update(lastJob=original, lastTrigger=at)
        store.recover(db, stamp("11:25"))
        self.assertTrue(schedule(stamp("11:25")))
        lead = self.pending()
        self.assertEqual((lead["retryOf"], lead["stamp"], lead["expires"]),
                         (original, stamp("11:25"), stamp("13:25")))
        store.recover(db, stamp("12:30"))
        self.assertEqual(self.pending(), lead)
        old = db.execute("SELECT status,message,started,expires FROM jobs WHERE id=?", (original,)).fetchone()
        self.assertEqual(tuple(old), ("dropped", store.EXPIRED, 0, stamp("10:30")))
        self.assertFalse(schedule(stamp("13:00")))
