"""Synthetic Eastmoney reports. No portfolio, credentials or network."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_ownership as ownership


HK = dict(SECURITY_CODE="09888", SECUCODE="09888.HK", ORG_CODE="company")
US = dict(SECURITY_CODE="DEMO", SECUCODE="DEMO.O", ORG_CODE="company")


def report(*rows, count=None):
    return dict(success=True, result=dict(data=list(rows), count=len(rows) if count is None else count))


class ForeignOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.hk = dict(HK, REPORT_DATE="2025-06-30", NOTICE_DATE="2025-09-01",
                       SECURITY_INNER_CODE="hk", HOLDER_NAME="董事一", EQUITY_TYPE="董事",
                       SHARES_TYPE="B类股份", HOLD_IDENTITY="受控制企业权益", TOTAL_SHARES=100,
                       TOTAL_SHARES_RATIO=10.125)
        self.us = dict(US, SECURITY_INNER_CODE="us", END_DATE="2025-02-01", HOLDER_NAME="Director",
                       EQUITY_TYPE="董事", SHARES_TYPE="普通股", REPORTER_TYPE="个人",
                       TOTAL_EQUITY=50, TOTAL_EQUITY_RATIO=None)
        self.position = dict(US, SECURITY_INNER_CODE="us", REPORT_DATE="2025-09-30",
                             ORG_NAME="Institution", HOLD_SHARES=500, HOLD_RATIO=5, CHANGE_SHARES=-33)
        self.total = dict(US, SECURITY_INNER_CODE="us", REPORT_DATE="2025-09-30",
                          SUM=1, HOLD_SHARES_SUM=500, HOLD_RATIO_SUM=5)
        self.reports = {"HK": report(self.hk), "US": report(self.us),
                        "details": report(self.position), "summary": report(self.total)}

    def fetch(self, symbol="DEMO.US"):
        names = {v[0]: k for k, v in ownership._REPORTS.items()}

        def query(name, condition, sort, limit):
            key = names[name]
            date = "END_DATE" if key == "US" else "REPORT_DATE"
            self.assertIn(f"(@{date}=max(", condition)
            self.assertIn(f'SECUCODE="{issuer["SECUCODE"]}"', condition)
            self.assertEqual(sort, {"HK": "TOTAL_SHARES", "US": "TOTAL_EQUITY",
                                    "details": "HOLD_SHARES", "summary": "REPORT_DATE"}[key])
            self.assertEqual(limit, 1 if key == "summary" else 10)
            if key not in self.reports:
                raise TimeoutError()
            return self.reports[key]

        issuer = HK if symbol.endswith(".HK") else US
        with patch.object(ownership.foreign_profile, "_issuer", return_value=issuer), \
             patch.object(ownership.company, "_query", side_effect=query) as mock:
            data = ownership.fetch(symbol)
            self.assertEqual(mock.call_count, 1 if issuer is HK else 3)
            return data

    def test_hk_preserves_share_classes_and_overlapping_disclosed_blocks(self):
        self.reports["HK"] = report(dict(self.hk, TOTAL_SHARES=15, SHARES_TYPE="A类股份"), self.hk,
                                    dict(self.hk, HOLDER_NAME="公司一", EQUITY_TYPE="股东"))
        data = self.fetch("09888.HK")
        self.assertEqual((data["date"], data["noticeDate"]), ("2025-06-30", "2025-09-01"))
        self.assertIsNone(data["institutions"])
        self.assertEqual([r["shares"] for r in data["top"]], [100, 100, 15])
        self.assertEqual(data["top"][0]["identity"], "受控制企业权益")
        self.assertEqual(data["top"][0]["ratio"], 10.125)
        self.assertEqual(data["top"][2]["shareType"], "A类股份")

    def test_us_shareholder_and_institution_dates_are_independent(self):
        data = self.fetch()
        self.assertEqual(data["date"], "2025-02-01")
        self.assertEqual(data["noticeDate"], "")
        self.assertIsNone(data["top"][0]["ratio"])
        institutions = data["institutions"]
        self.assertEqual(institutions["date"], "2025-09-30")
        self.assertEqual((institutions["count"], institutions["shares"], institutions["ratio"]), (1, 500, 5))
        self.assertEqual(institutions["top"][0], dict(name="Institution", shares=500, ratio=5, change=-33))

    def test_stale_or_invalid_summary_never_replaces_latest_details(self):
        for changes in (dict(REPORT_DATE="2025-06-30"), dict(SECURITY_INNER_CODE="other"),
                        dict(SUM=6), dict(HOLD_SHARES_SUM=400), dict(HOLD_RATIO_SUM=float("inf"))):
            self.reports["summary"] = report(dict(self.total, **changes))
            institutions = self.fetch()["institutions"]
            self.assertEqual(institutions["top"][0]["shares"], 500)
            self.assertIsNone(institutions["shares"])
            self.assertIsNone(institutions["ratio"])

    def test_wrong_issuer_date_class_or_numeric_values_rejected(self):
        for changes in (dict(ORG_CODE="unrelated"), dict(SECUCODE="00001.HK"),
                        dict(REPORT_DATE="2025-03-31"), dict(REPORT_DATE="2099-01-01"),
                        dict(NOTICE_DATE="2024-01-01"), dict(TOTAL_SHARES_RATIO=float("nan")),
                        dict(TOTAL_SHARES=True), dict(TOTAL_SHARES=-1)):
            self.reports["HK"] = report(self.hk, dict(self.hk, **changes))
            with self.assertRaises(ValueError):
                self.fetch("09888.HK")

    def test_unavailable_or_mismatched_sources_fail_independently(self):
        self.reports["details"] = report(dict(self.position, SECURITY_INNER_CODE="wrong"))
        self.assertIsNone(self.fetch()["institutions"])
        self.reports["details"] = report(self.position)
        del self.reports["US"], self.reports["summary"]
        data = self.fetch()
        self.assertEqual((data["date"], data["top"]), ("", []))
        self.assertIsNone(data["institutions"]["shares"])
        self.assertEqual(len(data["institutions"]["top"]), 1)
        self.reports["details"] = report(self.position, count=20)
        with self.assertRaises(ValueError):
            self.fetch()

    def test_unrelated_markets_and_funds_never_query_ownership_reports(self):
        with patch.object(ownership.company, "_query") as query, \
             patch.object(ownership.foreign_profile, "_issuer", side_effect=ValueError) as issuer:
            for symbol in (None, "000001.XSHE", "600000.XSHG", "AAPL.O", 'A").US'):
                with self.assertRaises(ValueError):
                    ownership.fetch(symbol)
            issuer.assert_not_called()
            with self.assertRaises(ValueError):
                ownership.fetch("KWEB.US")
            query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
