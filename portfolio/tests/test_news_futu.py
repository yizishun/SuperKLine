"""Offline mainland news tests. Use no real keys, browser state, articles or model."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import futu_client as client
import news_analysis as ai
import news_article
import news_feed
import news_futu
import news_tencent

SYMBOL = "001234.XSHE"
NOW = 1798000000
NAME = "示例股份"
START = "示例股份发布生产计划，项目尚未投产。"
END = "最后一段，项目仍需取得有关部门的批准。"
ARTICLE = f"<p>{START}</p><p>{END}</p>"
BASE = "https://gu.qq.com/resources/shy/news/detail-v2/index.html#/index?id=nesSN20260105094316"
DETAIL = dict(n=1, title="", summary="披露计划", category="项目", importance="medium", points=["需审批"],
              reason="涉及项目", impact="未投产", watch="后续公告")


def raw(**kwargs):
    return dict(dict(news_id="123456", news_type="POST", content=ARTICLE, abstract="计划摘要",
                     title=NAME + "更新项目情况", source="示例报", publish_time=NOW * 1000,
                     url="https://news.futunn.com/post/123456"), **kwargs)


class FutuNewsTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.cache = Path(directory) / "cache.sqlite"
        self.enterContext(patch.object(news_feed, "_CACHE", self.cache))
        self.enterContext(patch.object(news_feed.time, "time", return_value=NOW))
        self.enterContext(patch.object(ai.news_model, "MODEL", "test-model"))
        self.lb = self.enterContext(patch.object(news_feed.news_auth, "credential", return_value=""))
        self.generate = self.enterContext(patch.object(ai.news_model, "complete", return_value={"items":[DETAIL]}))
        self.access = self.enterContext(patch.object(client.login, "access", return_value="fixture-read-only"))
        self.request = self.enterContext(patch.object(client, "_send", side_effect=self.reply))
        self.qq = self.enterContext(patch.object(news_tencent, "read"))
        self.enterContext(patch.object(client, "_CACHE", client._CACHE.copy()))
        self.stocks = [dict(code="HK.01234", sec_type="STOCK", sc_name="另一家公司"),
                       dict(code="SZ.001234", sec_type="STOCK", sc_name=NAME)]
        self.rows = [raw()]

    def reply(self, path, *, params, headers):
        self.assertEqual(headers, {"Authorization": "Bearer fixture-read-only"})
        if path == "/api/v1.0/quote/search-quote":
            self.assertEqual(params["keyword"], "001234")
            items = self.stocks
        else:
            self.assertEqual(path, "/api/v1.0/news/search")
            self.assertEqual(params, dict(keyword=NAME, news_type="POST", sort_type="TIME", lang="zh-CN", page_size=50))
            items = self.rows
        return dict(ret_code=0, data=dict(items=items))

    def feed(self):
        return ai.feed(SYMBOL, refresh=True)

    def test_only_qualified_shanghai_shenzhen_stocks_with_matching_issuer(self):
        for symbol in ("001234.XSHE", "300000.SZ", "688000.SH", "600000.XSHG"):
            self.assertIn("futu", news_feed._providers(news_feed._listing(symbol)))
        for symbol in ("510300.SH", "159000.XSHE", "000001.XSHG", "600000.SZ", "TEST.US", "00700.HK"):
            self.assertNotIn("futu", news_feed._providers(news_feed._listing(symbol)))
        self.stocks[-1]["sec_type"] = "ETF"
        result = self.feed()
        self.assertEqual(result["sources"][1]["state"], "error")
        self.assertEqual(len(self.request.call_args_list), 1)
        self.lb.assert_called_once_with("longbridge")
        for name in ("", None, "x\n", "a/b", "http://example.org"):
            with self.assertRaises(client.FutuError):
                client.news_search(name)

    def test_distinct_tencent_fragments_and_flash_urls_and_relevance(self):
        self.rows = [raw(source_url=BASE+"abcdef12&s=b"),
                     raw(news_id=2, source_url=BASE+"abcdef13&s=b", title=NAME+"发布新消息"),
                     raw(news_id=3, news_type="FLASH", title=NAME+"交易异动", source_url="https://news.futunn.com/main/live"),
                     raw(news_id=4, news_type="FLASH", title=NAME+"发布工作报告", source_url="https://news.futunn.com/main/live"),
                     raw(news_id=5, title="南向资金净卖出"+NAME), raw(news_id=6, title="另一家企业发布公告"),
                     raw(news_id=7, news_type="NOTICE"),raw(news_id=8, files=[{"url": "example"}]),
                     raw(news_id=9, news_type="REPORT", title=NAME+"产能分析")]
        result = self.feed()
        self.assertEqual(result["sources"][1]["count"], 5)
        items = result["items"]
        self.assertEqual(len(items), 5)
        self.assertEqual(items[2]["url"], "https://news.futunn.com/flash/3")
        self.assertEqual(items[4]["url"], "https://news.futunn.com/post/9")
        self.assertIn("研报资讯", items[4]["publisher"])
        self.assertEqual(items[0]["time"], NOW)
        self.assertNotIn("_issuer", str(items))
        self.assertNotIn("_revision", str(items))
        self.assertNotIn(END, str(result))
        self.assertNotIn(END.encode(), self.cache.read_bytes())
        self.generate.assert_not_called()
        self.qq.assert_not_called()

    def test_requery_and_send_only_checked_text_with_all_paragraphs_and_table(self):
        self.rows = [raw(content=f"<p>{START}</p><table><tr><td>数量</td><td>18</td></tr></table>"
                                 f'<p><a href="https://example.org">公开资料</a>{END}</p>')]
        item = self.feed()["items"][0]
        self.assertEqual(self.request.call_count, 2)
        ref = item["ref"]
        result = ai.analyze(SYMBOL, "detail", [ref])
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.request.call_count, 3)
        text = json.loads(self.generate.call_args.args[1])["articles"][0]["body"]
        self.assertEqual(text, START+"\n数量\t18\n公开资料"+END)
        self.assertEqual(result["results"][ref]["bodyChars"], len(text))
        self.assertEqual(result["results"][ref]["host"], "webapi.futunn.com")
        self.assertTrue(ai.analyze(SYMBOL, "detail", [ref])["ok"])
        self.assertEqual(self.request.call_count, 3)
        self.generate.assert_called_once()
        self.assertNotIn(END.encode(), self.cache.read_bytes())

    def test_replaced_edition_never_analyzed_and_cache_key_changes_with_body(self):
        ref = self.feed()["items"][0]["ref"]
        for rows in ([], [raw(news_id=54321)], [raw(title="更正")], [raw(publish_time=(NOW-1)*1000)],
                     [raw(),raw()], [raw(content=ARTICLE.replace(END, "更新后的结论已变更。"))]):
            self.rows = rows
            self.assertFalse(ai.analyze(SYMBOL, "detail", [ref])["ok"])
        self.assertNotEqual(self.feed()["items"][0]["ref"], ref)
        self.generate.assert_not_called()

    def test_reject_partial_restricted_and_summary_only_content(self):
        for value in ("",None, "<p>"+START, ARTICLE[:-2], "<p>计划摘要</p>", "<p>登录后阅读"+END+"</p>",
                      ARTICLE+"<p>…</p>", ARTICLE+"<p>继续阅读</p>", ARTICLE+"<p hidden>不可见</p>",
                      ARTICLE+"<script>untrusted()</script>", "<img src='https://example.org/photo'>",
                      "<p>"+"字"*33000+"</p>"):
            with self.subTest(value=str(value)[:15]):
                self.rows = [raw(content=value)]
                ref = self.feed()["items"][0]["ref"]
                self.assertFalse(ai.analyze(SYMBOL, "detail", [ref])["ok"])
        self.generate.assert_not_called()

    def test_flash_must_have_its_own_body_even_when_abstract_is_identical(self):
        for content, expected in (("",False), ("<p>"+START+END+"</p>",True)):
            self.rows = [raw(news_type="FLASH", abstract=START+END, content=content)]
            item = self.feed()["items"][0]
            if expected:
                self.assertFalse(item["summary"])
            self.assertEqual(ai.analyze(SYMBOL,"detail",[item["ref"]])["ok"],expected)
        self.generate.assert_called_once()

    def test_margin_read_requires_both_checked_sources_and_correct_order(self):
        self.rows = [raw(source_url=BASE+"abcdef12&s=b",title=NAME+"1月4日被融资净卖出100万元")]
        self.feed()
        article = news_feed.cached_articles(SYMBOL)[0]
        self.qq.return_value = END+"\n排名\n"+START
        with self.assertRaises(news_article.ArticleError):
            news_article.read(article)
        self.qq.return_value = START+"\n排名\t融资金额\n"+END
        self.assertEqual(news_article.read(article), (self.qq.return_value,"gu.qq.com"))

    def test_provider_failure_keeps_cache_and_rejects_analysis(self):
        item = self.feed()["items"][0]
        for status, state, reason in ((429,"limited","article_limited"),(403,"forbidden","restricted"),
                                      (401,"expired","futu_login"),(502,"error","article_unavailable")):
            self.request.side_effect = client.FutuError("private diagnostic",status)
            result = self.feed()
            self.assertEqual(result["sources"][1]["state"],state)
            self.assertTrue(result["sources"][1]["stale"])
            self.assertNotIn("diagnostic",str(result))
            self.assertEqual(ai.analyze(SYMBOL,"detail",[item["ref"]])["error"],reason)
        self.generate.assert_not_called()
