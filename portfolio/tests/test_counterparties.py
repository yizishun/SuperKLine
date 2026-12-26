"""Synthetic F10 pages and CNINFO listings, with no network or account access."""

import asyncio
import io
import json
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import counterparties as cp


SYMBOL = "600000.XSHG"
DAY = "2023-12-31"
TITLE = "<title>样本(600000) 经营分析_F10</title>"
CUSTOMERS = [("第一名", 12500.21, "1.25亿", "25.00%"), ("甲方材料有限公司", 1000, "1000万", "2.00%")]
SUPPLIERS = [("供应商A", 3000, "3000万", "12.34%")]


def group(label, rows, total, share):
    header = f'<div class="m_charts_tit"> 前{len(rows)}大{label}：合计<i>{total}</i>元，占比<i>{share}</i></div>'
    lines = "".join(f'<tr><td><div class="clientname">{name}</div></td><td>{value}</td><td>{ratio}</td></tr>'
                    for name, _, value, ratio in rows)
    return header + "<table><tbody>" + lines + "</tbody></table>"


def chart(rows):
    return [dict(name=n, y=y) for n, y, _, _ in rows] + [dict(name="其他", y=2000)]


def page(include_supplier=True, date=DAY):
    first = group("客户", CUSTOMERS, "1.35亿", "27.00%")
    other = group("供应商", SUPPLIERS, "3000万", "12.34%")
    data = {date: dict(customer=chart(CUSTOMERS)), "2021-12-31": dict(supplier=chart(SUPPLIERS))}
    if include_supplier:
        first += other
        data[date]["supplier"] = chart(SUPPLIERS)
    return (TITLE + f'<div id="provider"><a class="operateTab" tag="0">{date}</a>'
            f'<div class="m_tab_content clearfix">{first}</div>'
            f'<div class="m_tab_content clearfix none">{other}</div>'
            f'<div style="display:none" id = "providerflash">{json.dumps(data)}</div></div>')


