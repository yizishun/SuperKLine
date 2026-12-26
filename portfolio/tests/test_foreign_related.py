"""Synthetic reverse holdings pages, without network or credentials."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_related as related


def row(code, weight=5):
    return dict(code=code, weight_pct=weight, name="示例基金")


def page(*items, cursor=None):
    return {"data": {"items": list(items)},
            "pagination": {"completed": cursor is None, "page_flag": cursor or ""}}


class RelatedFundTests(unittest.TestCase):
    def setUp(self):
        self.request = self.enterContext(patch.object(related, "request"))

    def test_only_equity_listing_queries_never_send_a_portfolio(self):
        for symbol in (None, "600000.XSHG", "123456.XSHE", "LIST2345.US", "HK.00700", "../US.TEST"):
            with self.assertRaises(ValueError):
                related.fetch(symbol)
        self.request.assert_not_called()

    def test_paginated_cross_market_funds_preserve_weight_points_and_unknown_date(self):
        self.request.side_effect = [
            page(row("US.LEV", 134.65), row("HK.03067", 2.05), row("JP.1234"), cursor="next-3"),
            page(row("SZ.159920", 1), row("SH.513100", 0), row("US.INV", -21.5), row("JP.1234")),
        ]
        result = related.fetch("09888.HK")
        self.assertEqual(self.request.call_args_list, [
            call("related-etf", "HK.09888", page_size=100),
            call("related-etf", "HK.09888", page_size=100, page_flag="next-3"),
        ])
        self.assertEqual((result["source"], result["date"], result["excluded"]), ("富途", "", 1))
        self.assertFalse(result["partial"])
        self.assertEqual([(r["symbol"], r["weight"]) for r in result["rows"]], [
            ("LEV.US", 134.65), ("03067.HK", 2.05), ("159920.XSHE", 1),
            ("513100.XSHG", 0), ("INV.US", -21.5),
        ])
        self.assertEqual(set(result["rows"][0]), {"symbol", "weight", "name"})

    def test_duplicate_weights_are_not_added_and_conflicts_are_omitted(self):
        self.request.side_effect = [
            page(row("US.ONE"), row("US.TWO"), cursor="2"),
            page(row("US.ONE"), row("US.TWO", 6)),
        ]
        result = related.fetch("BRK.B.US")
        self.assertEqual(self.request.call_args.args[1], "US.BRK.B")
        self.assertTrue(result["partial"])
        self.assertEqual(result["rows"], [dict(symbol="ONE.US", name="示例基金", weight=5)])

    def test_invalid_codes_and_nonnumeric_weights_do_not_leak_into_results(self):
        self.request.return_value = page(
            row("US.VALID"), row("US.TEST"), row("SH.159920"), row("SZ.513100"), row("SH.600000"),
            row("HK.123"), row("US.BAD/URL"), row("US.LIST1001"), row("US.A", float("inf")),
            row("US.B", True), row("US.C", None), row("US.D", float("nan")), {}, None,
        )
        result = related.fetch("TEST.US")
        self.assertTrue(result["partial"])
        self.assertEqual([r["symbol"] for r in result["rows"]], ["VALID.US"])
        json.dumps(result, allow_nan=False)

    def test_empty_first_page_distinct_from_first_page_failure(self):
        for empty in (page(), related.FutuError("no_data", 404)):
            self.request.side_effect = [empty]
            result = related.fetch("BIDU.US")
            self.assertFalse(result["partial"])
            self.assertFalse(result["rows"])
        for error in (related.FutuError("login", 401), related.FutuError("rate", 429), TimeoutError()):
            self.request.side_effect = [error]
            with self.assertRaises(type(error)):
                related.fetch("BIDU.US")
        self.request.side_effect = [dict(page(row("US.MOCK")), data=dict(symbol="US.OTHER", items=[]))]
        with self.assertRaises(ValueError):
            related.fetch("BIDU.US")

    def test_later_timeout_rate_limit_or_repeated_cursor_retains_the_first_page(self):
        for response in (TimeoutError(), related.FutuError("rate", 429), related.FutuError("no_data", 404),
                         page(row("US.TWO"), cursor="1"), page(row("US.TWO"), cursor="字" * 7),
                         page(row("US.TWO"), cursor=""), {}, page(cursor="2")):
            self.request.reset_mock()
            self.request.side_effect = [page(row("US.ONE", 12), cursor="1"), response]
            result = related.fetch("AAPL.US")
            self.assertTrue(result["partial"])
            self.assertEqual(self.request.call_count, 2)
            self.assertEqual(result["rows"][0]["symbol"], "ONE.US")

    def test_page_and_time_budgets_do_not_claim_a_complete_result(self):
        self.request.side_effect = [page(row("US.E" + str(i)), cursor=str(i + 1)) for i in range(10)]
        result = related.fetch("AAPL.US")
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["rows"]), 10)
        self.request.reset_mock()
        self.request.side_effect = [page(row("HK.03067"), cursor="1")]
        with patch.object(related.time, "monotonic", side_effect=[0, 15]):
            result = related.fetch("00700.HK")
        self.assertTrue(result["partial"])
        self.assertEqual(self.request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
