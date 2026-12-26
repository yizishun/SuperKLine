"""Synthetic Futu ETF disclosures. No live authorizations or network calls."""

from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import foreign_funds as funds


def stamp(day):
    return int(datetime(2025, 1, day, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp() * 1000)


def holding(code, name, value):
    return dict(code=code, holding_name=name, holding_rate=value)


def dimension(key, day, rows):
    return dict(distribution_type=key, update_time=stamp(day),
                items=[dict(name=k, weight_pct=v) for k, v in rows])


class ForeignFundsTests(unittest.TestCase):
    def test_search_matches_hk_and_us_funds_only(self):
        data = {"items": [
            dict(market="US", code="US.FUND", sec_type="ETF", sc_name="基金"),
            dict(market="HK", code="HK.03067", sec_type="ETF", name="Fund"),
            dict(market="US", code="US.FUND", sec_type="ETF", sc_name="基金"),
            dict(market="US", code="US.REG", sec_type="STOCK"),
            dict(market="HK", code="US.TEST", sec_type="ETF"),
            dict(market="CA", code="CA.TEST", sec_type="ETF"),
        ]}
        with patch.object(funds, "request", return_value=data) as get:
            self.assertEqual([x["symbol"] for x in funds.search("基金")], ["FUND.US", "03067.HK"])
            self.assertEqual(funds.search("HK.3067"), [{"symbol":"03067.HK", "name":"Fund"}])
            get.assert_called_with("etf-search", "03067")
            self.assertEqual(funds.search("fund.US"), [{"symbol":"FUND.US", "name":"基金"}])

    def setUp(self):
        self.data = {
            "etf-top": dict(update_time=stamp(6), items=[
                holding("HK.09888", "Demo", 7.955), holding("US.BRK.B", "Class B", 4.023),
                holding("US.TEST", None, .123), holding("", "Unmapped bond", .025),
                holding("JP.1234", "Other market", .003),
            ]),
            "etf-distribution": dict(distributions=[
                dimension("ASSETS_BREAKDOWN", 6, [("Stock", 100.25), ("Cash", -.25)]),
                dimension("SECTORS", 3, [("Consumer Cyclical", 60.123), ("Technology", 39.876)]),
                dimension("REGIONS", 2, [("Hong Kong SAR", 32), ("Example region", 68)]),
                dimension("DURATION", 1, [("7-10 Years", 100)]),
            ]),
        }

        def request(kind, code):
            value = self.data[kind]
            if isinstance(value, Exception):
                raise value
            return value

        self.request = self.enterContext(patch.object(funds, "request", side_effect=request))

    def test_cross_listings_keep_original_market_and_percentage_points(self):
        result = funds.fetch("DEMO.US")
        self.assertCountEqual(self.request.call_args_list, [
            call("etf-top", "US.DEMO"), call("etf-distribution", "US.DEMO")])
        self.assertEqual(result["date"], "2025-01-06")
        self.assertTrue(result["partial"])
        self.assertEqual(result["failed"], [])
        self.assertEqual([r["symbol"] for r in result["rows"]], ["09888.HK", "BRK.B.US", "TEST.US", "", ""])
        self.assertEqual(result["rows"][0]["weight"], 7.955)
        self.assertEqual(result["rows"][2]["name"], "US.TEST")
        self.assertEqual(result["rows"][-1]["code"], "JP.1234")

    def test_three_independent_dates_original_labels_and_unnormalized_weights(self):
        groups = funds.fetch("03067.HK")["distributions"]
        self.assertEqual(set(groups), {"assets", "sectors", "regions"})
        self.assertEqual(groups["sectors"]["date"], "2025-01-03")
        self.assertEqual(groups["regions"]["date"], "2025-01-02")
        self.assertEqual(groups["sectors"]["rows"][0],
                         dict(name="Consumer Cyclical", nameZh="可选消费", weight=60.123))
        self.assertEqual(groups["assets"]["rows"][1]["weight"], -.25)
        self.assertEqual(groups["regions"]["rows"][0]["nameZh"], "中国香港")
        self.assertEqual(groups["regions"]["rows"][1]["name"], "Example region")
        self.assertEqual(groups["regions"]["rows"][1]["nameZh"], "")

    def test_partial_failure_preserves_available_feed(self):
        self.data["etf-distribution"] = TimeoutError()
        d = funds.fetch("03067.HK")
        self.assertEqual(d["failed"], ["distributions"])
        self.assertTrue(d["rows"])
        self.assertFalse(d["distributions"])

    def test_unexpected_holdings_cannot_be_used_for_comparisons(self):
        one = holding("HK.09888", "Demo", .5)
        for invalid in (dict(symbol="HK.00000"), dict(items=[one, one]), dict(update_time=0),
                        dict(items=[]), dict(items=[holding("", "Bond", 1)] * 11),
                        dict(items=[dict(one, holding_rate=float("inf"))]),
                        dict(items=[dict(one, holding_rate=False)])):
            self.data["etf-top"] = dict({"items": [one], "update_time": stamp(6)}, **invalid)
            d = funds.fetch("03067.HK")
            self.assertEqual(d["failed"], ["holdings"])
            self.assertFalse(d["rows"])
            self.assertFalse(d["date"])
            self.assertTrue(d["distributions"])

    def test_no_data_differs_from_login_failure(self):
        self.data["etf-top"] = dict(items=[])
        self.data["etf-distribution"] = dict(distributions=[])
        with self.assertRaisesRegex(ValueError, "暂无"):
            funds.fetch("DEMO.US")
        self.data["etf-top"] = funds.FutuError("login", 401)
        with self.assertRaises(funds.FutuError) as error:
            funds.fetch("DEMO.US")
        self.assertEqual(error.exception.status, 401)

    def test_only_hk_and_us_securities_reach_the_provider(self):
        for symbol in ("510300.XSHG", "159995.XSHE", "100.HSI", "LIST2004.US", "../BAD.US", None):
            with self.assertRaises(ValueError):
                funds.fetch(symbol)
        self.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