class DisclosureTests(unittest.TestCase):
    def test_names_ratios_chart_precision_and_different_denominators(self):
        result = cp._parse(page(), "600000")
        self.assertEqual(result["date"], DAY)
        buyers, sellers = result["customers"], result["suppliers"]
        self.assertTrue(buyers["complete"])
        self.assertEqual((buyers["share"], buyers["amount"]), (27, 135002100))
        self.assertEqual((buyers["anonymousCount"], buyers["anonymousShare"]), (1, 25))
        self.assertEqual(len(buyers["rows"]), 2)
        self.assertEqual(buyers["rows"][1], dict(name="甲方材料有限公司", anonymous=False, amount=10000000, share=2))
        self.assertEqual(sellers["anonymousShare"], 12.34)
        self.assertEqual(sellers["rows"][0]["name"], "供应商A")
        json.dumps(result, allow_nan=False)

    def test_partial_rows_never_receive_the_wider_total_or_a_prior_supplier(self):
        for header in ("<i>3.00亿</i>元，占比<i>60.00%</i>", "<i>--</i>元，占比<i>--</i>"):
            source = page(False).replace("<i>1.35亿</i>元，占比<i>27.00%</i>", header)
            result = cp._parse(source, "600000")
            self.assertIsNone(result["suppliers"])
            customers = result["customers"]
            self.assertFalse(customers["complete"])
            self.assertIsNone(customers["amount"])
            self.assertIsNone(customers["share"])
            self.assertEqual(customers["anonymousShare"], 25)
            self.assertEqual(len(customers["rows"]), 2)

    def test_rank_and_alias_detection_does_not_identify_the_counterparty(self):
        for name in ("第一名", "第1名", "供应商一", "客户 01", "客户ZE", "A公司", "未披露", "某某企业", "单位（Ａ）",
                     "供应商 A 及其关联公司", "客户代号AB12", "客户B", "供应商E", "客户Ａ", "A"):
            self.assertTrue(cp._anonymous(name), name)
        for name in ("乙方技术股份有限公司", "甲地电网及所属公司", "Sample Ltd.", "IBM"):
            self.assertFalse(cp._anonymous(name), name)

    def test_same_label_on_both_sides_remains_two_independent_disclosures(self):
        for label in ("A", "样本股份有限公司"):
            raw = page()
            for before in ("第一名", "供应商A"):
                raw = raw.replace(before, label).replace(json.dumps(before), json.dumps(label))
            result = cp._parse(raw, "600000")
            a, b = (result[side]["rows"][0] for side in ("customers", "suppliers"))
            self.assertEqual((a["name"], b["name"]), (label, label))
            self.assertEqual((a["share"], b["share"]), (25, 12.34))
            self.assertEqual((a["anonymous"], b["anonymous"]), (label == "A", label == "A"))

    def test_reject_unverified_identity_dates_names_amounts_and_out_of_range_shares(self):
        raw = page()
        for changed in [raw.replace("600000", "600001"), raw.replace(DAY, "2099-12-31"),
                        raw.replace(DAY, "2022-12-31", 1), raw.replace("第一名", "第二名"),
                        raw.replace("1.25亿", "1.35亿"), raw.replace("25.00%", "125.00%"),
                        raw.replace("25.00%", "99.00%"), raw.replace("12500.21", "NaN"),
                        raw.replace("前2大客户", "前3大客户"), raw.replace("providerflash", "missing")]:
            with self.assertRaises(ValueError):
                cp._parse(changed, "600000")

    def test_empty_page_is_distinct_from_unsupported_markup_or_access_failure(self):
        self.assertEqual(cp._parse(TITLE + '<div id="observe"></div>', "600000"), dict(ok=False, reason="empty"))
        for source in (TITLE, "<title>验证</title>", TITLE + '<div id="provider">'):
            with self.assertRaises(ValueError):
                cp._parse(source, "600000")

    def test_fetch_size_and_encodings(self):
        for raw in (page().encode("gb18030"), ('<meta charset="UTF-8">' + page()).encode()):
            with patch.object(cp, "urlopen", return_value=io.BytesIO(raw)):
                self.assertEqual(cp._request("https://example.test", "600000")["date"], DAY)
        with patch.object(cp, "urlopen", return_value=io.BytesIO(b"!" * (cp.company._LIMIT + 1))):
            with self.assertRaises(ValueError):
                cp._request("https://example.test", "600000")

    def test_review_and_disclosure_fail_independently_with_one_download(self):
        products = dict(date="2024-06-30", up=[dict(name="示例物料", evidence="原材料")], down=[])
        for broken in (TITLE + '<div id="observe"></div>', page().replace("1.25亿", "2.25亿")):
            with patch.object(cp, "_download", return_value=broken.encode("gb18030")) as get, \
                 patch.object(cp.chain_products, "extract", return_value=products) as extract:
                data = cp._request("https://example.test", "600000")
                self.assertFalse(data["ok"])
                self.assertEqual(data["products"], products)
                get.assert_called_once()
                extract.assert_called_once_with(broken, "600000")
        with patch.object(cp, "_download", return_value=page().encode("gb18030")), \
             patch.object(cp.chain_products, "extract", side_effect=ValueError):
            data = cp._request("https://example.test", "600000")
            self.assertTrue(data["ok"])
            self.assertEqual(data["products"], {})


def notice(title, published="2024-03-28", number="1234567890"):
    stamp = datetime.fromisoformat(published).replace(tzinfo=cp.ZONE).timestamp()
    return dict(secCode="600000", secName="样本", shortTitle=title, announcementId=number, adjunctType="PDF",
                announcementTime=int(stamp * 1000), adjunctUrl=f"finalpage/{published}/{number}.PDF")


def listing(*entries):
    return json.dumps({"announcements": entries}).encode()


class FilingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cp._reports.clear()
        self.addCleanup(cp._reports.clear)

    async def test_exact_title_period_stock_and_pdf_publication_date(self):
        title = "2023年年度报告"
        original = notice(title)
        bad = listing(notice(title + "摘要"), notice("2023年半年度报告"), notice("2024年年度报告"),
                      notice(title + "披露提示"), notice(title + "（英文版）"), notice(title, "2023-12-30"),
                      dict(original, secCode="000001"), dict(original, adjunctType="HTML"),
                      dict(original, announcementId="99"), dict(original, announcementTime=0),
                      dict(original, adjunctUrl="https://example.test/path.PDF"))
        with patch.object(cp, "_download", return_value=bad):
            self.assertEqual(await cp.report(SYMBOL, DAY), {})
        good = listing(notice("<em>样本</em>：<em>2023年</em>年度报告"))
        with patch.object(cp, "_download", side_effect=[bad, good]) as get:
            exact = await cp.report(SYMBOL, DAY, refresh=True)
            self.assertEqual(exact["reportTitle"], title)
            self.assertEqual(exact["reportPublished"], "2024-03-28")
            self.assertEqual(exact["reportUrl"], "https://static.cninfo.com.cn/finalpage/2024-03-28/1234567890.PDF")
            self.assertEqual(get.call_count, 2)

    async def test_revised_report_and_concurrent_lookups_do_not_mix_periods(self):
        full = notice("2023年年度报告")
        revised = notice("样本2023年年度报告（修订版）", "2024-05-10", "1234567891")
        half = notice("2023年半年度报告", "2023-08-11", "1234567892")
        with patch.object(cp, "_download", side_effect=[listing(full), listing(full, revised), listing(half)]) as get:
            one, two = await asyncio.gather(cp.report(SYMBOL, DAY), cp.report(SYMBOL, DAY))
            self.assertEqual(one, two)
            self.assertEqual(one, await cp.report(SYMBOL, DAY))
            get.assert_called_once()
            amended = await cp.report(SYMBOL, DAY, refresh=True)
            self.assertEqual(amended["reportPublished"], "2024-05-10")
            interim = await cp.report(SYMBOL, "2023-06-30")
            self.assertEqual(interim["reportTitle"], "2023年半年度报告")
            self.assertEqual(get.call_count, 3)

    async def test_failed_or_ambiguous_links_never_fall_back_to_a_different_period(self):
        with patch.object(cp, "_download", side_effect=TimeoutError) as get:
            for code, day in (("510300.XSHG", DAY), (SYMBOL, "2024-03-31"), (SYMBOL, "2099-12-31"), (SYMBOL, None)):
                self.assertEqual(await cp.report(code, day), {})
            get.assert_not_called()
            self.assertEqual(await cp.report(SYMBOL, DAY), {})
        docs = listing(notice("2023年年度报告"), notice("2023年年度报告", number="1234567891"))
        with patch.object(cp, "_download", return_value=docs):
            self.assertEqual(await cp.report(SYMBOL, DAY, refresh=True), {})


class PublicRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cp._cache.clear()
        self.addCleanup(cp._cache.clear)
        lookup = patch.object(cp, "report", return_value={})
        self.link = lookup.start()
        self.addCleanup(lookup.stop)

    async def test_history_request_sharing_and_refresh_failure_are_scoped_to_one_issuer(self):
        with patch.object(cp, "_request", side_effect=[cp._parse(page(), "600000"), TimeoutError, TimeoutError]) as get:
            first, second = await asyncio.gather(cp.fetch(SYMBOL), cp.fetch(SYMBOL))
            self.assertEqual(first, second)
            self.assertTrue(first["historical"])
            self.assertFalse(first["stale"])
            self.assertTrue(first["url"].endswith("/600000/operate.html#provider"))
            self.assertEqual(first, await cp.fetch(SYMBOL))
            get.assert_called_once()
            cached = await cp.fetch(SYMBOL, refresh=True)
            self.assertTrue(cached["stale"])
            self.assertEqual(cached["date"], DAY)
            failed = await cp.fetch("000001.XSHE")
            self.assertEqual(failed["reason"], "unavailable")
            self.assertIsNone(failed["customers"])

    async def test_refresh_preserves_only_the_missing_part_and_separate_source_dates(self):
        old = dict(date="2024-06-30", up=[], down=[])
        new = dict(date="2025-06-30", up=[], down=[])
        data = dict(cp._parse(page(), "600000"), products=old)
        unavailable = dict(ok=False, reason="unavailable", products=new)
        self.link.return_value = dict(reportUrl="https://example.test/report.pdf")
        with patch.object(cp, "_request", side_effect=[data, unavailable]):
            first = await cp.fetch(SYMBOL)
            self.assertEqual(first["reportUrl"], self.link.return_value["reportUrl"])
            self.link.assert_awaited_once_with(SYMBOL, DAY, refresh=False)
            merged = await cp.fetch(SYMBOL, refresh=True)
            self.assertTrue(merged["stale"])
            self.assertEqual((merged["date"], merged["products"]["date"]), (DAY, new["date"]))
            self.assertEqual(merged["customers"], first["customers"])
            self.assertEqual(merged, await cp.fetch(SYMBOL))

    async def test_invalid_symbols_do_not_reach_the_source(self):
        with patch.object(cp, "_request") as get:
            for symbol in (None, "510300.XSHG", "600000.XSHE", "600000.XSHG/../"):
                self.assertFalse((await cp.fetch(symbol))["ok"])
            get.assert_not_called()
