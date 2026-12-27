"""Offline checks for the review reader, including the shared Futu search."""

import sys
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import futu_client
import news_article
import news_futu
import news_review_evidence as evidence

ISSUER = "示例股份"
TEXT = "示例公司公开了初步计划，末段说明仍需监管部门批准。"
FLASH = dict(news_id=120, news_type="FLASH", title="示例股份发布计划", publish_time=1798000000000,
             content=f"<p>{TEXT}</p>", source="示例报")
OTHER = dict(provider="longbridge", id="longbridge:101", title="示例新闻", summary="")


class ReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.search = self.enterContext(patch.object(futu_client, "news_search", return_value=[]))
        self.longbridge = self.enterContext(patch.object(news_article, "_longbridge", return_value=TEXT))
        self.qq = self.enterContext(patch.object(news_futu.news_tencent, "read"))

    def test_empty_and_excess_batches_do_not_contact_anyone(self):
        self.assertEqual(evidence.read([]), [])
        with self.assertRaises(ValueError):
            evidence.read([OTHER] * 7)
        self.longbridge.assert_not_called()
        self.search.assert_not_called()

    def test_one_fresh_search_per_issuer_preserves_order_and_checks_each_edition(self):
        records = [dict(FLASH, news_id=n, content=f"<p>{n} {TEXT}</p>") for n in range(4)]
        cards = [news_futu._card(raw, ISSUER) for raw in records]
        self.search.return_value = [records[2], dict(records[1], content="<p>更正</p>"), records[0]]
        self.longbridge.return_value = TEXT + " https://example.org/news/1\n\n结尾"
        requested = [cards[0], OTHER, cards[1], cards[2], cards[3]]
        self.assertEqual(evidence.read(requested), [
            ("0 " + TEXT, "webapi.futunn.com"), (TEXT + "\n结尾", "longbridge.com"),
            (None, "mismatch"), ("2 " + TEXT, "webapi.futunn.com"), (None, "stale")])
        self.search.assert_called_once_with(ISSUER)
        self.search.return_value = []
        self.assertEqual(evidence.read(cards), [(None, "stale")] * 4)
        self.assertEqual(self.search.call_count, 2)

    def test_issuer_failure_is_scoped_and_its_diagnostic_is_not_returned(self):
        def fetch(issuer):
            if issuer == ISSUER:
                raise futu_client.FutuError("private diagnostic", 429)
            return [FLASH]

        self.search.side_effect = fetch
        other = "另一家公司"
        cards = [news_futu._card(FLASH, issuer) for issuer in (ISSUER, other)]
        self.assertEqual(evidence.read([*cards, cards[0], OTHER]), [
            (None, "article_limited"), (TEXT, "webapi.futunn.com"),
            (None, "article_limited"), (TEXT, "longbridge.com")])
        self.search.assert_has_calls([call(ISSUER), call(other)], any_order=True)
        self.assertEqual(self.search.call_count, 2)

    def test_no_truncation_or_summary_substitution(self):
        content = [f"<p>{TEXT}…</p>", f"<p>付费后阅读{TEXT}</p>", "<p>" + "字" * 33000 + "</p>"]
        rows = [dict(FLASH, news_id=i, content=c) for i, c in enumerate(content)]
        self.search.return_value = rows
        self.assertEqual(evidence.read([news_futu._card(raw, ISSUER) for raw in rows]), [
            (None, "incomplete"), (None, "restricted"), (None, "too_long")])
        self.search.assert_called_once()

    def test_timeout_drops_only_the_unfinished_article(self):
        gate = Event()

        def delayed(article):
            if article["id"] == OTHER["id"]:
                gate.wait(timeout=2)
            return TEXT

        self.longbridge.side_effect = delayed
        try:
            with patch.object(evidence, "_TIMEOUT", 0.2):
                result = evidence.read([OTHER, dict(OTHER, id="longbridge:102")])
                self.assertEqual(result, [(None, "timeout"), (TEXT, "longbridge.com")])
        finally:
            gate.set()

    def test_transient_search_failure_retries_one_shared_lookup_only(self):
        card = news_futu._card(FLASH, ISSUER)
        self.search.side_effect = [futu_client.FutuError("unavailable"), [FLASH]]
        with patch.object(evidence.time, "sleep"):
            result = evidence.read([card, card])
        self.assertEqual(result, [(TEXT, "webapi.futunn.com")] * 2)
        self.assertEqual(self.search.call_count, 2)
        for status in (401, 403, 429):
            self.search.reset_mock()
            self.search.side_effect = futu_client.FutuError("denied", status)
            self.assertIsNone(evidence.read([card])[0][0])
            self.search.assert_called_once()
