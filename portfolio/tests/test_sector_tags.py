"""Provider-shaped F10 fragments with synthetic concepts and issuer names."""

import asyncio
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import sector_tags as tags


def concept(name, reason):
    return (f'<tr><td class="gnName" clid="100">{name}</td><td>示例同行</td></tr>'
            f'<tr class="extend_content"><td><div>&nbsp;{reason}</div></td></tr>')


def source(req, timeout):
    code = req.full_url.split("/")[-2]
    if req.full_url.endswith("/field.html"):
        page = (f'<title>示例({code}) 行业对比_F10_同花顺</title>'
                '<p>三级行业分类：<span class="tip f14">电力设备 -- 电池 -- 锂电池 （共<strong>10</strong>家）</span></p>')
    else:
        page = (f'<title>示例({code}) 概念题材_F10_同花顺</title><table class="gnContent">' +
                concept("储能", "公司参与储能项目。") + "</table>")
    return io.BytesIO(page.encode("gb18030"))


class SectorTagsTest(unittest.TestCase):
    def setUp(self):
        tags._cache.clear()
        self.addCleanup(tags._cache.clear)

    def test_only_matched_explained_topics_without_index_or_location_tags(self):
        rows = "".join(concept(name, reason) for name, reason in [
            ("同花顺漂亮100", "股票名单"), ("中国AI 50", "名单"), ("沪深300", "名单"),
            ("示例概念", "公司自身"), ("上海自贸区", "区域分类"), ("区域合作", "公司注册地址在此地"),
            ("未披露", "--"), ("钠离子电池", "公司<b>生产</b>电池。"), ("钠离子电池", "另一段"),
            ("储能", "项目" * 100), ("股东持股", "增持")])
        rows += "".join(concept(f"设备{i}", "生产设备。") for i in range(8))
        page = '<table class="gnContent"><tr><td class="gnName">缺失解析</td></tr>' + rows + "</table>"
        values = tags._concepts(page, "示例")
        self.assertEqual([v["name"] for v in values], ["钠离子电池", "储能", "设备0", "设备1", "设备2", "设备3"])
        self.assertEqual(values[0]["reason"], "公司生产电池。")
        self.assertLessEqual(len(values[1]["reason"]), 72)
        self.assertTrue(values[1]["reason"].endswith("…"))

    def test_invalid_etf_and_wrong_issuer_are_not_accepted(self):
        wrong = '<title>示例(600001) 概念题材_F10_同花顺</title><table class="gnContent">'
        with patch.object(tags, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(wrong.encode("gb18030"))) as fetch:
            for s in ("510300.XSHG", "159915.XSHE", "000001.XSHG", None):
                self.assertFalse(asyncio.run(tags.fetch(s))["ok"])
            fetch.assert_not_called()
            self.assertFalse(asyncio.run(tags.fetch("600000.XSHG"))["ok"])
        with self.assertRaises(ValueError):
            tags._path('三级行业分类：<span>错误 -- 仅两级（共')

    def test_section_failures_and_cache_are_scoped_by_symbol(self):
        with patch.object(tags, "urlopen", side_effect=source) as fetch:
            first = asyncio.run(tags.fetch("600000.XSHG"))
            self.assertEqual(first["path"], ["电力设备", "电池", "锂电池"])
            self.assertEqual(first["concepts"], [dict(name="储能", reason="公司参与储能项目。")])
            self.assertEqual(asyncio.run(tags.fetch("600000.XSHG")), first)
            self.assertEqual(fetch.call_count, 2)

            def partial(req, timeout):
                if req.full_url.endswith("/concept.html"):
                    raise TimeoutError
                return source(req, timeout)

            fetch.side_effect = partial
            same = asyncio.run(tags.fetch("600000.XSHG", refresh=True))
            self.assertTrue(same["stale"])
            self.assertEqual(same["concepts"], first["concepts"])
            other = asyncio.run(tags.fetch("000001.XSHE"))
            self.assertTrue(other["ok"])
            self.assertFalse(other["stale"])
            self.assertEqual(other["concepts"], [])
            self.assertEqual(other["path"], first["path"])
