"""Original-currency, fiscal-period and partial-disclosure tests. No network."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_financials as financials


def statement(start, end, label, kind, *, hk=True, sales=100, earnings=12):
    base = dict(ORG_CODE="issuer", SECUCODE="09888.HK" if hk else "EXAMPLE.O", ORG_TYPE="004",
                START_DATE=start, REPORT_DATE=end, REPORT=label, DATE_TYPE_CODE=kind)
    if hk:
        base.update(CURRENCY_CODE="CNY")
        lines = {"004001999": sales, "004025002": earnings, "004007999": 40, "004012999": 15}
    else:
        base.update(CURRENCY_ABBR="USD")
        lines = {"004001999": sales, "004015999": earnings, "004005999": 40, "004013999": 15}
    return [dict(base, STD_ITEM_CODE=key, AMOUNT=value) for key, value in lines.items()]


class ForeignFinancialTests(unittest.TestCase):
    def fetch(self, income, cash=(), ratios=(), symbol="09888.HK"):
        def query(report, condition, sort, size, *, columns):
            if report.endswith("_INCOME"):
                data = income
            elif report.endswith("_CASHFLOW"):
                data = cash
            else:
                data = ratios
            if not data:
                raise TimeoutError()
            return {"success": True, "result": {"data": list(data)}}
        with patch.object(financials.company, "_query", side_effect=query) as mock:
            result = financials.fetch(symbol)
            self.calls = mock.call_args_list
        return result

    def test_hk_quarter_differences_and_original_currency(self):
        q1 = statement("2025-04-01", "2025-06-30", "2026/Q1", "003")
        half = statement("2025-04-01", "2025-09-30", "2026/Q6", "002", sales=260, earnings=8)
        half[2]["AMOUNT"] = 120
        half[3]["AMOUNT"] = 7
        cash = [dict(row, STD_ITEM_CODE="003999", AMOUNT=value)
                for row, value in [(q1[0], 49), (half[0], 57)]]
        ratios = [dict(SECUCODE="09888.HK", ORG_CODE="issuer", DATE_TYPE_CODE="002",
                       START_DATE="2025-04-01", REPORT_DATE="2025-09-30", CURRENCY="HKD",
                       ROE_AVG=10.5, DEBT_ASSET_RATIO=32.5)]
        data = self.fetch(half + q1, cash, ratios)
        self.assertEqual(data["currency"], "CNY")
        newest = data["reports"]["cumulative"][-1]
        self.assertEqual((newest["label"], newest["revenue"], newest["roe"]), ("2026H1", 260, 10.5))
        q = data["reports"]["quarterly"][-1]
        self.assertEqual((q["label"], q["revenue"], q["profit"], q["cash"]), ("2026Q2", 160, -4, 8))
        self.assertEqual((q["margin"], q["netMargin"], q["debt"]), (50, -5, 32.5))
        self.assertIsNone(q["roe"])

    def test_half_year_and_annual_do_not_imply_quarterly_reports(self):
        half = statement("2025-01-01", "2025-06-30", "2025/Q6", "002")
        fy = statement("2025-01-01", "2025-12-31", "2025/FY", "001")
        reports = self.fetch(fy + half)["reports"]
        self.assertNotIn("quarterly", reports)
        self.assertEqual([r["label"] for r in reports["cumulative"]], ["2025H1", "2025FY"])
        self.assertIsNone(reports["annual"][-1]["cash"])

    def test_us_fiscal_weekend_years_and_native_single_quarter(self):
        prev = statement("2023-10-01", "2024-09-28", "2024/FY", "001", hk=False)
        fy = statement("2024-09-29", "2025-09-27", "2025/FY", "001", hk=False)
        q4 = statement("2025-06-29", "2025-09-27", "2025/Q4", "007", hk=False, sales=25)
        cash = [dict(q4[0], STD_ITEM_CODE="003999", AMOUNT=14),
                dict(fy[0], STD_ITEM_CODE="003999", AMOUNT=60)]
        data = self.fetch(q4 + fy + prev, cash, symbol="EXAMPLE.US")
        self.assertEqual(data["currency"], "USD")
        self.assertIn('(SECURITY_CODE="EXAMPLE")', self.calls[0].args[1])
        annual = data["reports"]["annual"][-1]
        self.assertEqual((annual["previousDate"], annual["cash"]), ("2024-09-28", 60))
        quarter = data["reports"]["quarterly"][-1]
        self.assertEqual((quarter["label"], quarter["revenue"], quarter["cash"]), ("2025Q4", 25, 14))
        self.assertIsNone(quarter["previousDate"])

    def test_cash_must_match_currency_issuer_and_period(self):
        rows = statement("2025-01-01", "2025-03-31", "2025/Q1", "003", sales=0)
        cash = dict(rows[0], STD_ITEM_CODE="003999", AMOUNT=30)
        for bad in (dict(CURRENCY_CODE="HKD"), dict(ORG_CODE="other"), dict(START_DATE="2025-01-02")):
            result = self.fetch(rows, [dict(cash, **bad)])["reports"]["cumulative"][-1]
            self.assertIsNone(result["cash"])
            self.assertIsNone(result["netMargin"])

    def test_invalid_issuer_amount_period_and_duplicate_lines_rejected(self):
        rows = statement("2025-01-01", "2025-12-31", "2025/FY", "001")
        for invalid in (dict(SECUCODE="00001.HK"), dict(CURRENCY_CODE="HKD"),
                        dict(AMOUNT=float("inf")), dict(AMOUNT=True), dict(REPORT="2025/Q4"),
                        dict(REPORT_DATE="2099-03-31"), dict(START_DATE="2026-01-01")):
            with self.assertRaises(ValueError):
                self.fetch(rows[1:] + [dict(rows[0], **invalid)])
        with self.assertRaises(ValueError):
            self.fetch(rows + rows)

    def test_no_requests_for_invalid_or_mainland_ticker(self):
        with patch.object(financials.company, "_query") as query:
            for symbol in ("000001.XSHE", "600000.XSHG", "AAPL.O", 'A").US', None):
                with self.assertRaises(ValueError):
                    financials.fetch(symbol)
            query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
