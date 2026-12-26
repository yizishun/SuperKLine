"""Synthetic versions of Tonghuashun operating-review tabs, with no network I/O."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chain_products import extract


def page(text, old="公司主要原材料为旧材料。"):
    def panel(review):
        return ('<div class="m_tab_content m_tab_content2">'
                '<p class="f14 pr">公司主要原材料为预览材料。</p>'
                f'<p class="f14 none clearfix pr">{review}</p></div>')

    return ('<title>示例(600001) 经营分析_F10_同花顺金融服务网</title>'
            '<p>公司产品主要用于干扰项。</p><div class="m_box" id="observe">'
            '<a tag="0" class="operateTab">2025-06-30</a><a tag="1" class="operateTab">2024-12-31</a>'
            f'{panel(text)}{panel(old)}</div><!-- 产品价格 -->')


def names(rows):
    return [r["name"] for r in rows]


class ChainProductsTest(unittest.TestCase):
    def test_inputs_and_customer_types_keep_their_own_evidence(self):
        raw = ("公司生产的光通信模块产品所需原材料主要包括光器件、集成电路芯片以及结构件等，能源消耗主要为电力。"
               "<br />公司光模块产品可通过信号转换传输数据，广泛服务于全球云服务厂商和AI计算解决方案提供商。")
        data = extract(page(raw), "600001")
        self.assertEqual(data["date"], "2025-06-30")
        self.assertEqual(names(data["up"]), ["光器件", "集成电路芯片", "结构件"])
        self.assertEqual(names(data["down"]), ["云服务厂商", "AI计算解决方案提供商"])
        for item in data["up"] + data["down"]:
            self.assertIn(item["name"], item["evidence"])
            self.assertIn(item["evidence"], raw)
            self.assertLessEqual(len(item["evidence"]), 96)

    def test_materials_are_distinct_from_resource_investments_and_risk_factors(self):
        data = extract(page(
            "本公司生产经营所需主要原材料包括正极材料、负极材料、隔膜和电解液等，上述原材料受锂、镍价格影响。"
            "公司已布局锂、镍、磷等矿产资源。公司主要原材料价格波动可能影响成本。"
            "公司储能电池产品广泛应用于表前储能和表后储能领域，包括工商业储能及数据中心储能等。"
        ), "600001")
        self.assertEqual(names(data["up"]), ["正极材料", "负极材料", "隔膜", "电解液"])
        self.assertEqual(names(data["down"]), ["表前储能", "表后储能", "工商业储能", "数据中心储能"])

    def test_no_named_clients_or_implied_materials(self):
        data = extract(page(
            "公司主要向供应商采购代工所需的物料、设备及软件。"
            "公司主要客户为境内外集成电路设计公司及IDM企业，经营情况良好。"
            "公司主要客户包括甲科技股份有限公司、乙制造有限公司、第一名等。"
        ), "600001")
        self.assertEqual(data["up"], [])
        self.assertEqual(names(data["down"]), ["集成电路设计公司", "IDM企业"])

    def test_no_industry_inference_forecast_or_old_tab_fallback(self):
        data = extract(page(
            "光模块原材料包括激光器、结构件。公司所处行业的主要原材料为铜、玻璃。"
            "同行公司产品广泛应用于车载通信。公司客户的产品主要用于云计算。"
            "公司预计新产品将广泛应用于工业控制。公司产品可应用于数据中心。"
            "公司设备已被广泛应用于国内和国际一线客户。公司的主营业务是应用于汽车、手机的芯片研发、设计。"
        ), "600001")
        self.assertEqual(data, dict(date="2025-06-30", up=[], down=[]))

    def test_bounded_and_deduplicated(self):
        data = extract(page(
            "公司主要原材料是轴承、液压泵。<br>公司生产所需的主要原材料及零部件为轴承、钢材、底盘、发动机、阀门、油泵等。"
        ), "600001")
        self.assertEqual(names(data["up"]), ["轴承", "液压泵", "钢材", "底盘", "发动机", "阀门"])
        self.assertEqual(data["up"][0]["evidence"], "公司主要原材料是轴承、液压泵")

    def test_identity_date_and_full_text_required(self):
        body = page("公司主要原材料为钢材。")
        for invalid in (None, "", page(""), body.replace("600001", "600002"),
                        body.replace("2025-06-30", "2025-06-31"), body.replace("2025-06-30", "2024-12-31"),
                        body.replace("operateTab", "unknown", 1), body.replace("f14 none clearfix pr", "missing", 1)):
            with self.assertRaises(ValueError):
                extract(invalid, "600001")


if __name__ == "__main__":
    unittest.main()
