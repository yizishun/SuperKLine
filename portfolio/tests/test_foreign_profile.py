"""Offline HK/US profile checks using synthetic F10 responses only."""

from datetime import date, timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_profile as profile


DAY = date.today() - timedelta(days=90)


def issuer(**changes):
    row = dict(SECUCODE="09888.HK", SECURITY_CODE="09888", ORG_CODE="test1",
               ORG_NAME="示例公司", ORG_EN_ABBR="Example Inc.", SECURITY_NAME_ABBR="示例",
               SECURITY_TYPE_CODE="058001003002", SECURITY_TYPE="非H股", BELONG_MARKET="香港主板",
               BELONG_INDUSTRY="示例行业", MAIN_BUSINESS="示例业务", ORG_PROFILE="  示例介绍 ",
               EMP_NUM="25", LISTING_DATE="2022-01-03 00:00:00", FOUND_DATE="2001-08-10")
    return {**row, **changes}


def segment(**changes):
    row = dict(SECUCODE="09888.HK", ORG_CODE="test1", PRODUCT_NAME_SIMPLE="业务甲",
               IS_TOTAL="0", REPORT_DATE=DAY.isoformat(), START_DATE=(DAY - timedelta(days=180)).isoformat(),
               REPORT_NAME="中报", CURRENCY="CNY", MAIN_BUSINESS_INCOME=95, MBI_RATIO=.95,
               GROSS_RPOFIT_RATIO=.32)
    return {**row, **changes}


def response(rows):
    return dict(success=True, result=dict(data=rows))


class ForeignProfileTests(unittest.TestCase):
    def test_hk_uses_equity_join_preserves_eliminations_and_region_failure(self):
        products = [segment(), segment(PRODUCT_NAME_SIMPLE="业务乙", MBI_RATIO=.1, MAIN_BUSINESS_INCOME=10),
                    segment(PRODUCT_NAME_SIMPLE="分部间抵销", MBI_RATIO=-.05, MAIN_BUSINESS_INCOME=-5),
                    segment(IS_TOTAL="1", PRODUCT_NAME_SIMPLE="总计", MBI_RATIO=1, MAIN_BUSINESS_INCOME=100),
                    segment(REPORT_DATE=(DAY - timedelta(days=90)).isoformat())]

        def read(url, referer):
            query = parse_qs(urlsplit(url).query)
            report = query["reportName"][0]
            if "SECURITYINFO" in report:
                self.assertEqual(report, "RPT_HKF10_INFO_SECURITYINFO;RPT_HKF10_INFO_ORGPROFILE")
                self.assertEqual(query["filter"], ['(SECUCODE="09888.HK")'])
                return response([issuer()])
            if report.endswith("_PRODUCTSTRUCTURE"):
                return response(products)
            raise TimeoutError()

        with patch.object(profile.company, "_read", side_effect=read):
            data = profile.fetch("09888.HK")
        p = data["profile"]
        self.assertEqual((p["business"], p["description"], p["employees"]), ("示例业务", "示例介绍", 25))
        self.assertEqual((p["market"], p["listed"]), ("香港主板", "2022-01-03"))
        groups = data["business"]["groups"]
        self.assertEqual(list(groups), ["product"])
        group = groups["product"]
        self.assertEqual((group["currency"], group["date"], group["period"]), ("CNY", DAY.isoformat(), "中报"))
        self.assertEqual([r["share"] for r in group["rows"]], [.95, .1, -.05])
        self.assertEqual(group["rows"][0]["margin"], .32)

    def test_us_adrs_and_partial_dates_keep_their_listing_and_reporting_currency(self):
        adr = issuer(SECUCODE="DEMO.O", SECURITY_CODE="DEMO", SECURITY_TYPE_CODE="058003011",
                     SECURITY_TYPE="美国存托凭证", ORG_NAME=None, FOUND_DATE="2001-08",
                     BELONG_MARKET="纳斯达克", MAIN_BUSINESS=None)

        def query(report, columns, condition, **kwargs):
            if "SECURITYINFO" in report:
                self.assertEqual(condition, '(SECURITY_CODE="DEMO")')
                return [adr]
            self.assertIn('(SECUCODE="DEMO.O")', condition)
            if report.endswith("_REGIONSTRUCTURE"):
                return [segment(SECUCODE="DEMO.O", REGION_NAME="亚洲", CURRENCY="CNY")]
            raise ValueError("No products")

        with patch.object(profile, "_query", side_effect=query):
            data = profile.fetch("DEMO.US")
        p = data["profile"]
        self.assertEqual((p["name"], p["founded"], p["securityType"]),
                         ("Example Inc.", "2001-08", "美国存托凭证"))
        region = data["business"]["groups"]["region"]
        self.assertEqual((region["currency"], region["rows"][0]["name"]), ("CNY", "亚洲"))

    def test_us_class_shares_map_to_provider_ticker(self):
        row = issuer(SECUCODE="ABC_B.N", SECURITY_CODE="ABC_B", SECURITY_TYPE_CODE="058003002")
        with patch.object(profile, "_query", return_value=[row]) as query:
            profile._issuer("ABC.B.US", "US")
            self.assertEqual(query.call_args.args[2], '(SECURITY_CODE="ABC_B")')

    def test_rejects_funds_missing_names_and_wrong_or_ambiguous_listing(self):
        for rows in ([], [issuer(), issuer()], [issuer(SECURITY_TYPE_CODE="ETF")],
                     [issuer(ORG_NAME=None, ORG_EN_ABBR=None)], [issuer(SECUCODE="09888.O")],
                     [issuer(SECURITY_CODE="00001")]):
            with patch.object(profile.company, "_read", return_value=response(rows)):
                with self.assertRaises(ValueError):
                    profile.fetch("09888.HK")
        with patch.object(profile.company, "_read") as read:
            for symbol in ("09888.HSI", "600000.XSHG", "000001.XSHE", "1234.HK", "BAD/.US", "ABC\".US", None):
                with self.assertRaises(ValueError):
                    profile.fetch(symbol)
            read.assert_not_called()

    def test_bad_or_stale_segments_are_optional(self):
        stale = (DAY - timedelta(days=740)).isoformat()
        for rows in ([segment(ORG_CODE="other")], [segment(SECUCODE="00001.HK")], [segment(REPORT_DATE=stale)],
                     [segment(), segment(START_DATE="2001-01-01")], [segment(), segment(CURRENCY="HKD")],
                     [segment(MBI_RATIO=float("nan"))], [segment(IS_TOTAL="1")]):
            def query(report, *args, **kwargs):
                return [issuer()] if "SECURITYINFO" in report else rows

            with patch.object(profile, "_query", side_effect=query):
                data = profile.fetch("09888.HK")
            self.assertEqual(data["profile"]["name"], "示例公司")
            self.assertFalse(data["business"]["groups"])


if __name__ == "__main__":
    unittest.main()
