"""Local-only issuer matching against synthetic F10 responses."""

import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import chain_directory as directory


FULL = "示例科技(上海)股份有限公司"


def issuer(code, full=FULL, products="印制电路板、无源光器件", **overrides):
    row = dict(SECUCODE=code, SECURITY_NAME_ABBR="示例科技", ORG_NAME=full,
               TRADE_MARKET="上交所主板" if code.endswith(".SH") else "深交所主板",
               SECURITY_TYPE="A股", LISTING_STATE="0", LISTING_DATE="2020-01-01 00:00:00",
               PRODUCT_NAME=products)
    return {**row, **overrides}


def response(rows):
    return dict(result=dict(count=len(rows), pages=1, data=rows))


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        directory._cache.clear()
        self.addCleanup(directory._cache.clear)

    def test_only_literal_names_no_aliases_groups_subsidiaries_or_placeholders(self):
        names = [FULL, "示例科技", "示例科技（上海）股份有限公司", "示例集团股份有限公司", " " + FULL,
                 FULL + "及其子公司", FULL + "北京分公司", FULL + "、其他股份有限公司", "客户一",
                 "供应商A有限公司", "第一名股份有限公司", "A股份有限公司", "某某股份有限公司", None]
        with patch.object(directory.company, "_read", return_value=response([issuer("600001.SH")])):
            self.assertEqual(asyncio.run(directory.resolve(names)),
                             {FULL: dict(symbol="600001.XSHG", name="示例科技", fullName=FULL)})
        with patch.object(directory, "_fetch") as fetch:
            self.assertEqual(asyncio.run(directory.resolve(names[-6:], refresh=True)), {})
            fetch.assert_not_called()

    def test_ambiguous_inactive_unlisted_and_out_of_scope_issuers_are_rejected(self):
        rows = [
            issuer("000001.SZ"), issuer("000002.SZ"),
            issuer("000003.SZ", "另一个示例有限公司", LISTING_STATE="1"),
            issuer("000004.SZ", "还未上市示例有限公司", LISTING_DATE="2999-01-01"),
            issuer("000005.SZ", "错误市场示例有限公司", TRADE_MARKET="上交所主板"),
            issuer("000006.SZ", "错误类别示例有限公司", SECURITY_TYPE="B股"),
            issuer("920001.BJ", "其他交易所示例有限公司", TRADE_MARKET="北京证券交易所"),
        ]
        with patch.object(directory.company, "_read", return_value=response(rows)):
            self.assertEqual(asyncio.run(directory.resolve([r["ORG_NAME"] for r in rows])), {})

    def test_star_market_depositary_receipts_must_match_the_security_type(self):
        rows = [issuer("689001.SH", SECURITY_TYPE="中国存托凭证"),
                issuer("689002.SH", "不匹配示例股份有限公司", SECURITY_TYPE="A股")]
        with patch.object(directory.company, "_read", return_value=response(rows)):
            hits = asyncio.run(directory.resolve([r["ORG_NAME"] for r in rows]))
            self.assertEqual([r["symbol"] for r in hits.values()], ["689001.XSHG"])

    def test_fixed_page_requests_do_not_transmit_searches_and_share_one_download(self):
        private = "绝不发送该输入股份有限公司"
        pages = [dict(result=dict(count=2, pages=2, data=[r])) for r in
                 (issuer("000001.SZ"), issuer("600001.SH", "本地匹配测试股份公司"))]

        async def run():
            return await asyncio.gather(directory.resolve([private, FULL]), directory.related("无源光器件"))

        with patch.object(directory, "_SIZE", 1), patch.object(directory.company, "_read", side_effect=pages) as get:
            matches, products = asyncio.run(run())
            self.assertEqual(set(matches), {FULL})
            self.assertEqual(len(products), 2)
            self.assertEqual(asyncio.run(directory.resolve(FULL)), matches)
            self.assertEqual(get.call_count, 2)
            for page, call in enumerate(get.call_args_list, start=1):
                query = parse_qs(urlparse(call.args[0]).query)
                self.assertEqual(query["filter"], ['(SECURITY_TYPE_CODE in ("058001001","058001008"))(LISTING_STATE="0")'])
                self.assertEqual(query["pageNumber"], [str(page)])
                for term in (private, FULL, "无源光器件"):
                    self.assertNotIn(term, str(query))

    def test_exact_products_win_real_terms_are_returned_and_results_are_limited(self):
        terms = ["激光器件", "无源光器件", "上游光器件", "光器件及零部件", "光器件、光器件",
                 "有源光器件", "光通信器件", "光器件", "光器件", "光器件", "无源光器件"]
        rows = [issuer(f"{i:06d}.SZ", f"示例科技第{i}家股份有限公司", term)
                for i, term in enumerate(terms, 1)]
        with patch.object(directory.company, "_read", return_value=response(rows)):
            hits = asyncio.run(directory.related("光器件", exclude="000008.XSHE"))
        self.assertEqual(len(hits), 6)
        self.assertEqual(len({h["symbol"] for h in hits}), 6)
        self.assertEqual([h["product"] for h in hits[:3]], ["光器件"] * 3)
        self.assertNotIn("000008.XSHE", [h["symbol"] for h in hits])
        for hit in hits:
            self.assertIn(hit["product"], ("光器件", "有源光器件", "无源光器件", "光通信器件"))
            self.assertIn(hit["product"], terms[int(hit["symbol"][:6]) - 1].split("、"))

    def test_restricted_variants_and_broad_queries(self):
        terms = "锂电池隔膜、电子精密结构件、锂离子电池正极材料、集成电路、印制电路板、电解液添加剂"
        with patch.object(directory.company, "_read", return_value=response([issuer("300001.SZ", products=terms)])):
            for query, term in zip(["隔膜", "结构件", "正极材料", "集成电路芯片", "PCB"], terms.split("、")):
                self.assertEqual(asyncio.run(directory.related(query))[0]["product"], term)
            self.assertEqual(asyncio.run(directory.related("电解液")), [])
        with patch.object(directory, "_directory") as load:
            for query in ("产品", "原材料", "上游光器件", "下游客户", "云服务厂商", "正极材料、隔膜", None):
                self.assertEqual(asyncio.run(directory.related(query)), [])
            load.assert_not_called()

    def test_incomplete_responses_and_timeouts_do_not_produce_links(self):
        bad = response([issuer("600001.SH")])
        bad["result"]["count"] = 2
        with patch.object(directory.company, "_read", side_effect=[bad, TimeoutError, TimeoutError, {"result": None}]):
            self.assertEqual(asyncio.run(directory.resolve([FULL])), {})
            self.assertIsNone(asyncio.run(directory.related("PCB")))
            self.assertEqual(asyncio.run(directory.resolve([FULL])), {})

    def test_transient_timeout_retries_only_that_page(self):
        doc = response([issuer("600001.SH", products="印制电路板")])
        with patch.object(directory.company, "_read", side_effect=[TimeoutError, doc]) as read:
            self.assertEqual(asyncio.run(directory.related("PCB"))[0]["symbol"], "600001.XSHG")
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args_list[0], read.call_args_list[1])
