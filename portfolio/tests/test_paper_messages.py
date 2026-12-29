"""Simulated-order inbox from verified synthetic reports to durable, local replies."""

import importlib.util
import sqlite3
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "tests"), str(BASE), str(BASE.parent)]

import test_paper_auto as fixture
import paper_messages as messages
import paper_store as store

BUY, HOLD, SELL = fixture.BUY, fixture.HOLD, fixture.SELL
CODE, PEER = fixture.CODE, fixture.PEER


def reply(item, choice):
    return dict(op="reply", id=item["id"], revision=item["revision"], choice=choice)


class PaperMessages(unittest.TestCase):
    def setUp(self):
        # Reuse just the fake CLI and feed harness, without inheriting its test cases.
        self.f = fixture.AutomaticPaper()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def inbox(self, body=None):
        return messages.handle(body, self.f.ts)

    def only(self, body=None):
        (row,) = self.inbox(body)["items"]
        return row

    def buy(self, *decisions):
        self.f.enable()
        self.f.study(*decisions)
        return self.only()

    def assert_pending(self, count):
        now = self.f.ts
        state = self.inbox()
        badge = messages.badge(now)
        self.assertEqual((badge["now"], state["now"]), (now, now))
        self.assertEqual((badge["pending"], state["pending"]), (count, count))
        self.assertEqual(count, sum(item["status"] == "pending" for item in state["items"]))
        self.assertNotIn("items", badge)

    def test_one_study_five_roles_only_probe_buys_and_gets_a_message(self):
        self.f.enable(accounts=dict.fromkeys(store.ACCOUNTS, True))
        holds = [dict(HOLD, account=key) for key in store.ACCOUNTS if key != "probe"]
        job = self.f.study(*holds, dict(BUY, account="probe", sizePct=5))
        self.f.run.assert_called_once()
        self.assertIn("进攻试仓", self.f.prompt)
        self.assertEqual(len(holds), 4)
        for hold in holds:
            account = self.f.view(hold["account"])
            self.assertFalse(account["orders"])
            self.assertEqual(account["decisions"][0]["action"], "hold")
        notification = self.only()
        self.assertEqual(notification["jobId"], job)
        self.assertEqual([r["account"] for r in notification["decisions"]], ["probe"])
        self.assert_pending(1)
        self.f.tick()
        probe = self.f.view("probe")
        self.assertEqual(probe["decisions"][0]["status"], "filled")
        self.assertEqual(probe["positions"][0]["qty"], 400)
        self.assertEqual(self.only()["id"], notification["id"])

    def test_no_creation_for_empty_inbox_and_no_manual_or_unaccepted_proposals(self):
        self.assert_pending(0)
        self.assertFalse(store.path().exists())
        self.f.enable()
        self.f.study(HOLD, dict(BUY, account="trend", limit=12))
        self.assertEqual(self.f.view()["decisions"][0]["status"], "hold")
        self.assertEqual(self.f.view("trend")["decisions"][0]["status"], "blocked")
        manual = dict(
            op="place",
            side="buy",
            account="free",
            symbol=CODE,
            price="10.01",
            qty=100,
            requestId="manual-message-test",
        )
        store.handle(manual, self.f.ts)
        self.f.tick()
        self.assertTrue(self.f.view()["fills"])
        self.assertEqual(self.inbox()["items"], [])
        self.assert_pending(0)

    def test_immediate_single_message_for_accepted_accounts_only(self):
        self.f.enable()
        job = self.f.study(
            BUY,
            dict(BUY, account="value"),
            dict(HOLD, account="trend"),
            dict(BUY, account="event", limit=12),
            drain=False,
        )
        self.assertEqual(self.inbox()["items"], [])
        self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        item = self.only()
        self.assertEqual((item["jobId"], item["symbol"], item["name"]), (job, CODE, "样例"))
        self.assertTrue(item["reportAvailable"])
        self.assertEqual((item["summary"], item["risks"]), ("测试摘要", "风险"))
        self.assertEqual((item["stamp"], item["expires"]), (self.f.ts, self.f.ts + 1800))
        self.assertEqual((item["reference"], item["quoteStamp"]), ("10.00", self.f.ts))
        self.assertEqual((item["latest"], item["asOf"]), ("10.00", self.f.ts))
        self.assertEqual((item["status"], item["choice"], item["history"]), ("pending", "", []))
        self.assertTrue(item["active"] and item["canSnooze"])
        self.assertEqual({d["account"] for d in item["decisions"]}, {"free", "value"})
        self.assertEqual(len(item["decisions"]), 2)
        for d in item["decisions"]:
            self.assertEqual(d, self.f.view(d["account"])["decisions"][0])
            self.assertEqual(d["status"], "open")
        self.assert_pending(1)
        self.f.run.assert_called_once()
        self.f.fetch.assert_called_once_with(CODE)

    def test_scheduled_report_groups_by_security_not_job_alone(self):
        self.f.enable()
        self.f.set_cn(True)
        self.f.ts = fixture.stamp("15:32", day="2026-06-02")
        self.assertTrue(fixture.worker.schedule.poll(self.f.ts))
        self.f.proposals = [BUY, dict(BUY, symbol=PEER), dict(BUY, account="value", symbol=PEER)]
        with patch.object(fixture.worker.research_brief, "context", return_value={}):
            self.assertTrue(fixture.worker.dispatch(self.f.stop))
        self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        self.assert_pending(2)
        rows = {item["symbol"]: item for item in self.inbox()["items"]}
        self.assertEqual(rows[CODE]["jobId"], rows[PEER]["jobId"])
        self.assertNotEqual(rows[CODE]["id"], rows[PEER]["id"])
        for code, n in [(CODE, 1), (PEER, 2)]:
            self.assertEqual([d["symbol"] for d in rows[code]["decisions"]], [code] * n)
            self.assertEqual(rows[code]["expires"], fixture.stamp("10:00", day="2026-06-03"))
        self.inbox(reply(rows[CODE], "yes"))
        self.assert_pending(1)
        other = next(x for x in self.inbox()["items"] if x["symbol"] == PEER)
        self.assertFalse(other["choice"] or other["history"])

    def test_later_job_same_security_gets_a_separate_choice(self):
        first = self.buy()
        self.inbox(reply(first, "no"))
        self.f.tick()
        self.f.ts += 1801
        second = self.f.study(dict(BUY, sizePct=5))
        self.assert_pending(1)
        rows = {r["jobId"]: r for r in self.inbox()["items"]}
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(first["id"], rows[second]["id"])
        self.assertEqual(rows[first["jobId"]]["choice"], "no")
        self.assertEqual(rows[second]["choice"], "")

    def test_sell_only_is_informational_but_buy_and_sell_share_one_prompt(self):
        self.buy()
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-02")
        job = self.f.study(dict(SELL, sizePct=50))
        sale = next(i for i in self.inbox()["items"] if i["jobId"] == job)
        self.assertEqual(sale["status"], "info")
        self.assertFalse(sale["active"] or sale["canSnooze"])
        self.assert_pending(0)
        with self.assertRaises(store.Conflict):
            self.inbox(reply(sale, "yes"))
        self.f.tick()
        mixed = self.f.study(SELL, dict(BUY, account="trend"))
        (row,) = [i for i in self.inbox()["items"] if i["jobId"] == mixed]
        self.assertEqual({d["action"] for d in row["decisions"]}, {"buy", "sell"})
        self.assert_pending(1)
        order = next(d["orderId"] for d in row["decisions"] if d["action"] == "buy")
        store.handle(dict(op="cancel", account="trend", id=order), self.f.ts)
        self.assert_pending(0)
        with self.assertRaises(store.Conflict):
            self.inbox(reply(row, "yes"))

    def test_accepted_exit_alert_is_immediate_unread_and_replay_safe(self):
        source = self.only(reply(self.buy(), "yes"))
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-02")
        job = self.f.study(SELL, drain=False)
        with fixture.research.transaction() as db:
            staged = tuple(db.execute("SELECT * FROM paper_queue").fetchone())
        self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        sale, original = self.inbox()["items"]
        self.assertEqual((sale["jobId"], sale["status"], sale["decisions"][0]["status"]), (job,"info","open"))
        self.assertEqual(sale["exitAlert"], dict(
            unread=True, readAt=0, accounts=["free"],
            sources=[dict(account="free", messageId=source["id"], jobId=source["jobId"])]))
        self.assertIsNone(original["exitAlert"])
        self.assert_pending(0)
        for data in (self.inbox(), messages.badge(self.f.ts)):
            self.assertEqual((data["exitUnread"], data["exitLatestId"]), (1, sale["id"]))
        self.f.tick()
        self.f.ts += 3600
        self.assertEqual(messages.badge(self.f.ts)["exitUnread"], 1)
        req = dict(op="readExit", id=sale["id"])
        before = self.f.view()
        acknowledged = self.inbox(req)
        read = acknowledged["items"][0]
        self.assertEqual((acknowledged["exitUnread"], acknowledged["exitLatestId"]), (0,0))
        self.assertEqual(read["exitAlert"], dict(sale["exitAlert"], unread=False, readAt=self.f.ts))
        self.assertFalse(read["history"] or read["choice"])
        self.assertEqual(acknowledged["items"][1]["history"], source["history"])
        self.assertEqual(self.f.view(), before)
        self.f.ts += 3
        self.assertEqual(self.inbox(req)["items"][0]["exitAlert"], read["exitAlert"])
        with fixture.research.transaction(True) as db:
            db.execute("INSERT INTO paper_queue VALUES(?,?)", staged)
        self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        self.assertEqual(self.inbox()["exitUnread"], 0)
        self.assertEqual(len(self.inbox()["items"]), 2)

    def test_partial_sales_continue_tracking_and_new_holding_is_separate(self):
        self.inbox(reply(self.buy(), "yes"))
        self.f.tick(qty=100)
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-02")
        first = self.f.study(dict(SELL, sizePct=50))
        self.f.tick()
        last = self.f.study(SELL)
        self.f.tick()
        self.assertFalse(self.f.view()["positions"])
        self.f.study(BUY)
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-03")
        unrelated = self.f.study(SELL)
        inbox = self.inbox()
        self.assertEqual(inbox["exitUnread"], 2)
        final, reduced, other = inbox["items"][:3]
        self.assertEqual((final["jobId"], reduced["jobId"], other["jobId"]), (last,first,unrelated))
        self.assertIsNone(other["exitAlert"])
        self.assertEqual(reduced["exitAlert"]["accounts"], ["free"])
        self.assertEqual(len(reduced["exitAlert"]["sources"]), 1)
        self.assertEqual(reduced["decisions"][0]["operation"], "减仓")
        unread = self.inbox(dict(op="readExit",id=final["id"]))
        self.assertEqual((unread["exitUnread"], unread["exitLatestId"]), (1,reduced["id"]))

    def test_changed_choice_and_other_strategy_do_not_trigger_exit_alert(self):
        yes = self.only(reply(self.buy(), "yes"))
        self.inbox(reply(yes, "no"))
        self.f.tick()
        self.f.study(dict(BUY, account="trend"))
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-02")
        self.f.study(SELL,dict(SELL, account="trend"))
        self.assertFalse(self.inbox()["exitUnread"])
        self.assertIsNone(self.inbox()["items"][0]["exitAlert"])

    def test_account_and_stock_scope_grouped_exit_with_independent_buy_reply(self):
        source = self.buy(BUY, dict(BUY, account="trend"))
        self.inbox(reply(source, "yes"))
        self.f.tick()
        self.f.study(dict(BUY, account="event"))
        self.f.tick()
        self.f.study(dict(BUY, symbol=PEER), symbol=PEER)
        self.f.ts += 1
        store.process(self.f.book(PEER), self.f.ts)
        self.f.ts = fixture.stamp(day="2026-06-02")
        self.f.study(dict(SELL, symbol=PEER), symbol=PEER)
        self.assertFalse(self.inbox()["exitUnread"])
        self.f.study(SELL, dict(SELL, account="trend"), dict(SELL, account="event"),
                     dict(BUY, account="value"))
        sale = self.inbox()["items"][0]
        self.assertEqual(sale["exitAlert"]["accounts"], ["free", "trend"])
        self.assertEqual(len(sale["exitAlert"]["sources"]), 2)
        self.assert_pending(1)
        self.assertEqual(messages.badge(self.f.ts)["pendingExits"], 1)
        answered = self.inbox(reply(sale,"no"))
        self.assertEqual(answered["pendingExits"], 0)
        self.assertEqual((answered["pending"],answered["exitUnread"]), (0,1))
        done = self.inbox(dict(op="readExit", id=sale["id"]))
        self.assertEqual((done["pending"],done["exitUnread"]), (0,0))
        self.assertEqual(done["items"][0]["choice"], "no")

    def test_unfilled_add_and_blocked_sale_never_create_a_followup(self):
        self.buy()
        self.f.tick()
        self.f.ts += 1801
        self.f.study(dict(BUY, sizePct=5))
        add = self.inbox()["items"][0]
        self.inbox(reply(add,"yes"))
        store.handle(dict(op="cancel", account="free", id=add["decisions"][0]["orderId"]), self.f.ts)
        self.f.ts = fixture.stamp(day="2026-06-02")
        self.f.study(SELL)
        self.assertIsNone(self.inbox()["items"][0]["exitAlert"])
        self.assertFalse(self.inbox()["exitUnread"])

    def test_unaccepted_sell_and_invalid_acknowledgements_never_mutate_intent(self):
        buy = self.only(reply(self.buy(), "yes"))
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-02")
        self.f.study(dict(SELL, limit=12))
        self.assertEqual(self.f.view()["decisions"][0]["status"], "blocked")
        self.assertFalse(self.inbox()["exitUnread"])
        for body in (dict(op="readExit",id=buy["id"]), dict(op="readExit",id=True),
                     dict(op="readExit",id=buy["id"],choice="yes"), dict(op="readExit",id=-1)):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.inbox(body)
        self.assertEqual(self.only()["history"], buy["history"])

    def test_upgrade_does_not_promote_old_sales_and_unread_survives_history_limit(self):
        self.inbox(reply(self.buy(), "yes"))
        self.f.tick()
        self.f.ts = fixture.stamp(day="2026-06-02")
        old = self.f.study(dict(SELL, sizePct=50))
        with store.transaction(self.f.ts) as db:
            db.execute("DROP TABLE message_exit_alerts")
            db.execute("PRAGMA user_version=7")
        self.assertFalse(self.inbox()["exitUnread"])
        self.f.tick()
        new = self.f.study(SELL)
        now = self.f.ts + 3600
        with store.transaction(now) as db:
            db.executemany("""INSERT INTO message_inbox(job,symbol,name,stamp,expires,has_buy,
                              reference,quote_stamp,summary,risks)
                              VALUES(?,?,?,1,2,0,10000,1,'','')""",
                           [(n, CODE, "样例") for n in range(500, 601)])
        self.f.ts = now
        inbox = self.inbox()
        self.assertEqual(inbox["exitUnread"], 1)
        self.assertEqual(inbox["items"][0]["jobId"], new)
        self.assertNotIn(old, [r["jobId"] for r in inbox["items"]])
        self.assertEqual(len(inbox["items"]), 101)

    def test_no_never_cancels_and_yes_never_places_orders_or_changes_fills(self):
        initial = self.buy()
        before = self.f.view()
        answered = self.only(reply(initial, "no"))
        self.assertEqual(self.f.view(), before)
        self.assertEqual((answered["status"], answered["choice"]), ("answered", "no"))
        self.assert_pending(0)
        self.f.tick(qty=100)
        self.assertEqual(self.only()["decisions"][0]["status"], "partial")
        self.f.tick(last=9980)
        filled = self.only()
        self.assertTrue(filled["active"])
        self.assertEqual(filled["decisions"][0]["status"], "filled")
        before = self.f.view()
        changed = self.only(reply(filled, "yes"))
        self.assertEqual(self.f.view(), before)
        self.assertEqual(len(before["positions"]), 1)
        self.assertEqual(changed["status"], "answered")
        self.assertEqual(changed["choice"], "yes")
        self.assertEqual(
            changed["history"],
            [
                dict(choice="no", stamp=initial["stamp"], price="10.00", asOf=initial["quoteStamp"]),
                dict(choice="yes", stamp=self.f.ts, price="9.98", asOf=self.f.ts),
            ],
        )
        self.f.ts = initial["expires"]
        final = self.only()
        self.assertEqual(final["status"], "answered")
        self.assertFalse(final["active"])
        self.assertEqual(final["history"], changed["history"])
        with self.assertRaises(store.Conflict):
            self.inbox(reply(final, "no"))
        self.f.fetch.assert_called_once()
        self.f.run.assert_called_once()

    def test_snooze_counts_down_once_and_does_not_extend_the_original_expiry(self):
        first = self.buy()
        request = reply(first, "later")
        deferred = self.only(request)
        self.assertEqual(deferred["remindAt"], self.f.ts + 300)
        self.assertEqual((deferred["status"], deferred["choice"]), ("snoozed", "later"))
        self.assertFalse(deferred["canSnooze"])
        self.assert_pending(0)
        self.f.ts += 299
        self.assertEqual(self.only(request)["remindAt"], deferred["remindAt"])
        self.assert_pending(0)
        self.f.ts += 1
        self.assert_pending(1)
        due = self.only()
        self.assertTrue(due["reminded"])
        self.assertEqual(due["expires"], first["expires"])
        self.assertFalse(due["canSnooze"])
        with self.assertRaises(store.Conflict):
            self.inbox(reply(due, "later"))
        answered = self.only(reply(due, "yes"))
        self.assertEqual([e["choice"] for e in answered["history"]], ["later", "yes"])
        self.assertIsNone(answered["history"][-1]["price"])  # No fresh mark after five minutes.
        self.assertEqual(answered["history"][-1]["asOf"], 0)
        self.assert_pending(0)

    def test_no_snooze_when_reminder_would_arrive_at_or_after_expiry(self):
        row = self.buy()
        self.f.ts = row["expires"] - 300
        self.assertFalse(self.only()["canSnooze"])
        with self.assertRaises(store.Conflict):
            self.inbox(reply(row, "later"))
        self.assert_pending(1)
        self.f.ts += 300
        closed = self.only()
        self.assertEqual(closed["status"], "expired")
        self.assertEqual(closed["decisions"][0]["status"], "expired")
        self.assertFalse(closed["active"])
        self.assert_pending(0)
        with self.assertRaises(store.Conflict):
            self.inbox(reply(row, "no"))
        self.assertFalse(self.only()["history"])

    def test_last_cancellation_withdraws_snoozed_message_without_reviving_it(self):
        row = self.buy(BUY, dict(BUY, account="event"))
        orders = {d["account"]: d["orderId"] for d in row["decisions"]}
        store.handle(dict(op="cancel", account="free", id=orders["free"]), self.f.ts)
        self.assert_pending(1)
        deferred = self.only(reply(row, "later"))
        self.f.ts += 1
        store.handle(dict(op="cancel", account="event", id=orders["event"]), self.f.ts)
        self.f.ts = deferred["remindAt"]
        self.assert_pending(0)
        self.assertEqual(self.only()["status"], "cancelled")
        with self.assertRaises(store.Conflict):
            self.inbox(reply(deferred, "yes"))
        self.f.ts = deferred["expires"] + 1
        self.assertEqual(self.only()["status"], "cancelled")

    def test_late_price_update_does_not_reclassify_expiry(self):
        row = self.buy()
        self.f.ts = row["expires"] - 1
        late = self.f.book(CODE, last=10500)
        self.f.ts += 2
        self.assertEqual(self.only()["status"], "expired")
        store.process(late, self.f.ts)
        self.assertEqual(self.only()["status"], "expired")

    def test_newer_price_breached_limit_while_automatic_book_was_in_flight(self):
        self.f.enable()
        self.f.study(drain=False)
        older = self.f.book(CODE)
        self.f.ts += 1
        store.process(self.f.book(CODE, last=10500), self.f.ts)
        with patch.object(fixture.auto, "_book", return_value=older):
            self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        self.assertFalse(self.inbox()["items"])
        self.assertIn("偏离", self.f.view()["decisions"][0]["note"])

    def test_lunch_reference_shared_and_journaled_but_only_new_afternoon_depth_can_fill(self):
        self.f.ts = noon = fixture.stamp("12:04")
        close = fixture.stamp("11:30")
        bar = dict(symbol=CODE, stamp=close, price=10000)
        with patch.object(fixture.paper_market, "fetch_morning_close", return_value=bar) as feed:
            row = self.buy(BUY, dict(BUY, account="event"))
            feed.assert_called_once_with(CODE)
        self.assertEqual((row["quoteStamp"], row["asOf"]), (close, close))
        self.assertEqual(len(row["decisions"]), 2)
        for decision in row["decisions"]:
            self.assertEqual((decision["status"], decision["expires"]), ("open", fixture.stamp("13:30")))
        with store.transaction(noon, read_only=True) as db:
            orders = db.execute("SELECT quote_stamp FROM decisions WHERE order_id IS NOT NULL")
            self.assertEqual([d[0] for d in orders], [noon, noon])
        self.assertEqual(self.only(reply(row, "yes"))["history"][0]["asOf"], close)
        self.f.ts = fixture.stamp("12:59:59")
        old = self.f.book(CODE)
        store.process(old, self.f.ts)
        self.f.ts += 1
        store.process(old, self.f.ts)
        self.assertFalse(self.f.view()["fills"])
        self.assertIsNone(self.only()["latest"])
        self.f.tick()
        self.assertTrue(all(d["status"] == "filled" for d in self.only()["decisions"]))

    def test_unverified_lunch_neither_reserves_cash_nor_notifies(self):
        self.f.ts = fixture.stamp("12:04")
        self.f.enable()
        with patch.object(fixture.paper_market, "fetch_morning_close", return_value=None):
            self.f.study()
        view = self.f.view()
        self.assertIn("11:30", view["decisions"][0]["note"])
        self.assertFalse(view["orders"] or self.inbox()["items"])
        self.assertEqual(view["accounts"][0]["frozen"], "0.00")

    def test_lunch_does_not_relabel_a_stale_mark_as_the_reply_price(self):
        self.f.ts = fixture.stamp("11:01")
        row = self.buy()
        self.f.ts = fixture.stamp("12:03")
        answer = self.only(reply(row, "no"))
        self.assertIsNone(answer["latest"])
        self.assertIsNone(answer["history"][-1]["price"])
        self.assertEqual(answer["reference"], "10.00")

    def test_schema_upgrade_never_backfills_old_orders_or_rewrites_balances(self):
        self.buy()
        before = self.f.view()
        with store.transaction(self.f.ts) as db:
            db.execute("DROP TABLE message_replies")
            db.execute("DROP TABLE message_inbox")
            db.execute("PRAGMA user_version=2")
        self.assert_pending(0)
        self.assertEqual(self.f.view(), before)

    def test_fill_does_not_close_prompt_but_material_price_gap_does(self):
        row = self.buy()
        self.f.tick()
        self.f.tick(last=10300)
        self.assert_pending(1)
        self.assertEqual(self.only()["decisions"][0]["status"], "filled")
        self.assertEqual(store.targets(self.f.ts), ({CODE}, {CODE}))
        self.f.tick(last=10310)
        self.f.tick(last=10000)
        self.assert_pending(0)
        self.assertEqual(store.targets(self.f.ts), ({CODE}, set()))
        closed = self.only()
        self.assertEqual(closed["status"], "cancelled")
        self.assertEqual(closed["decisions"][0]["status"], "filled")
        with self.assertRaises(store.Conflict):
            self.inbox(reply(row, "yes"))

    def test_retry_with_same_choice_is_idempotent_other_stale_replies_cannot_overwrite(self):
        row = self.buy()
        yes = reply(row, "yes")
        first = self.only(yes)
        self.assertEqual(self.only(yes), first)
        self.assertEqual(self.only(reply(first, "yes")), first)
        with self.assertRaises(store.Conflict):
            self.inbox(reply(row, "no"))
        no = reply(first, "no")
        second = self.only(no)
        with self.assertRaises(store.Conflict):
            self.inbox(yes)
        self.f.ts = row["expires"] + 1
        final = self.only(no)
        self.assertEqual(final["choice"], "no")
        self.assertEqual(final["history"], second["history"])
        self.assertEqual(len(final["history"]), 2)

    def test_concurrent_windows_only_one_distinct_choice_wins(self):
        row = self.buy()

        def submit(choice):
            try:
                return self.only(reply(row, choice))["choice"]
            except store.Conflict:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, ["yes", "no"] * 4))
        winner = self.only()
        self.assertIn(winner["choice"], {"yes", "no"})
        self.assertEqual(results.count(None), 4)
        self.assertEqual(results.count(winner["choice"]), 4)
        self.assertEqual(len(winner["history"]), 1)
        self.assertEqual(winner["revision"], row["revision"] + 1)
        self.assert_pending(0)

    def test_acknowledgement_replay_and_restart_preserve_choice_without_republication(self):
        self.f.enable()
        self.f.study(drain=False)
        with fixture.research.transaction() as db:
            staged = tuple(db.execute("SELECT * FROM paper_queue").fetchone())
        self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        row = self.only()
        first = self.only(reply(row, "yes"))
        with fixture.research.transaction(True) as db:
            db.execute("INSERT INTO paper_queue VALUES(?,?)", staged)
        self.assertTrue(fixture.auto.drain(lambda: self.f.ts))
        spec = importlib.util.spec_from_file_location("messages_reopened", messages.__file__)
        reopened = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reopened)
        data = reopened.handle(ts=self.f.ts)
        self.assertEqual(data["items"], [first])
        self.assertEqual(data["pending"], 0)
        self.assertEqual(len(self.f.view()["orders"]), 1)

    def test_archived_or_unavailable_research_does_not_erase_the_reply_journal(self):
        row = self.buy()
        with patch.object(messages.research, "transaction", side_effect=sqlite3.OperationalError("offline")):
            fallback = self.only(reply(row, "yes"))
        self.assertFalse(fallback["reportAvailable"])
        self.assertTrue(self.only()["reportAvailable"])
        with fixture.research.transaction(True) as db:
            db.execute("DELETE FROM jobs WHERE id=?", (row["jobId"],))
        archived = self.only()
        self.assertEqual(archived, fallback)
        self.assertEqual(archived["summary"], "测试摘要")
        self.assertEqual(archived["choice"], "yes")

    def test_malformed_or_forged_replies_never_write_to_the_ledger(self):
        row = self.buy()
        before = self.f.view()
        valid = reply(row, "yes")
        for body in [
            {},
            [],
            dict(valid, op="place"),
            dict(valid, choice="buy"),
            dict(valid, choice=True),
            dict(valid, price="1.00"),
            dict(valid, id=True),
            dict(valid, id=0),
            dict(valid, revision=False),
            dict(valid, revision=-1),
            dict(valid, revision=2**63),
            dict(valid, id=row["id"] + 1),
            dict(valid, account="free"),
            dict(valid, stamp=self.f.ts + 1),
        ]:
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.inbox(body)
        self.assertEqual(self.only(), row)
        self.assertEqual(self.f.view(), before)
