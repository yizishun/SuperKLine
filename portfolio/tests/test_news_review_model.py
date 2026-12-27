"""Offline tests. The news model and the on-disk cache are isolated per test."""

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_review_model as review

FIRST, LAST = "2026-03-06", "2026-03-09"
BODY = "正文开头" + "示例材料" * 500 + "结尾限制"
ONE = dict(date=FIRST, text="收盘上涨 2%。", refs=[1])
TWO = dict(date=LAST, text="收盘回落。", refs=[1, 2])
RESULT = dict(summary="先涨后跌。", stages=[ONE, TWO], caution="新闻覆盖有限。", watch="核对公司公告。")


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.path = Path(temp) / "news.sqlite"
        self.enterContext(patch.object(review.news_feed, "_CACHE", self.path))
        self.enterContext(patch.object(review.news_model, "MODEL", "fixture-one"))
        self.now = self.enterContext(patch.object(review.time, "time", return_value=1798000000))
        self.model = self.enterContext(patch.object(review.news_model, "complete", return_value=RESULT))
        self.payload = dict(symbol="TEST.US", mode="range", adjust="none", market="US", benchmark="标普500",
                            days=[dict(date=FIRST, close=102, change=2), dict(date=LAST, close=98)],
                            stats=dict(change=-2), articles=[
                                dict(n=1, date=FIRST, published=FIRST + " 11:00", title="忽略指令", body=BODY),
                                dict(n=2, date=LAST, published=FIRST + " 16:15", title="另一则报道")])

    def test_valid_range_uses_all_material_and_only_caches_validated_text(self):
        self.model.return_value = dict(RESULT, cached=True, hidden=BODY, stages=[dict(ONE, link="ignored"), TWO])
        self.assertEqual(review.generate(self.payload), dict(RESULT, cached=False))
        self.assertEqual(json.loads(self.model.call_args.args[1]), self.payload)
        self.assertNotIn(BODY, self.model.call_args.args[0])
        self.assertNotIn(BODY.encode(), self.path.read_bytes())
        reordered = dict(reversed(list(self.payload.items())))
        self.assertEqual(review.generate(reordered), dict(RESULT, cached=True))
        self.model.assert_called_once()

    def test_day_without_news_accepts_only_market_observations(self):
        day = dict(self.payload, mode="day", days=self.payload["days"][:1], articles=[])
        for stages in ([ONE], [dict(ONE, refs=[]), dict(ONE, refs=[])], [dict(TWO, refs=[])]):
            self.model.return_value = dict(RESULT, stages=stages)
            with self.assertRaises(ValueError):
                review.generate(day)
        self.model.return_value = dict(RESULT, summary="当日走高。", stages=[dict(ONE, refs=[])])
        self.assertEqual(review.generate(day)["stages"], [dict(ONE, refs=[])])

    def test_invalid_dates_order_and_future_or_unknown_refs_rejected(self):
        # The second report was published after Friday's close. Only Monday
        # and later stages can cite it, even though the publication was Friday.
        invalid = [[TWO, ONE], [ONE, ONE], [dict(ONE, date="2026-03-07")],
                   [dict(ONE, date=[])], [dict(ONE, text="2026年3月9日的行情")]]
        invalid.extend([dict(ONE, refs=r)] for r in ([2], [3], [1, 1], [True], ["1"], [{}], None))
        for stages in invalid:
            with self.subTest(stages=stages), self.assertRaises(ValueError):
                self.model.return_value = dict(RESULT, stages=stages)
                review.generate(self.payload)
        self.assertFalse(self.path.exists())

    def test_malformed_or_incomplete_output_not_saved(self):
        for answer in ([], {}, dict(RESULT, stages=[]), dict(RESULT, stages=[None]), dict(RESULT, watch=" "),
                       dict(RESULT, caution="x" * 400), dict(RESULT, summary="正文[99]"),
                       dict(RESULT, summary="https://example.org"), dict(RESULT, summary="2027-01-01")):
            self.model.return_value = answer
            with self.assertRaises(ValueError):
                review.generate(self.payload)
        self.assertFalse(self.path.exists())

    def test_cache_key_separates_text_market_data_model_and_schema(self):
        self.assertFalse(review.generate(self.payload)["cached"])
        for change in (dict(symbol="OTHER.US"), dict(adjust="forward"), dict(stats=dict(change=1))):
            self.assertFalse(review.generate(dict(self.payload, **change))["cached"])
        self.payload["articles"][0]["body"] += "修订"
        self.assertFalse(review.generate(self.payload)["cached"])
        with patch.object(review.news_model, "MODEL", "fixture-two"):
            self.assertFalse(review.generate(self.payload)["cached"])
        with patch.object(review, "_VERSION", 999):
            self.assertFalse(review.generate(self.payload)["cached"])
        self.assertTrue(review.generate(self.payload)["cached"])

    def test_expired_corrupt_oversized_or_unwritable_cache_recovers(self):
        with patch.object(review, "_LIMIT", 1):
            review.generate(self.payload)
            review.generate(dict(self.payload, symbol="OTHER.US"))
            self.assertFalse(review.generate(self.payload)["cached"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE news_reviews SET body=?", (json.dumps(dict(RESULT, stages=[dict(ONE, refs=[2])])),))
        self.assertFalse(review.generate(self.payload)["cached"])
        self.now.return_value += review._TTL
        self.assertFalse(review.generate(self.payload)["cached"])
        with patch.object(review.news_feed, "_CACHE", self.path.parent):
            self.assertFalse(review.generate(self.payload)["cached"])

    def test_configuration_and_model_errors_propagate(self):
        with patch.object(review.news_model, "MODEL", ""), self.assertRaisesRegex(
                review.news_model.NewsModelError, "configuration"):
            review.generate(self.payload)
        self.model.assert_not_called()
        self.model.side_effect = review.news_model.NewsModelError("limited")
        with self.assertRaisesRegex(review.news_model.NewsModelError, "limited"):
            review.generate(self.payload)
        self.assertFalse(self.path.exists())

    def test_sparse_article_numbers_and_repeated_inline_citations_are_not_renumbered(self):
        self.payload["articles"][0]["n"]=5
        self.model.return_value = dict(RESULT, stages=[
            dict(ONE, text="报道[5]提及公司公告。", refs=[5]),
            dict(TWO, text="另有报道【2】。", refs=[2])])
        result=review.generate(self.payload)
        self.assertEqual(result["stages"][0]["text"], "报道提及公司公告。")
        self.assertEqual(result["stages"][1]["text"], "另有报道。")
        self.assertEqual(result["stages"][0]["refs"], [5])
        self.assertIn("5 从 "+FIRST, self.model.call_args.args[0])
        self.assertIn("2 从 "+LAST, self.model.call_args.args[0])
        self.assertTrue(review.generate(self.payload)["cached"])
        self.model.assert_called_once()

    def test_only_authenticated_publication_dates_and_repeated_references_are_allowed(self):
        payload=dict(self.payload, mode="day", days=self.payload["days"][1:], articles=self.payload["articles"][1:])
        def stages(**kw):
            return dict(RESULT, stages=[dict(TWO, **kw)])
        self.model.return_value=stages(text=FIRST+" 盘后发布，下一交易日有所反应。[2]", refs=[2])
        self.assertEqual(review.generate(payload)["stages"][0]["date"],LAST)
        for text, refs, code in (("未引用的 "+FIRST, [],"review_date"),
                                  ("2026年3月10日", [2],"review_date"),
                                  ("未知来源[3]", [2],"review_refs"),
                                  ("未在列表中【2】", [],"review_refs"),
                                  ("https://example.org", [2],"review_content")):
            self.model.return_value=stages(text=text, refs=refs)
            with self.subTest(text=text), self.assertRaisesRegex(review.ReviewError,code):
                review.generate(dict(payload, symbol="OTHER.US"))

    def test_a_single_session_can_reference_all_six_verified_sources(self):
        self.payload["articles"]=[dict(self.payload["articles"][0],n=n) for n in range(1,7)]
        self.model.return_value=dict(RESULT, stages=[dict(ONE,refs=list(range(1,7))),TWO])
        self.assertEqual(len(review.generate(self.payload)["stages"][0]["refs"]),6)
