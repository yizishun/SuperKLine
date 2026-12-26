"""Synthetic annual statements for the HK/US peer table. No remote calls."""

import re
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_peer_reports as peers


def annual(code, year, revenue=100, profit=10, gross=40, *, start=None, end=None, currency=None, venue="O"):
    hk = code.isdigit()
    row = dict(SECURITY_CODE=code, SECUCODE=code + (".HK" if hk else "." + venue), ORG_CODE=code,
               START_DATE=start or f"{year}-01-01", REPORT_DATE=end or f"{year}-12-31",
               DATE_TYPE_CODE="001", REPORT=f"{year}/FY")
    if hk:
        row["CURRENCY_CODE"] = currency or "CNY"
        items = {"004001999": revenue, "004025002": profit, "004007999": gross}
    else:
        row["CURRENCY_ABBR"] = currency or "USD"
        items = {"004001999": revenue, "004015999": profit, "004005999": gross}
    return [dict(row, STD_ITEM_CODE=item, AMOUNT=value) for item, value in items.items()]


def response(rows):
    return {"success": True, "result": {"count": len(rows), "data": rows}}


class ForeignPeerReportTests(unittest.TestCase):
    def fetch(self, symbols, rows):
        with patch.object(peers.company, "_query", return_value=response(rows)) as query:
            result = peers.fetch(symbols)
            query.assert_called_once()
            self.condition = query.call_args.args[1]
            return result

    def test_hk_single_batch_computes_ratios_and_excludes_nonpositive_bases(self):
        rows = annual("09888", 2024, 120, -4, 36) + annual("09888", 2023)
        rows += annual("09626", 2024) + annual("09626", 2023, revenue=0, profit=-5)
        results = self.fetch(("09888.HK", "09626.HK"), rows)
        self.assertIn('(SECURITY_CODE in ("09888","09626"))', self.condition)
        self.assertIn('(DATE_TYPE_CODE="001")', self.condition)
        self.assertEqual(results["09888.HK"], dict(reportDate="2024-12-31", revenueYoY=20,
                                                   profitYoY=-140, margin=30))
        self.assertIsNone(results["09626.HK"]["profitYoY"])
        self.assertIsNone(results["09626.HK"]["revenueYoY"])
        self.assertEqual(results["09626.HK"]["margin"], 40)

    def test_us_anchor_skips_unmatched_year_and_allows_fiscal_weekends(self):
        rows = annual("A", 2024) + annual("A", 2023)
        rows += annual("B", 2024, 110, start="2023-12-31", end="2024-12-28")
        rows += annual("B", 2023, start="2023-01-01", end="2023-12-30")
        rows += annual("C", 2024, start="2023-10-01", end="2024-09-28")
        rows += annual("D", 2024, start="2024-07-01")
        rows += annual("E", 2023)
        symbols = tuple(f"{s}.US" for s in "ABCDE")
        result = self.fetch(symbols, rows)
        self.assertEqual(set(result), {"A.US", "B.US"})
        self.assertEqual(result["B.US"]["reportDate"], "2024-12-28")
        self.assertEqual(result["B.US"]["revenueYoY"], 10)
        self.assertEqual(list(self.fetch(("C.US", "A.US", "B.US", "D.US", "E.US"), rows)), ["C.US"])
        self.assertEqual(self.fetch(("MISSING.US",) + symbols, rows), {})

    def test_no_cross_currency_or_nonadjacent_growth(self):
        rows = annual("A", 2024) + annual("A", 2023, currency="CNY")
        rows += annual("B", 2024, start="2024-01-03") + annual("B", 2023)
        result = self.fetch(("A.US", "B.US"), rows)
        for r in result.values():
            self.assertIsNone(r["profitYoY"])
            self.assertIsNone(r["revenueYoY"])
            self.assertEqual(r["margin"], 40)

    def test_ambiguous_or_malformed_ticker_cannot_affect_other_peers(self):
        rows = annual("A", 2024) + annual("A", 2024, venue="N")
        rows += annual("B", 2024) + annual("B", 2024, revenue=500, venue="N")
        rows += annual("C", 2024, profit=float("nan"))
        rows += [dict(r, SECUCODE="OTHER.O") for r in annual("D", 2024)]
        rows += [dict(r, DATE_TYPE_CODE="007") for r in annual("E", 2024)]
        rows += annual("BRK_B", 2024, gross=None)
        result = self.fetch(("A.US", "B.US", "C.US", "D.US", "E.US", "BRK.B.US"), rows)
        self.assertEqual(set(result), {"A.US", "BRK.B.US"})
        self.assertIn('"BRK_B"', self.condition)
        self.assertIsNone(result["BRK.B.US"]["margin"])

    def test_maximum_four_requests_and_isolated_failed_batch(self):
        def query(report, condition, *args, **kwargs):
            codes = re.findall(r'"(S[0-9]+)"', condition)
            self.assertEqual(len(codes), 60)
            if "S120" in codes:
                raise TimeoutError
            return response([r for code in codes for r in annual(code, 2024)])
        with patch.object(peers.company, "_query", side_effect=query) as mock:
            result = peers.fetch(tuple(f"S{i}.US" for i in range(240)))
        self.assertEqual(mock.call_count, 4)
        self.assertEqual(len(result), 180)
        self.assertNotIn("S120.US", result)
        self.assertIn("S239.US", result)

    def test_rejects_mixed_markets_and_bad_data(self):
        with patch.object(peers.company, "_query") as mock:
            for args in (("A.US", "00005.HK"), ("600000.XSHG",), ('A").US',), ("A.US",) * 241):
                with self.assertRaises(ValueError):
                    peers.fetch(args)
            self.assertEqual(peers.fetch(()), {})
            mock.assert_not_called()
            mock.return_value = {"success": True, "result": {"count": 5, "data": annual("A", 2024)}}
            with self.assertRaises(ValueError):
                peers.fetch(("A.US",))


if __name__ == "__main__":
    unittest.main()
