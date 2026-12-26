"""Issuer-scoped joins and separation of evidence, disclosures and product matches."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import industry_chain as chain

A, B = "600000.XSHG", "000001.XSHE"


class ChainTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def stub(module, name, result):
            mock = patch.object(module, name, return_value=result)
            self.addCleanup(mock.stop)
            return mock.start()

        self.profile = stub(chain.company, "fetch", dict(ok=True, symbol=A, profile={
            "shortName": "甲", "products": "电池、电解液"}, business={"groups": {"product": {
                "date": "2026-06-30", "rows": [dict(name="电池", amount=1), dict(name="其他业务", amount=1)]
            }}}))
        self.row = dict(name="第一名", amount=10, share=20, anonymous=True)
        self.records = dict(ok=True, symbol=A, date="2025-12-31", reportUrl="annual",
                            suppliers=dict(rows=[self.row], share=20, complete=True),
                            customers=dict(rows=[dict(self.row, share=11)], share=11, complete=True),
                            products=dict(date="2026-06-30", up=[dict(name="锂", evidence="原料为锂")], down=[]))
        self.fetch = stub(chain.counterparties, "fetch", self.records)
        self.report = stub(chain.counterparties, "report", {"reportUrl": "interim"})
        self.resolve = stub(chain.chain_directory, "resolve", {})
        self.related = stub(chain.chain_directory, "related", [])

    async def test_separate_periods_and_aliases_never_resolved(self):
        result = await chain.fetch(A, refresh=True)
        self.profile.assert_awaited_once_with(A, refresh=True, page="chain")
        self.fetch.assert_awaited_once_with(A, refresh=True)
        self.report.assert_awaited_once_with(A, "2026-06-30", refresh=True)
        self.resolve.assert_not_awaited()
        self.assertTrue(result["ok"])
        self.assertEqual(result["offerings"], ["电池"])
        self.assertEqual(result["productDate"], "2026-06-30")
        self.assertEqual(result["products"]["reportUrl"], "interim")
        self.assertEqual(result["parties"]["reportUrl"], "annual")
        self.assertEqual(result["parties"]["customers"]["rows"][0]["share"], 11)
        self.assertEqual(result["parties"]["suppliers"]["rows"][0]["share"], 20)
        self.assertNotIn("listing", self.row)
        self.assertNotIn("reportUrl", self.records["products"])
        self.assertNotIn("products", result["parties"])

    async def test_only_full_name_of_different_issuer_allows_expansion(self):
        self.records["products"]["date"] = self.records["date"]
        names = ["乙股份有限公司", "甲股份有限公司", "丙股份有限公司"]
        listing = dict(symbol=B, fullName=names[0], name="乙")
        self.resolve.return_value = {names[0]: listing, names[1]: dict(symbol=A, fullName=names[1]),
                                     names[2]: dict(symbol=B, fullName="丙集团股份有限公司")}
        self.records["suppliers"]["rows"] = [dict(name=n, anonymous=False) for n in names]
        self.records["customers"]["rows"] = [dict(self.row, name=names[0])]
        d = await chain.fetch(A)
        self.resolve.assert_awaited_once_with(set(names), refresh=False)
        self.assertEqual([r["listing"] for r in d["parties"]["suppliers"]["rows"]], [listing, None, None])
        self.assertIsNone(d["parties"]["customers"]["rows"][0]["listing"])
        self.report.assert_not_awaited()
        self.assertEqual(d["products"]["reportUrl"], "annual")
        self.related.assert_not_awaited()

    async def test_no_industry_fallback_when_sources_are_partial_or_empty(self):
        self.fetch.return_value = dict(symbol=A, ok=False, reason="empty")
        self.profile.return_value = dict(ok=True, symbol=A, stale=["profile"],
                                         profile=dict(products="电池、电解液", industry="行业"))
        d = await chain.fetch(A)
        self.assertTrue(d["stale"])
        self.assertEqual(d["offerings"], ["电池", "电解液"])
        self.assertNotIn("suppliers", d["parties"])
        self.assertNotIn("up", d["products"])
        self.assertNotIn("graph", d)
        self.report.assert_not_awaited()
        self.profile.return_value = dict(symbol=A, ok=False)
        self.fetch.return_value = self.records
        self.assertTrue((await chain.fetch(A))["ok"])
        self.fetch.return_value = dict(symbol=A, ok=False, reason="unavailable")
        self.assertFalse((await chain.fetch(A))["ok"])

    async def test_symbol_boundary_and_product_lookup(self):
        for symbol in [B + " ", "510300.XSHG", "000001.XSHG", None]:
            self.assertFalse((await chain.fetch(symbol))["ok"])
            self.assertFalse((await chain.related(symbol, "电池"))["ok"])
        self.profile.assert_not_awaited()
        self.fetch.assert_not_awaited()
        self.assertFalse((await chain.related(A, []))["ok"])
        self.related.assert_not_awaited()
        self.assertEqual((await chain.related(A, "电池"))["matches"], [])
        self.related.assert_awaited_once_with("电池", exclude=A)
        self.related.return_value = None
        self.assertFalse((await chain.related(A, "电池"))["ok"])
        self.fetch.return_value = dict(self.records, symbol=B)
        self.assertFalse((await chain.fetch(A))["ok"])
        self.resolve.assert_not_awaited()
