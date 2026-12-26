"""Offline checks for the read-only HK/US valuation adapter."""

from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import foreign_valuation as valuation


def sample(kind, rows, name="行业样本"):
    return dict(valuation_type=kind, plate_distribution=dict(plate_sc_name=name, plate_name="Sector"),
                trend=dict(current_value=555, forward_value=666, historical_items=[
                    dict(time_str=day, value=stock, plate_value=plate) for day, stock, plate in rows
                ]))


class ValuationTests(unittest.TestCase):
    def setUp(self):
        self.responses = {
            1: sample(1, [("2025-01-02", -5.5, 10), ("2025-01-03", 20, 0)]),
            2: sample(2, [("2025-01-03", 1.2, 2), ("2025-01-06", 0, 1.9)]),
            3: sample(3, [("2025-01-06", 4, None)]),
        }

        def reply(kind, code, *, valuation_type, interval_type):
            result = self.responses[valuation_type]
            if isinstance(result, Exception):
                raise result
            return result

        self.request = self.enterContext(patch.object(valuation, "request", side_effect=reply))

    def test_history_is_aligned_by_date_with_no_imputation(self):
        data = valuation.fetch("09888.HK")
        self.assertCountEqual(self.request.call_args_list, [
            call("valuation", "HK.09888", valuation_type=n, interval_type=6) for n in (1, 2, 3)
        ])
        self.assertEqual(data["plateName"], "行业样本")
        self.assertEqual(data["date"], "2025-01-06")
        self.assertEqual(data["failed"], [])
        self.assertEqual(data["points"], [
            dict(date="2025-01-02", pe=-5.5, pb=None, ps=None, platePe=10, platePb=None, platePs=None),
            dict(date="2025-01-03", pe=20, pb=1.2, ps=None, platePe=None, platePb=2, platePs=None),
            dict(date="2025-01-06", pe=None, pb=None, ps=4, platePe=None, platePb=1.9, platePs=None),
        ])

    def test_partial_failure_keeps_independent_metrics(self):
        self.responses[1] = TimeoutError()
        self.responses[3] = sample(3, [("2025-01-06", 0, 20)])
        data = valuation.fetch("BIDU.US")
        self.assertEqual(self.request.call_args.args[1], "US.BIDU")
        self.assertEqual(data["failed"], ["pe", "ps"])
        self.assertEqual(data["points"][0]["pb"], 1.2)
        self.assertIsNone(data["points"][0]["pe"])

    def test_mismatched_plates_never_share_a_comparison_label(self):
        self.responses[2]["plate_distribution"]["plate_sc_name"] = "其他行业"
        data = valuation.fetch("DEMO.US")
        self.assertFalse(data["plateName"])
        self.assertEqual(data["points"][0]["pe"], -5.5)
        self.assertIsNone(data["points"][0]["platePe"])

    def test_invalid_coverage_does_not_pollute_valid_history(self):
        for bad in (sample(1, []), sample(2, [("2025-01-01", 2, 3)]),
                    sample(1, [("2025-01-01", 1, 2), ("2025-01-01", 3, 4)]),
                    sample(1, [("2099-01-01", 5, 2)]), sample(1, [("2025-02-30", 6, 7)]),
                    sample(1, [("2025-01-01", True, 2)]), sample(1, [("2025-01-01", float("inf"), 8)]),
                    dict(sample(1, [("2025-01-01", 3, 5)]), symbol="US.WRONG")):
            with self.subTest(response=bad):
                self.responses[1] = bad
                self.assertEqual(valuation.fetch("DEMO.US")["failed"], ["pe"])

    def test_empty_and_unauthorized_are_distinct(self):
        self.responses = {kind: sample(kind, []) for kind in (1, 2, 3)}
        with self.assertRaisesRegex(ValueError, "暂无可用估值"):
            valuation.fetch("DEMO.US")
        self.responses[1] = valuation.FutuError("forbidden", 403)
        self.responses[2] = valuation.FutuError("login", 401)
        with self.assertRaises(valuation.FutuError) as caught:
            valuation.fetch("DEMO.US")
        self.assertEqual(caught.exception.status, 401)

    def test_mainland_symbol_never_reaches_the_client(self):
        with self.assertRaises(ValueError):
            valuation.fetch("600000.XSHG")
        self.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
