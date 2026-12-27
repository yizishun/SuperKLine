"""Offline checks for Tencent's public, complete financing table template."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_tencent as reader

BASE = "https://gu.qq.com/resources/shy/news/detail-v2/index.html"
ARTICLE = "nesSN20260105094316abcdef12"
URL = f"{BASE}#/index?id={ARTICLE}&s=b"
TITLE = "示例科技1月4日被融资净卖出100万元"


def page():
    return dict(title=TITLE,
                paragraphs=["1月4日，示例科技被融资净卖出100万元。", "当天净卖出额排名第20。",
                            "（股市有风险，请谨慎决策。）"],
                rows=[["1月4日融资净卖出前10个股"], ["股票简称", "融资净卖出金额"],
                      *[[f"NO.{rank} 公司{rank}", f"{11-rank}.25亿"] for rank in range(1, 11)]])


class TencentTests(unittest.TestCase):
    def setUp(self):
        self.run_swift = self.enterContext(patch.object(reader.subprocess, "run"))

    def render(self, item):
        self.run_swift.return_value = subprocess.CompletedProcess([], 0, json.dumps(item).encode())

    def test_only_validated_id_crosses_boundary_and_all_rows_come_back(self):
        self.render(page())
        tracked = URL.replace("#", "?futusource=news_search_searchnews&src=39#")
        for url in (URL, tracked, tracked.replace("#/index", "#/")):
            lines = reader.read(url, TITLE).splitlines()
            self.assertEqual(len(lines), 15)
            self.assertEqual(lines[2:5], ["1月4日融资净卖出前10个股", "股票简称\t融资净卖出金额",
                                          "NO.1 公司1\t10.25亿"])
            self.assertEqual(lines[-2:], ["NO.10 公司10\t1.25亿", page()["paragraphs"][-1]])
            args, opts = self.run_swift.call_args
            self.assertEqual(args[0], ["/usr/bin/swift", str(reader._READER), ARTICLE])
            self.assertEqual(opts["env"], {"PATH": "/usr/bin:/bin"})
            self.assertEqual(opts["stderr"], subprocess.DEVNULL)
            self.assertLess(opts["timeout"], 40)

    def test_reject_untrusted_host_path_fragment_or_unrelated_report_before_render(self):
        for url in (None, URL.replace("https:", "http:"), URL.replace("gu.qq.com", "gu.qq.com.example.org"),
                    URL.replace("gu.qq.com", "gu.qq.com@localhost"), URL.replace("/shy", "/.."),
                    URL.replace("#", "?extra#"), URL.replace(ARTICLE, ARTICLE + "%0a"),
                    URL + "&other=1", URL + "\n", URL.replace("#/index", "#/link")):
            with self.subTest(url=url), self.assertRaises(reader.ArticleError):
                reader.read(url, TITLE)
        with self.assertRaises(reader.ArticleError):
            reader.read(URL, "其他消息")
        self.run_swift.assert_not_called()

    def test_reject_mismatched_incomplete_and_restricted_content(self):
        for key, index, value, error in (
                ("rows", 0, ["1月3日融资净卖出前10个股"], "incomplete"),
                ("rows", 1, ["股票简称", "融资净买入金额"], "incomplete"),
                ("rows", 2, ["股票", ""], "incomplete"),
                ("rows", 3, ["NO.1 股票", "200万"], "incomplete"),
                ("rows", 4, ["", "200万"], "incomplete"),
                ("rows", 5, [None, "200万"], "incomplete"),
                ("paragraphs", 0, "登录后查看", "restricted"),
                ("paragraphs", 1, "继续阅读", "incomplete"),
                ("paragraphs", 2, "未结束", "incomplete")):
            item = page()
            item[key][index] = value
            self.render(item)
            with self.subTest(value=value), self.assertRaises(reader.ArticleError) as failure:
                reader.read(URL, TITLE)
            self.assertEqual(failure.exception.code, error)
        for item in (None, {}, dict(page(), title=TITLE + "更正"), dict(page(), rows=page()["rows"][:-1])):
            self.render(item)
            with self.assertRaises(reader.ArticleError):
                reader.read(URL, TITLE)

    def test_runtime_and_transport_errors_never_fall_back_to_a_partial_result(self):
        for data in (b"{", b"\xff", b"0" * 33_000):
            self.run_swift.return_value = subprocess.CompletedProcess([], 0, data)
            with self.assertRaises(reader.ArticleError):
                reader.read(URL, TITLE)
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired("swift", 34),
                        subprocess.CalledProcessError(1, "swift")):
            self.run_swift.side_effect = failure
            with self.assertRaises(reader.ArticleError):
                reader.read(URL, TITLE)

    def test_renderer_timeouts_have_an_explicit_public_code(self):
        for failure in (subprocess.TimeoutExpired("swift", 39),subprocess.CalledProcessError(124,"swift")):
            self.run_swift.side_effect = failure
            with self.assertRaises(reader.ArticleError) as error:
                reader.read(URL, TITLE)
            self.assertEqual(error.exception.code, "timeout")
