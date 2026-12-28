"""The simulator runs without a broker, MCP client, model, or live quote server."""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE.parent)]

import httpx
import holdings
import paper_market
import paper_store
import paper_worker


def when(clock, day="2026-06-01"):
    return int(datetime.fromisoformat(f"{day}T{clock}+08:00").timestamp())


class PaperPanel(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(holdings, HOME=temp, DATABASE=temp / "broker.sqlite3"))
        self.now = when("09:10")
        self.enterContext(patch.object(paper_store, "time", SimpleNamespace(time=lambda: self.now)))
        self.feed = self.enterContext(patch.object(paper_market, "fetch", side_effect=self.book))
        with patch.dict(os.environ):
            import panel
        self.origin = "http://127.0.0.1:50003"
        app = panel.application("127.0.0.1:50003", "/private/")
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=self.origin, headers={"Origin": self.origin}
            )
        )
        self.buy = dict(
            op="place",
            account="free",
            symbol="600000",
            side="buy",
            price="10.01",
            qty=200,
            requestId="synthetic-order-01",
            day="2026-06-01",
        )
        self.url = "/private/paper"
        self.seen = {}

    def book(self, symbol):
        return dict(
            symbol=symbol,
            name="合成证券",
            stamp=self.now,
            last=10000,
            halted=False,
            bids=[dict(price=9990, qty=500)],
            asks=[dict(price=10010, qty=100)],
        )

    async def view(self):
        response = await self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        return response.json()

    async def test_only_local_panel_can_write(self):
        page = (await self.client.get("/")).text
        self.assertIn('id="paperTrading"', page)
        self.assertNotIn("<!-- paper-trading -->", page)
        self.assertNotIn("/private/", page)
        self.assertEqual((await self.client.get("/paper")).status_code, 404)
        self.assertEqual(
            (
                await self.client.post(self.url, json=self.buy, headers={"Origin": "https://example.org"})
            ).status_code,
            403,
        )
        self.assertEqual(
            (await self.client.post(self.url, json=self.buy, headers={"Host": "example.org"})).status_code, 403
        )
        self.assertEqual((await self.client.post(self.url, content=b"x" * 2050)).status_code, 413)
        for data in (b"null", b"[]", b"not-json", b'{"op":"run"}'):
            self.assertEqual((await self.client.post(self.url, content=data)).status_code, 400)
        self.assertEqual((await self.client.get(self.url + "?account=broker")).status_code, 400)
        self.feed.assert_not_called()
        self.assertFalse(paper_store.path().exists())
        self.assertFalse(holdings.DATABASE.exists())

    async def test_inbox_is_private_and_cannot_submit_orders_or_run_research(self):
        url = "/private/messages"
        for path in ("", "/badge"):
            self.assertEqual((await self.client.get("/messages" + path)).status_code, 404)
            response = await self.client.get(url + path)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json()["pending"], 0)
            self.assertEqual("items" in response.json(), not path)
        vote = dict(op="reply", id=1, revision=0, choice="yes")
        for headers in ({"Origin": "https://example.org"}, {"Host": "example.org"}):
            self.assertEqual((await self.client.post(url, json=vote, headers=headers)).status_code, 403)
        self.assertEqual((await self.client.post(url + "/badge", json=vote)).status_code, 405)
        self.assertEqual((await self.client.post(url, content=b"x" * 1025)).status_code, 413)
        for raw in (b"null", b"[]", b"{", b"\xff"):
            self.assertEqual((await self.client.post(url, content=raw)).status_code, 400)
        for body in (self.buy, dict(op="run", symbol="600000.XSHG"), dict(vote, qty=100)):
            self.assertEqual((await self.client.post(url, json=body)).status_code, 400)
        self.assertEqual((await self.client.post(url, json=vote)).status_code, 409)
        self.feed.assert_not_called()
        self.assertFalse(paper_store.path().exists())

    async def test_quote_preview_and_order_cancel(self):
        q = (await self.client.get(self.url + "/quote?symbol=600000")).json()
        self.assertEqual([q["symbol"], q["ask"], q["bid"], q["last"]], ["600000.XSHG", "10.01", "9.99", "10.00"])
        self.assertFalse(paper_store.path().exists())
        with patch.object(paper_worker, "wake") as wake:
            placed = (await self.client.post(self.url, json=self.buy)).json()
            wake.assert_called_once()
        self.assertEqual(paper_store.path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(placed["accounts"][0]["frozen"], "2007.00")
        self.assertEqual((await self.client.get(self.url + "?account=trend")).json()["orders"], [])
        self.assertEqual((await self.client.post(self.url, json=dict(self.buy, qty=300))).status_code, 409)
        cancel = dict(op="cancel", id=placed["orders"][0]["id"], account="free")
        result = (await self.client.post(self.url, json=cancel)).json()
        self.assertEqual(result["accounts"][0]["available"], "100000.00")
        self.assertEqual(result["orders"][0]["status"], "cancelled")
        self.assertFalse(holdings.DATABASE.exists())

    async def test_worker_only_tracks_active_symbols_and_recovers_from_outage(self):
        await paper_worker.tick(self.seen, self.now)
        self.assertFalse(paper_store.path().exists())
        await self.view()
        await paper_worker.tick(self.seen, self.now)
        self.feed.assert_not_called()
        await self.client.post(self.url, json=self.buy)
        await self.client.post(self.url, json=dict(self.buy, account="value", requestId="synthetic-order-02"))
        self.feed.reset_mock()
        await paper_worker.tick(self.seen, self.now)
        self.feed.assert_not_called()
        self.now = when("09:30")
        self.feed.side_effect = OSError("sensitive error")
        await paper_worker.tick(self.seen, self.now)
        self.feed.assert_called_once_with("600000.XSHG")
        self.assertFalse((await self.view())["fills"])
        outage = await self.client.get(self.url + "/quote?symbol=600000")
        self.assertEqual(outage.status_code, 503)
        self.assertNotIn("sensitive", outage.text)
        self.feed.side_effect = self.book
        self.now += 5
        await paper_worker.tick(self.seen, self.now)
        snap = await self.view()
        self.assertEqual(snap["orders"][0]["status"], "partial")
        self.assertEqual([a["cash"] for a in snap["accounts"]], ["98994.00", "100000.00"] * 2 + ["100000.00"])
        self.feed.reset_mock()
        self.now += 2
        await paper_worker.tick(self.seen, self.now)
        self.now = when("12:00")
        await paper_worker.tick(self.seen, self.now)
        self.feed.assert_not_called()
        self.now = when("14:57")
        await paper_worker.tick(self.seen, self.now)
        self.feed.assert_not_called()
        with paper_store.transaction(self.now) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM orders WHERE status='expired'").fetchone()[0], 2)
        self.now = when("15:05")
        await paper_worker.tick(self.seen, self.now)
        await paper_worker.tick(self.seen, self.now)
        self.feed.assert_called_once_with("600000.XSHG")
        snap = await self.view()
        self.assertEqual(snap["positions"][0]["asOf"], self.now)
        self.assertEqual(snap["positions"][0]["qty"], 100)
        self.assertEqual(snap["accounts"][0]["frozen"], "0.00")

    async def test_queued_order_checked_against_new_day_price_band(self):
        self.now = when("16:00", "2026-05-29")
        self.feed.side_effect = lambda symbol: dict(self.book(symbol), band=(9000, 11000))
        payload = dict(self.buy, price="11.50")
        queued = (await self.client.post(self.url, json=payload)).json()
        self.assertEqual(queued["orders"][0]["status"], "open")
        self.now = when("09:31")
        await paper_worker.tick(self.seen, self.now)
        data = await self.view()
        self.assertEqual(data["orders"][0]["status"], "cancelled")
        self.assertEqual(data["accounts"][0]["available"], "100000.00")
        self.assertFalse(data["fills"])
        response = await self.client.post(self.url, json=dict(payload, requestId="synthetic-order-02"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("11.00", response.json()["error"])

    async def test_unknown_calendar_keeps_records_but_blocks_new_orders(self):
        await self.client.post(self.url, json=self.buy)
        self.now = when("10:00", "2099-12-31")
        data = await self.view()
        self.assertTrue(data["error"])
        self.assertEqual(data["orders"][0]["status"], "expired")
        self.assertFalse(data["session"]["day"])
        response = await self.client.post(self.url, json=dict(self.buy, requestId="synthetic-order-02"))
        self.assertEqual(response.status_code, 400)
