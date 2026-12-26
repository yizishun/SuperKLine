"""Offline top-holdings quote tests with synthetic multi-venue disclosures."""

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_fund_quotes as quotes
from futu_client import FutuError


DAY = "2025-03-10"


def holding(code, weight, symbol=None):
    if symbol is None:
        symbol = code[3:] + "." + code[:2]
    return dict(code=code, symbol=symbol, name="Original", weight=weight)


def fund(*rows):
    return dict(symbol="MOCK.US", date="2025-02-28", quoteDate=DAY, rows=list(rows),
                distributions={"assets": {"rows": [{"weight": 100}]}})


def quote(code, day=DAY, **fields):
    zone = ZoneInfo("Asia/Hong_Kong" if code.startswith("HK.") else "America/New_York")
    stamp = datetime.fromisoformat(day).replace(hour=16, tzinfo=zone).timestamp()
    row = dict(code=code, equity_valid=True, update_time=int(stamp * 1000), data_date=day,
               last_price=105, prev_close_price=100, sc_name="  测试股票  ")
    return {**row, **fields}


class HoldingQuotesTests(unittest.TestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(quotes.foreign_sector, "request"))

    def test_groups_by_market_deduplicates_and_keeps_disclosure_unchanged(self):
        sample = fund(holding("US.TEST", 12), holding("HK.00700", 8), holding("US.BRK.B", -4),
                      holding("US.TEST", 0), holding("JP.1234", 3, ""), holding("", 4, ""))
        original = deepcopy(sample)

        def reply(kind, codes):
            return {"snapshot_list": [quote(code) for code in reversed(codes)]}

        self.api.side_effect = reply
        result = quotes.enrich(sample)
        self.assertCountEqual(self.api.call_args_list, [
            call("snapshots", ("HK.00700",)), call("snapshots", ("US.BRK.B", "US.TEST")),
        ])
        self.assertEqual(sample, original)
        self.assertIsNot(result["distributions"], sample["distributions"])
        self.assertEqual(result["date"], "2025-02-28")
        self.assertEqual([r["symbol"] for r in result["rows"]], [r["symbol"] for r in sample["rows"]])
        for row, points in zip(result["rows"][:4], (.6, .4, -.2, 0)):
            self.assertEqual((row["date"], row["nameZh"], row["name"]), (DAY, "测试股票", "Original"))
            self.assertAlmostEqual(row["change"], 5)
            self.assertAlmostEqual(row["contribution"], points)
        for row in result["rows"][4:]:
            self.assertEqual((row["date"], row["nameZh"], row["change"], row["contribution"]),
                             ("", "", None, None))

    def test_different_market_days_retain_price_changes_without_contribution(self):
        sample = fund(holding("HK.00700", 5), holding("HK.09888", 7))
        self.api.return_value = {"snapshot_list": [
            quote("HK.00700", "2025-03-07", last_price=92),
            quote("HK.09888", last_price=100),
        ]}
        old, flat = quotes.enrich(sample)["rows"]
        self.assertAlmostEqual(old["change"], -8)
        self.assertEqual(old["date"], "2025-03-07")
        self.assertIsNone(old["contribution"])
        self.assertEqual((flat["change"], flat["contribution"]), (0, 0))
        del sample["quoteDate"]
        sample["date"] = DAY
        self.assertIsNone(quotes.enrich(sample)["rows"][1]["contribution"])

    def test_missing_unusable_and_suspended_quotes_never_fabricate_returns(self):
        sample = fund(*(holding("US.S" + str(i), 10) for i in range(9)))
        self.api.return_value = {"snapshot_list": [
            quote("US.S0", prev_close_price=0), quote("US.S1", last_price=float("nan")),
            quote("US.S2", data_date="2025-03-07"), quote("US.S3", suspension=True),
            quote("US.S4", last_price=True), quote("US.S5", equity_valid=False),
            quote("US.S6", last_price=-3), quote("US.S7", last_price=94),
        ]}
        result = quotes.enrich(sample)
        for idx in (0, 1, 2, 3, 4, 5, 6, 8):
            row = result["rows"][idx]
            self.assertIsNone(row["change"])
            self.assertIsNone(row["contribution"])
        self.assertEqual(result["rows"][2]["date"], "")
        self.assertAlmostEqual(result["rows"][7]["contribution"], -.6)
        json.dumps(result, allow_nan=False)

    def test_bad_identity_or_denial_only_affects_one_market(self):
        sample = fund(holding("US.TEST", 135), holding("HK.00700", 8))
        for failure in (FutuError("denied", 403), TimeoutError(), [quote("HK.09888")],
                        [quote("HK.00700"), quote("HK.00700")]):
            def reply(kind, codes):
                if codes == ("US.TEST",):
                    return {"snapshot_list": [quote("US.TEST", last_price=102)]}
                if isinstance(failure, Exception):
                    raise failure
                return {"snapshot_list": failure}

            self.api.side_effect = reply
            us, hk = quotes.enrich(sample)["rows"]
            self.assertAlmostEqual(us["contribution"], 2.7)
            self.assertEqual((hk["change"], hk["contribution"], hk["nameZh"]), (None, None, ""))

    def test_no_requests_for_empty_unsupported_or_mismatched_codes(self):
        sample = fund(holding("US.TEST", 1, "OTHER.US"), holding("HK.00700", 1, ""),
                      holding("SH.600000", 1, "600000.XSHG"), holding("US.LIST123", 1),
                      holding("US.BAD/NAME", 1), holding("JP.1234", 1))
        self.assertTrue(all(row["change"] is None for row in quotes.enrich(sample)["rows"]))
        self.assertEqual(quotes.enrich(fund())["rows"], [])
        self.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
