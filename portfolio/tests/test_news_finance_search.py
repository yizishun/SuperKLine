"""Offline keyword search. No broker sessions, network calls or article caches."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import futu_client
import news_article
import news_auth
import news_finance_search as finance
from news_http import ArticleError

NOW = 1798000000
TITLE = "示例品牌发布联名新品"
BODY = "示例品牌对外披露首批联名产品的上市时间，后续安排尚未公布。"
TOKEN = "test-only-quote-grant"


def longbridge(**changes):
    return dict(dict(id="1234", title="<mark>示</mark><mark>例</mark>品牌发布联名新品",
                     description="合作消息", source_name="公开报刊", publish_at_timestamp=str(NOW)), **changes)


def futu(**changes):
    return dict(dict(news_id=1234, news_type="POST", title=TITLE, abstract="合作消息", source="公开报刊",
                     publish_time=NOW * 1000, content=f"<p>{BODY}</p>"), **changes)


class FinanceSearchTests(unittest.TestCase):
    def setUp(self):
        self.token = self.enterContext(patch.object(news_auth, "credential", return_value=TOKEN))
        self.invalidate = self.enterContext(patch.object(news_auth, "invalidate"))
        self.http = self.enterContext(patch.object(finance, "HTTPSConnection"))
        self.response = self.http.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.access = self.enterContext(patch.object(futu_client.login, "access", return_value=TOKEN))
        self.send = self.enterContext(patch.object(futu_client, "_send"))

    def reply(self, **data):
        self.response.read.return_value = json.dumps(dict(code=0, data=data)).encode()

    def test_literal_match_all_words_and_ascii_boundaries(self):
        row = dict(title="示 例品牌发布新品 ＡＩ芯片 1.6T", summary="联名合作 HBM4E chair")
        for query in ("示例 联名", "ai", "新品 1.6t", "AI芯片", "HBM4E"):
            self.assertTrue(finance.matches(query, row))
        for query in ("", "HBM4", "示例 续约", "106T", "品牌 1.6", "AI产品", "示例品牌联名"):
            self.assertFalse(finance.matches(query, row))
        self.assertFalse(finance.matches("AI", {"title": "chair"}))
        for query in (None, "x", "a"*33, "/private", "a\nb", "..", "https://example.org"):
            for provider in ("futu", "longbridge"):
                self.assertEqual(finance.search(provider, query, NOW), ("error", []))
        self.token.assert_not_called()
        self.access.assert_not_called()

    def test_futu_reuses_single_result_and_requires_exact_edition(self):
        item = futu(title="樣例 1.6T 组合")
        self.send.return_value = dict(ret_code=0, data=dict(items=[
            item, futu(news_id=2), futu(news_id=3, files=[{}]), futu(news_id=5, news_type="VIDEO"),
            futu(news_id=4, title="樣例 1.6T", publish_time=(NOW + 999)*1000)]))
        state, rows = finance.search("futu", "樣例 1.6T", NOW)
        self.assertEqual((state, len(rows)), ("ok", 1))
        row = dict(rows[0], _query="樣例 1.6T")
        self.assertEqual(row["id"], "futu:1234")
        self.assertNotIn(BODY, str({k: v for k, v in row.items() if not k.startswith("_")}))
        self.assertEqual(news_article.read(row), (BODY, "webapi.futunn.com"))
        item["content"] = "<p>替换后的正文。</p>"
        with self.assertRaises(ArticleError):
            news_article.read(row)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs["params"]["keyword"], "樣例 1.6T")
        self.token.assert_not_called()

    def test_longbridge_search_highlights_and_private_detail(self):
        self.reply(news_list=[longbridge(), longbridge(title="示例签约新品牌"),
                              longbridge(id="bad/path"), longbridge(publish_at_timestamp="now"), None])
        state, rows = finance.search("longbridge", "示例 联名", NOW)
        self.assertEqual((state, len(rows)), ("ok", 1))
        row = rows[0]
        self.assertEqual((row["id"], row["title"], row["time"]), ("longbridge:1234", TITLE, NOW))
        self.assertTrue(row["_lb_search"])
        request = self.http.return_value.request
        url = urlsplit(request.call_args.args[1])
        self.assertEqual(url.path, "/v1/search/news")
        self.assertEqual(parse_qs(url.query), {"k": ["示例 联名"]})
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer " + TOKEN)
        item = dict(id=1234, title=TITLE, published_at=str(NOW), body=BODY)
        self.reply(item=item)
        self.assertEqual(news_article.read(row), (BODY, "openapi.longbridge.com"))
        self.assertEqual(request.call_args.args, ("GET", "/v1/content/news/1234"))
        for change in (dict(id=1235), dict(title="其他文章"), dict(published_at=NOW-1),
                       dict(body=None), dict(body="合作消息"), dict(body=BODY + "…"), dict(body=BODY + "付费后查看")):
            self.reply(item=dict(item, **change))
            with self.assertRaises(ArticleError):
                news_article.read(row)
        self.access.assert_not_called()

    def test_failures_have_no_payload_and_no_credential_fallback(self):
        for status, state in ((401, "expired"), (403, "forbidden"), (429, "limited"), (503, "error")):
            self.send.side_effect = futu_client.FutuError(TOKEN, status)
            self.response.status = status
            for provider in ("futu", "longbridge"):
                self.assertEqual(finance.search(provider, "示例", NOW), (state, []))
        self.invalidate.assert_called_once_with("longbridge", TOKEN)
        self.response.status = 200
        self.reply(news_list=[longbridge(description=TOKEN)])
        self.assertEqual(finance.search("longbridge", "示例", NOW), ("error", []))
        self.token.return_value = ""
        self.assertEqual(finance.search("longbridge", "示例", NOW), ("missing", []))
