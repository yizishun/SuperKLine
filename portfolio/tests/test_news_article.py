"""The model should only see the content of the selected public article."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_article as reader

LB = dict(provider="longbridge", id="longbridge:123", title="示例公司公告", summary="新闻摘要",
          url="https://longbridge.com/news/123")
URL = "https://longbridge.com/zh-CN/news/123.md"
PAGE = f"""---
title: "示例公司公告"
type: "News"
url: "{URL}"
description: "不属于正文的来源摘要"
---

# 示例公司公告

## 财务变化

公司公布[季度报告](https://example.org/report?q=secret)，费用较去年有所增加。
第二段披露了增加的具体原因。

## 其他事项

末段说明会计准则变化，前后不可直接比较。

### 相关股票

- [其他个股](https://example.org/other)

## 相关资讯与研究

- [其他新闻](https://example.org/not-selected)

---
> **免责声明:** 仅供参考。
"""


class ArticleTests(unittest.TestCase):
    def setUp(self):
        self.download = self.enterContext(patch.object(reader.news_http, "download", return_value=(URL, PAGE)))

    def test_longbridge_reads_markdown_end_to_end_without_links_or_related_stories(self):
        text, host = reader.read(LB)
        self.download.assert_called_once_with(URL)
        self.assertEqual(host, "longbridge.com")
        self.assertIn("公司公布季度报告", text)
        self.assertTrue(text.endswith("前后不可直接比较。"))
        for noise in ("摘要", "免责声明", "相关股票", "其他新闻", "https", "secret"):
            self.assertNotIn(noise, text)

    def test_preview_wrong_document_or_incomplete_response_rejected(self):
        for url, page, error in (
            (URL + "9", PAGE, "mismatch"),
            (URL, PAGE.replace("123", "456"), "mismatch"),
            (URL, PAGE.partition("## 其他事项")[0], "incomplete"),
            (URL, PAGE.replace("第二段", "登录后阅读第二段"), "restricted"),
            (URL, PAGE.replace("第二段", "查看全文第二段"), "incomplete"),
            (URL, "<html>Sign in</html>", "incomplete"),
            (URL, PAGE.replace("第二段", "y" * 100000), "too_long"),
        ):
            self.download.return_value = (url, page)
            with self.assertRaises(reader.ArticleError) as rejected:
                reader.read(LB)
            self.assertEqual(rejected.exception.code, error)

    def test_finnhub_uses_real_publisher_and_never_falls_back_to_summary(self):
        article = dict(LB, provider="finnhub", id="finnhub:1", url="https://finnhub.io/api/news?id=example")
        body = "Reports from the company show rising sales. " * 8 + "The final paragraph."
        self.download.return_value = ("https://news.example.org/entry", f"<article><h1>示例公司公告</h1><p>{body}</p></article>")
        text, host = reader.read(article)
        self.download.assert_called_once_with(article["url"])
        self.assertEqual(host, "news.example.org")
        self.assertTrue(text.endswith("The final paragraph."))
        self.download.reset_mock()
        for invalid in (dict(article, url=""), dict(LB, id="longbridge:abc")):
            with self.assertRaises(reader.ArticleError):
                reader.read(invalid)
        self.download.assert_not_called()
