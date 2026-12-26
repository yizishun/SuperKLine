"""Offline HK/US industry, peer and listing-isolation contracts."""

import asyncio
import json
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import foreign_sector as sector


DAY = "2025-01-03"
HK, US = "HK.LIST1080", "US.LIST2080"


def owner(board, name="测试行业", kind="INDUSTRY"):
    return dict(plate_code=board, plate_type=kind, plate_sc_name=name, sc_name="个股名")


def snapshot(code, day=DAY, **fields):
    zone = ZoneInfo("Asia/Hong_Kong" if code.startswith("HK.") else "America/New_York")
    instant = datetime.fromisoformat(day).replace(hour=16, minute=12, tzinfo=zone)
    plate = ".LIST" in code
    row = dict(code=code, sc_name="测试", equity_valid=not plate, plate_valid=plate,
               update_time=int(instant.timestamp() * 1000), data_date=day, last_price=105,
               prev_close_price=100, close_price_250day=84, total_market_val=300, turnover=100,
               pe_ttm_ratio=-3, pb_ratio=1.25, ey_ratio=-.175, dividend_ratio_ttm=2.5,
               index_raise_count=3, index_equal_count=2, index_fall_count=1)
    return {**row, **fields}


def members(*codes, total=None, cursor=None):
    return dict(data=dict(stock_list=[dict(code=item, stock_type="STOCK") if isinstance(item, str)
                                      else item for item in codes]),
                pagination=dict(total=total if total is not None else len(codes),
                                has_more=cursor is not None, next_key=cursor))


class ForeignSectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sector._CACHE.clear()
        self.addCleanup(sector._CACHE.clear)
        self.owners = [owner(HK)]
        self.plates = [snapshot(HK)]
        self.pages = {None: members("HK.09888", "HK.00700")}
        self.stocks = [snapshot("HK.09888"), snapshot("HK.00700", total_market_val=900)]
        self.api = self.enterContext(patch.object(sector, "request", side_effect=self.reply))
        self.reports = self.enterContext(patch.object(sector.foreign_peer_reports, "fetch", return_value={}))
        self.trend = self.enterContext(patch.object(sector.foreign_trend, "fetch",
                                                   return_value=dict(ranges={}, benchmark="测试基准")))

    def reply(self, method, arg, **params):
        if method == "owner-plate":
            return dict(sectors=self.owners)
        if method == "valuation":
            return dict(symbol=arg, plate_distribution=self.valuation)
        if method == "plate-list":
            return dict(plate_list=[dict(code=s["code"]) for s in self.plates])
        if method == "plate-stock":
            return self.pages[params.get("next_key")]
        if method == "snapshot":
            return dict(snapshot_list=[row for row in self.stocks if row["code"] == arg])
        if method == "snapshots":
            return dict(snapshot_list=[s for s in reversed(self.plates + self.stocks) if s["code"] in arg])
        raise AssertionError(method)

    async def test_no_mainland_index_or_user_supplied_plate_queries(self):
        for symbol in (None, "600000.XSHG", "000001.XSHE", "100.HSI", "LIST2080.US", "../BAD.US"):
            self.assertFalse((await sector.fetch(symbol, page="overview"))["ok"])
        self.assertFalse((await sector.fetch("09888.HK", page="chain"))["ok"])
        self.api.assert_not_called()
        self.reports.assert_not_called()

    async def test_overview_uses_market_industry_not_concept_and_ranks_only_comparable_plates(self):
        concept = owner("HK.LIST111", "云服务", "CONCEPT")
        self.owners.extend([concept, concept, owner(US), owner("HK.LIST222", "其他", "OTHER")])
        self.plates += [snapshot("HK.LIST1", last_price=110), snapshot("HK.LIST2"),
                        snapshot("HK.LIST3", day="2025-01-02", last_price=120),
                        snapshot("HK.LIST4", prev_close_price=0), snapshot("HK.LIST5", plate_valid=False),
                        snapshot("HK.LIST6", index_fall_count=-1)]
        result = await sector.fetch("09888.HK", page="overview")
        self.assertEqual((result["board"], result["industry"], result["concepts"]), (HK, "测试行业", ["云服务"]))
        summary = result["summary"]
        self.assertEqual((summary["rank"], summary["rankCount"]), (2, 3))
        self.assertEqual((summary["count"], summary["up"], summary["flat"], summary["down"]), (6, 3, 2, 1))
        self.assertAlmostEqual(summary["change"], 5)
        self.assertEqual((summary["time"], summary["date"], summary["cap"]), ("16:12:00", DAY, 300))
        self.assertEqual(result["currency"], "HKD")
        self.assertIn(call("plate-list", "HK"), self.api.call_args_list)
        self.reports.assert_not_called()
        self.trend.assert_not_called()

    async def test_valuation_fallback_must_match_market_and_known_industries(self):
        self.owners = [owner(HK), owner("HK.LIST111")]
        self.valuation = {"plate": US, "plate_sc_name": "另一市场"}
        result = await sector.fetch("09888.HK", page="overview")
        self.assertEqual(result["error"], "unclassified")
        self.valuation = {"plate": "HK.LIST333", "plate_name": "Unknown"}
        result = await sector.fetch("09888.HK", page="overview", refresh=True)
        self.assertEqual(result["error"], "unclassified")
        self.valuation = {"plate": HK, "plate_name": "Valid"}
        self.owners = [owner("HK.LIST111", "主题", "CONCEPT")]
        result = await sector.fetch("09888.HK", page="overview", refresh=True)
        self.assertEqual((result["industry"], result["board"]), ("Valid", HK))

    async def test_peers_paginate_exclude_other_products_and_preserve_price_and_report_units(self):
        self.pages = {
            None: members("HK.09888", dict(code="HK.12345", stock_type="WARRANT"),
                          dict(code="HK.03067", stock_type="ETF"), total=7, cursor="opaque/3001="),
            "opaque/3001=": members("HK.00700", "HK.00001", "HK.89888", "HK.02222", total=7),
        }
        self.stocks += [snapshot("HK.00001", total_market_val=700), snapshot("HK.89888"),
                        snapshot("HK.02222", equity_valid=False)]
        self.reports.return_value = {"09888.HK": dict(reportDate="2023-12-31", revenueYoY=-4)}
        result = await sector.fetch("09888.HK", page="peers")
        self.assertEqual([r["symbol"] for r in result["rows"]], ["09888.HK", "00700.HK", "00001.HK"])
        current = result["rows"][0]
        self.assertEqual((current["roe"], current["dividend"], current["trailing"]), (-17.5, 2.5, 25))
        self.assertEqual((current["pe"], current["pb"], current["revenueYoY"]), (-3, 1.25, -4))
        self.assertEqual((result["reportDate"], result["reportCount"]), ("2023-12-31", 1))
        self.assertIn(call("plate-stock", HK, next_key="opaque/3001="), self.api.call_args_list)
        batches = [c.args[1] for c in self.api.call_args_list if c.args[0] == "snapshots"]
        self.assertEqual(len(batches), 1)
        self.assertNotIn("HK.12345", batches[0])
        self.assertNotIn("HK.03067", batches[0])
        json.dumps(result, allow_nan=False)

    async def test_us_shares_support_class_suffixes_and_incomplete_peer_data(self):
        self.owners = [owner(US)]
        self.pages = {None: members("US.BRK.B", "US.TEST", "US.MISSING")}
        self.stocks = [snapshot("US.BRK.B", ey_ratio=0, pe_ttm_ratio=0, prev_close_price=0,
                                close_price_250day=None), snapshot("US.TEST")]
        self.reports.side_effect = TimeoutError()
        result = await sector.fetch("BRK.B.US", page="peers")
        self.assertEqual((result["market"], result["currency"], result["time"]), ("US", "USD", "16:12:00"))
        self.assertEqual(result["unavailable"], 1)
        self.assertEqual(result["reportCount"], 0)
        current = result["rows"][0]
        self.assertEqual(current["symbol"], "BRK.B.US")
        for field in ("pe", "roe", "trailing", "change"):
            self.assertIsNone(current[field])

    async def test_invalid_constituent_identity_or_pagination_cannot_form_a_peer_ranking(self):
        for invalid in (members("US.TEST"), members("HK.09888", "HK.09888"),
                        members("HK.09888", total=2), members("HK.09888", total=5000)):
            self.pages = {None: invalid}
            result = await sector.fetch("09888.HK", page="peers", refresh=True)
            self.assertFalse(result["ok"])
        self.pages = {None: members("HK.09888", total=3, cursor="next"),
                      "next": members("HK.00700", total=3, cursor="next")}
        self.assertFalse((await sector.fetch("09888.HK", page="peers", refresh=True))["ok"])
        self.reports.assert_not_called()

    async def test_large_industries_limit_reports_without_hiding_peer_quotes(self):
        codes = ["HK.%05d" % i for i in range(1, sector._MAX_REPORTS + 3)]
        self.pages = {None: members(*codes)}
        self.stocks = [snapshot(code, total_market_val=i + 1) for i, code in enumerate(codes)]
        result = await sector.fetch("00001.HK", page="peers")
        self.assertEqual(len(result["rows"]), len(codes))
        selected = self.reports.call_args.args[0]
        self.assertEqual(len(selected), sector._MAX_REPORTS)
        self.assertEqual(selected[0], "00001.HK")
        self.assertEqual(selected[1], codes[-1][3:] + ".HK")

    async def test_market_snapshot_batches_obey_limit_and_detect_unexpected_codes(self):
        codes = ["US.T" + str(i) for i in range(401)]
        self.stocks = [snapshot(code) for code in codes]
        self.assertEqual(set(sector._snapshots(codes)), set(codes))
        self.assertEqual([len(c.args[1]) for c in self.api.call_args_list], [400, 1])
        self.api.side_effect = None
        self.api.return_value = dict(snapshot_list=[snapshot("HK.09888")])
        with self.assertRaises(ValueError):
            sector._snapshots(["US.TEST"])

    async def test_coalesced_quotes_keep_anchor_independent_and_refresh_failure_uses_stale_cache(self):
        first, same = await asyncio.gather(*(sector.fetch("09888.HK", page="peers") for _ in range(2)))
        self.assertEqual(first, same)
        other = await sector.fetch("00700.HK", page="peers")
        self.assertEqual(other["rows"][0]["symbol"], "00700.HK")
        self.assertEqual(first["rows"][0]["symbol"], "09888.HK")
        self.assertEqual(self.api.call_args_list.count(call("plate-stock", HK)), 1)
        self.api.side_effect = sector.FutuError("no connection")
        saved = await sector.fetch("09888.HK", page="peers", refresh=True)
        self.assertTrue(saved["stale"] and saved["ok"])
        self.assertFalse((await sector.fetch("TEST.US", page="peers"))["ok"])

    async def test_permissions_and_non_stock_anchors(self):
        self.stocks[0]["equity_valid"] = False
        for page in ("overview", "peers", "trend"):
            self.assertEqual((await sector.fetch("09888.HK", page=page))["error"], "unclassified")
        self.reports.assert_not_called()
        self.trend.assert_not_called()
        for status, reason in [(401, "login"), (403, "denied"), (429, "rate"), (502, "unavailable")]:
            self.api.side_effect = sector.FutuError("sensitive provider detail", status)
            result = await sector.fetch("DEMO.US", page="overview")
            self.assertEqual(result["error"], reason)
            self.assertNotIn("sensitive", str(result))

    async def test_trend_requires_the_stock_own_industry_and_uses_cache(self):
        for bad in ("HK.LIST1", US, "not-a-plate"):
            result = await sector.fetch("09888.HK", page="trend", board=bad)
            self.assertEqual(result["error"], "reclassified")
        self.trend.assert_not_called()
        for _ in range(2):
            result = await sector.fetch("09888.HK", page="trend", board=HK)
            self.assertTrue(result["ok"])
            self.assertEqual(result["benchmark"], "测试基准")
        self.trend.assert_called_once_with("09888.HK", HK)


if __name__ == "__main__":
    unittest.main()
