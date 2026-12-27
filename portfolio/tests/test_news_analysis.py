"""On-demand analysis contracts. Never read a real news snapshot or call a model."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_analysis as ai
import news_article
import news_feed
import news_model

NOW = 1798000000
SYMBOL = "TEST.US"
BRIEF = dict(title="业绩公布", summary="公司公布季度业绩。", category="业绩", importance="medium")
BODY = "正文开头" + "具体业务信息" * 1000 + "正文结尾及限制条件"
DETAIL = dict(**BRIEF, points=["公司发布报告。"], reason="直接涉及公司。", impact="缺少利润数据。", watch="核对季报。")


def reply(*notes):
    return {"items": [dict(n=i, **note) for i, note in enumerate(notes, 1)]}


class NewsAnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(news_feed, "_CACHE", Path(directory) / "news.sqlite"))
        self.enterContext(patch.object(news_model, "MODEL", "fixture-one"))
        self.now = self.enterContext(patch.object(ai.time, "time", return_value=NOW))
        self.enterContext(patch.object(news_feed.news_auth, "credential", return_value="fake-token"))
        self.fetch = self.enterContext(patch.object(news_feed, "_read", side_effect=AssertionError("unexpected fetch")))
        self.run = self.enterContext(patch.object(news_model, "complete", return_value=reply(BRIEF)))
        self.read = self.enterContext(patch.object(news_article, "read", return_value=(BODY, "news.example.org")))
        self.first = dict(id="longbridge:1", provider="longbridge", title="一季度业绩出炉", summary="公司披露季报。",
                          time=NOW - 600, url="https://example.org/sensitive-query", publisher="Example")
        self.second = dict(self.first, id="finnhub:2", title="Quarterly report released", provider="finnhub",
                           summary="Report available at https://example.org/private", time=NOW - 500)
        self.snapshot()
        self.ref = ai._ref(SYMBOL, self.first)
        self.other = ai._ref(SYMBOL, self.second)

    def snapshot(self):
        for row in (self.first, self.second):
            news_feed._cache(row["provider"], SYMBOL, int(ai.time.time()), [row])

    def test_reading_feed_never_calls_model_and_no_opt_in_hides_it(self):
        self.assertEqual(ai.feed(SYMBOL)["items"][0]["ref"], self.other)
        with patch.object(news_model, "MODEL", ""):
            data = ai.feed(SYMBOL)
            self.assertEqual(data["model"], "")
            self.assertNotIn("ref", data["items"][0])
            self.assertEqual(ai.analyze(SYMBOL, "brief", [self.ref])["error"], "configuration")
        self.run.assert_not_called()

    def test_only_public_fields_and_numbered_results_reordered_correctly(self):
        self.run.return_value = {"items": [dict(n=2, **BRIEF, internal="hidden"), dict(n=1, **BRIEF, internal="hidden")]}
        result = ai.analyze(SYMBOL, "brief", [self.ref, self.other])
        self.assertEqual(result["results"][self.other], BRIEF)
        self.assertEqual(result["results"][self.ref], {**BRIEF, "title": ""})
        prompt = self.run.call_args.args[1]
        payload = json.loads(prompt)
        self.assertEqual(set(payload), {"symbol", "articles"})
        for index, row in enumerate(payload["articles"], 1):
            self.assertEqual(set(row), {"n", "published", "title", "summary"})
            self.assertEqual(row["n"], index)
        for secret in (self.ref, "sensitive-query", "example.org", "fake-token", "hidden"):
            self.assertNotIn(secret, prompt)
        # Loading again uses the same cached notes for grouped secondary reports.
        self.first["url"] = self.second["url"]
        self.snapshot()
        group = ai.feed(SYMBOL)["items"][0]
        self.assertEqual(group["ai"], BRIEF)
        self.assertEqual(group["related"][0]["ai"]["title"], "")
        self.run.assert_called_once()
        self.read.assert_not_called()

    def test_cached_notes_are_upgraded_once_and_never_downgraded(self):
        self.assertTrue(ai.analyze(SYMBOL, "brief", [self.other])["ok"])
        self.assertTrue(ai.analyze(SYMBOL, "brief", [self.other, self.ref])["ok"])
        self.assertEqual(len(json.loads(self.run.call_args.args[1])["articles"]), 1)
        self.run.return_value = reply(dict(DETAIL, host="forged.invalid", bodyChars=123))
        expected = dict(DETAIL, bodyChars=len(BODY), host="news.example.org")
        for mode in ("detail", "detail", "brief"):
            self.assertEqual(ai.analyze(SYMBOL, mode, [self.other])["results"][self.other], expected)
        self.assertEqual(self.run.call_count, 3)
        self.assertEqual(ai.feed(SYMBOL)["items"][0]["ai"], expected)
        self.read.assert_called_once_with(self.second)
        message = json.loads(self.run.call_args.args[1])["articles"][0]
        self.assertNotIn("summary", message)
        self.assertEqual(message["body"], BODY)
        self.assertNotIn(BODY.encode(), news_feed._CACHE.read_bytes())
        with patch.object(news_model, "MODEL", "fixture-two"):
            self.assertNotIn("ai", ai.feed(SYMBOL)["items"][0])

    def test_wrong_symbol_stale_revised_or_untrusted_selection_not_sent(self):
        for mode, refs in (("custom", [self.ref]), ("brief", [{}]), ("brief", None), ("detail", []),
                           ("brief", [self.ref]*2), ("brief", [f"{n:064x}" for n in range(11)]),
                           ("detail", [self.ref, self.other]), ("brief", ["arbitrary text"])):
            self.assertEqual(ai.analyze(SYMBOL, mode, refs)["error"], "invalid")
        self.assertEqual(ai.analyze("OTHER.US", "brief", [self.ref])["error"], "stale")
        self.first["summary"] = "更正公告"
        self.snapshot()
        self.assertEqual(ai.analyze(SYMBOL, "brief", [self.ref, self.other])["error"], "stale")
        self.now.return_value += 86400
        self.assertEqual(ai.analyze(SYMBOL, "detail", [self.other])["error"], "stale")
        self.run.assert_not_called()

    def test_bad_model_output_not_cached_or_relayed(self):
        for invalid in (reply(), reply(BRIEF), reply(dict(DETAIL, importance="buy")), reply(dict(DETAIL, watch=1)),
                        reply(dict(DETAIL, category="x"*512)), {"items": [dict(DETAIL, n=True)]}):
            self.run.return_value = invalid
            self.assertEqual(ai.analyze(SYMBOL, "detail", [self.ref]), dict(ok=False, error="invalid"))
        self.run.return_value = {"items": [dict(BRIEF, n=1)]*2}
        self.assertEqual(ai.analyze(SYMBOL, "brief", [self.ref, self.other])["error"], "invalid")
        self.assertFalse(any("ai" in a for a in ai.feed(SYMBOL)["items"]))
        self.run.side_effect = news_model.NewsModelError("limited")
        self.assertEqual(ai.analyze(SYMBOL, "brief", [self.ref]), dict(ok=False, error="limited"))

    def test_old_summary_analysis_becomes_brief_and_article_errors_do_not_reach_the_model(self):
        old_ref = ai._ref(SYMBOL, self.second, version=2)
        legacy = {key: value for key, value in DETAIL.items() if key != "points"}
        ai._cache([old_ref], save={old_ref: legacy})
        self.assertEqual(ai.feed(SYMBOL)["items"][0]["ai"], BRIEF)
        for code in ("restricted", "incomplete", "too_long", "article_limited", "mismatch", "article_unavailable"):
            self.read.side_effect = news_article.ArticleError(code)
            self.assertEqual(ai.analyze(SYMBOL, "detail", [self.other]), dict(ok=False, error=code))
        self.assertEqual(ai.feed(SYMBOL)["items"][0]["ai"], BRIEF)
        self.run.assert_not_called()
        self.read.side_effect = None
        self.run.return_value = reply(DETAIL)
        self.assertEqual(ai.analyze(SYMBOL, "detail", [self.other])["results"][self.other]["bodyChars"], len(BODY))
        self.second["url"] = "https://example.org/new-edition"
        self.snapshot()
        self.assertEqual(ai.analyze(SYMBOL, "detail", [self.other])["error"], "stale")
        self.assertNotIn("impact", ai.feed(SYMBOL)["items"][0]["ai"])

    def test_bounded_cache_expiry_and_busy_guard(self):
        with ai._BUSY:
            self.assertEqual(ai.analyze(SYMBOL, "brief", [self.ref])["error"], "busy")
            self.run.assert_not_called()
        with patch.object(ai, "_LIMIT", 1):
            ai.analyze(SYMBOL, "brief", [self.ref])
            ai.analyze(SYMBOL, "brief", [self.other])
        self.assertEqual(list(ai._cache([self.ref, self.other])), [self.other])
        self.now.return_value += ai._TTL
        self.snapshot()
        self.assertFalse(ai._cache([self.other]))
