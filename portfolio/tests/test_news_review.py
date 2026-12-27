"""End-to-end review service checks, using only fixed quotes and a fake model."""

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import news_review as review

CN = "001234.XSHE"
FRI, MON = "2026-03-06", "2026-03-09"  # US daylight saving begins between these sessions.
PRIVATE = "private-diagnostic-fixture"
BODY = "完整材料的第一段。\n最后一段说明项目仍需有关部门批准。"


def stamp(day, market="CN", clock=None):
    hour = clock or ("15:00" if market == "CN" else "16:00")
    return int(datetime.fromisoformat(day + "T" + hour).replace(tzinfo=review.market_indices._ZONES[market]).timestamp())


def bar(day, price, market="CN", volume=100):
    return dict(time=stamp(day, market), open=price - 1, high=price + 2, low=price - 2,
                close=price, volume=volume)


def request(market="CN", symbol=CN):
    return dict(symbol=symbol, adjust="none", mode="day", previous=bar(FRI, 100, market),
                rows=[bar(MON, 110, market)], refs=[])


def article(n, time):
    return dict(provider="longbridge", id=f"longbridge:{n}", time=time, summary=PRIVATE,
                title=f"示例新闻{n} https://example.org/{PRIVATE}", url="https://example.org/" + PRIVATE)


def answer(system, prompt, *, max_tokens):
    data = json.loads(prompt)
    stages = [dict(date=day["date"], text="示例观察。", refs=[
        a["n"] for a in data["articles"] if a["date"] == day["date"]]) for day in data["days"]]
    return dict(summary="示例结论。", stages=stages, caution="仍有局限。", watch="核对公告。")


class ChartReviewTests(unittest.TestCase):
    def setUp(self):
        def mock(module, field, **kwargs):
            return self.enterContext(patch.object(module, field, **kwargs))

        self.now = datetime.fromisoformat("2026-03-10T18:00:00+00:00")
        mock(review, "datetime", wraps=datetime).now.side_effect = lambda zone: self.now.astimezone(zone)
        self.enterContext(patch.object(review.news_model, "MODEL", "fixture"))
        mock(review.news_review_model, "_cache", return_value=None)
        self.model = mock(review.news_model, "complete", side_effect=answer)
        self.cached = mock(review.news_feed, "cached_articles", return_value=[])
        self.read = mock(review.news_review_evidence, "read", return_value=[(BODY, "example.org")])
        self.index = mock(review.news_benchmark, "fetch", return_value=dict(ok=False))
        self.mainland = mock(review.cn_quotes, "fetch", return_value=None)
        self.foreign = mock(review.foreign_bars, "fetch", return_value=None)

    def select(self, args, *items):
        self.cached.return_value = list(items)
        args["refs"] = [review.news_analysis._ref(args["symbol"], a) for a in items]

    def payload(self):
        return json.loads(self.model.call_args.args[1])

    def test_only_public_fields_and_server_resolved_full_text_reach_model(self):
        args = request()
        args.update(account=PRIVATE, articles=[PRIVATE], broker=PRIVATE, stats=dict(change=999))
        args["rows"][0].update(positions=PRIVATE, date=PRIVATE, change=PRIVATE)
        args["previous"].update(cost=PRIVATE)
        self.select(args, article(1, stamp(MON, clock="10:02")))
        result = review.review(args)
        self.assertTrue(result["ok"])
        self.assertNotIn(PRIVATE, str(self.model.call_args))
        self.assertNotIn(args["refs"][0], str(self.model.call_args))
        self.assertNotIn(PRIVATE, str(result))
        self.assertNotIn(BODY, str(result))
        self.assertEqual(self.payload()["articles"][0]["body"], BODY)
        self.assertEqual(self.payload()["stats"]["change"], 10)
        self.assertEqual(result["evidence"][0]["chars"], len(BODY))
        self.assertEqual(result["evidence"][0]["ref"], args["refs"][0])

    def test_three_exchanges_close_boundary_and_us_dst_use_local_dates(self):
        for market, symbol, name, zone in (("CN", CN, "沪深300", "+08:00"),
                                           ("HK", "00123.HK", "恒生指数", "+08:00"),
                                           ("US", "TEST.US", "标普500", "-05:00")):
            with self.subTest(market=market):
                args = request(market, symbol)
                self.select(args, article(1, stamp(FRI, market)))
                self.index.return_value = dict(ok=True, step=0, market=market, source="fixture",
                                               rows=[bar(FRI, 200, market), bar(MON, 210, market)])
                result = review.review(args)
                self.assertTrue(result["ok"])
                self.assertEqual(result["benchmark"], name)
                self.assertEqual(result["stats"]["spread"], 5)
                self.assertEqual(result["days"][0]["index"], 5)
                report = self.payload()["articles"][0]
                self.assertEqual(report["date"], MON)
                self.assertEqual(report["published"], datetime.fromtimestamp(
                    stamp(FRI, market), review.market_indices._ZONES[market]).isoformat())
                self.assertTrue(report["published"].endswith(zone))
                self.assertEqual(self.payload()["market"], market)
                self.index.assert_called_with(symbol, 0)
        self.assertEqual(stamp(MON, "US") - stamp(FRI, "US"), 71 * 3600)

    def test_range_news_moves_to_next_session_at_exact_close(self):
        args = dict(request("US", "TEST.US"), mode="range", previous=bar("2026-03-05", 100, "US"),
                    rows=[bar(FRI, 112, "US"), bar(MON, 110, "US")])
        close = stamp(FRI, "US")
        self.select(args, article(1, close - 1), article(2, close), article(3, stamp(MON, "US") - 1))
        self.read.return_value = [(BODY, "example.org")] * 3
        result = review.review(args)
        self.assertEqual([item["date"] for item in result["evidence"]], [FRI, MON, MON])
        self.assertEqual([s["refs"] for s in result["report"]["stages"]], [[1], [2, 3]])
        self.assertTrue(self.payload()["articles"][-1]["published"].endswith("-04:00"))

    def test_mismatched_index_or_frequency_keeps_only_the_stock_return(self):
        for market, step in (("US", 0), ("CN", 5)):
            self.index.return_value = dict(ok=True, step=step, market=market, source="wrong",
                                           rows=[bar(FRI, 200), bar(MON, 210)])
            result = review.review(request())
            self.assertEqual(result["source"], "")
            self.assertEqual(result["stats"]["change"], 10)
            for field in ("index", "spread"):
                self.assertIsNone(result["stats"][field])
                self.assertIsNone(self.payload()["days"][0][field])

    def test_range_uses_previous_close_compounded_total_and_close_only_drawdown(self):
        args = dict(request(), mode="range", previous=bar("2026-03-04", 100),
                    rows=[bar("2026-03-05", 120, volume=200), bar(FRI, 90), bar(MON, 108)])
        self.index.return_value = dict(ok=True, market="CN", step=0, source="fixture",
                                       rows=[bar("2026-03-04", 200), bar("2026-03-05", 220), bar(MON, 208)])
        result = review.review(args)
        self.assertEqual(result["stats"], dict(base="previousClose", startPrice=100, endPrice=108,
                         high=122, low=88, maxCloseDrawdown=-25, tradingDays=3, change=8, index=4, spread=4))
        self.assertEqual([d["change"] for d in result["days"]], [20, -25, 20])
        self.assertEqual([d["volumeMultiple"] for d in result["days"]], [2, .5, 1])
        self.assertEqual([d["index"] for d in result["days"]], [10, None, None])
        self.assertEqual(self.payload()["articles"], [])
        self.cached.assert_not_called()
        self.read.assert_not_called()
        self.mainland.assert_not_called()

    def test_missing_prior_and_unavailable_index_do_not_invent_returns(self):
        args = dict(request(), previous=None, rows=[dict(bar(MON, 110), open=100, low=99)])
        result = review.review(args)
        self.assertEqual(result["stats"]["base"], "firstOpen")
        self.assertEqual(result["stats"]["change"], 10)
        for field in ("change", "index", "spread"):
            self.assertIsNone(result["days"][0][field])
        self.assertIsNone(result["stats"]["spread"])
        self.assertNotIn("fiveMinuteCloses", self.payload())
        self.select(args, article(1, stamp(FRI)))
        self.assertEqual(review.review(args)["error"], "stale")

    def test_reject_invalid_ohlc_future_or_unclosed_sessions_and_bad_ranges_before_io(self):
        args = request()
        row = args["rows"][0]
        cases = [dict(mode="range"), dict(mode="other"), dict(adjust=PRIVATE), dict(rows=[]),
                 dict(previous=row), dict(mode="range", rows=[row] * 61),
                 dict(mode="range", rows=[row, args["previous"]]), dict(symbol="TEST.US?x=1")]
        for change in (dict(open=False), dict(close=0), dict(low=110), dict(high=50), dict(volume=-1),
                       dict(volume=float("nan")), dict(high=float("inf")), dict(time=stamp("2026-03-08")),
                       dict(time=stamp(MON) - 1), dict(time=stamp("2026-03-12"))):
            cases.append(dict(rows=[dict(row, **change)]))
        for changes in cases:
            with self.subTest(changes=str(changes)[:80]):
                self.assertEqual(review.review(dict(args, **changes))["error"], "review_input")
        for market, symbol in (("CN", CN), ("HK", "00123.HK"), ("US", "TEST.US")):
            self.now = datetime.fromtimestamp(stamp(MON, market) - 1, review.market_indices._ZONES[market])
            self.assertEqual(review.review(request(market, symbol))["error"], "review_input")
        self.index.assert_not_called()
        self.mainland.assert_not_called()
        self.foreign.assert_not_called()
        self.model.assert_not_called()

    def test_stale_out_of_window_wrong_symbol_and_duplicate_refs_rejected_before_reading(self):
        args = request()
        for when in (stamp(FRI) - 1, stamp(MON), stamp(MON) + 1):
            self.select(args, article(1, when))
            self.assertEqual(review.review(args)["error"], "stale")
        self.select(args, article(1, stamp(MON) - 1))
        for refs in ([1], ["url"], args["refs"] * 2, [str(i) * 64 for i in range(7)]):
            self.assertEqual(review.review(dict(args, refs=refs))["error"], "review_input")
        self.assertEqual(review.review(dict(args, symbol="001235.XSHE"))["error"], "stale")
        self.cached.return_value[0]["title"] = "更正后的标题"
        self.assertEqual(review.review(args)["error"], "stale")
        self.read.assert_not_called()
        self.model.assert_not_called()

    def test_failed_texts_are_not_replaced_with_abstracts_and_reference_numbers_stay_stable(self):
        args = request()
        self.select(args, *(article(n, stamp(MON) - n) for n in (1, 2, 3)))
        self.read.return_value = [(None, "restricted"), (BODY, "example.org"), ("过" * 40000, "big.org")]
        result = review.review(args)
        self.assertEqual([item.get("error") for item in result["evidence"]], ["restricted", None, "too_long"])
        self.assertEqual([a["n"] for a in self.payload()["articles"]], [2])
        self.assertEqual(result["report"]["stages"][0]["refs"], [2])
        self.model.side_effect = None
        self.model.return_value = dict(result["report"], stages=[dict(date=MON, text="无效引用", refs=[1])])
        self.assertEqual(review.review(args)["error"], "review_refs")

    def test_all_failed_texts_block_model_and_price_requests(self):
        args = request()
        self.select(args, article(1, stamp(FRI)), article(2, stamp(MON) - 1))
        self.read.return_value = [(None, "timeout"), (None, "incomplete")]
        result = review.review(args)
        self.assertEqual(result["error"], "no_full_text")
        self.assertEqual([item["error"] for item in result["evidence"]], ["timeout", "incomplete"])
        self.model.assert_not_called()
        self.index.assert_not_called()
        self.mainland.assert_not_called()

    def test_intraday_context_only_for_matching_adjustment_and_close(self):
        rows = [dict(time=stamp(MON, clock=f"{m//60:02d}:{m%60:02d}"), close=110)
                for m in (*range(575, 691, 5), *range(785, 901, 5))]
        self.mainland.return_value = dict(ok=True, symbol=CN, interval="minute", interval_value=5,
                                          adjust="none", rows=rows)
        self.assertTrue(review.review(request())["intraday"])
        self.assertEqual(len(self.payload()["fiveMinuteCloses"]), 48)
        self.assertFalse(review.review(dict(request(), adjust="forward"))["intraday"])
        self.mainland.return_value["rows"] = rows[:12] + rows[13:]
        self.assertFalse(review.review(request())["intraday"])
        self.mainland.return_value["rows"] = rows
        rows[-1]["close"] = 109
        self.assertFalse(review.review(request())["intraday"])
        self.assertNotIn("fiveMinuteCloses", self.payload())

    def test_shared_lock_and_provider_errors_do_not_trigger_duplicate_calls_or_leak(self):
        with patch.object(review.news_model, "MODEL", ""):
            self.assertEqual(review.review(request())["error"], "configuration")
        with review.news_analysis._BUSY:
            self.assertEqual(review.review(request())["error"], "busy")
        self.index.assert_not_called()
        self.model.assert_not_called()
        self.model.side_effect = review.news_model.NewsModelError("limited")
        self.assertEqual(review.review(request()), dict(ok=False, error="limited"))
        self.model.side_effect = OSError(PRIVATE)
        self.assertEqual(review.review(request()), dict(ok=False, error="unavailable"))
        self.model.side_effect = answer
        self.assertTrue(review.review(request())["ok"])

    def test_provider_format_errors_and_validation_failures_retain_only_evidence_metadata(self):
        args = request()
        self.select(args, article(1, stamp(MON, clock="12:00")))
        for expected, failure, output in (
                ("review_format", review.news_model.NewsModelError("invalid"), None),
                ("review_fields", None, dict(stages=[])),
                ("review_date", None, dict(stages=[dict(date=FRI, text="日期不匹配", refs=[])])),
                ("review_refs", None, dict(stages=[dict(date=MON, text="引用不符", refs=[5])]))):
            self.model.side_effect = failure
            self.model.return_value = output
            result = review.review(args)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], expected)
            self.assertEqual(result["evidence"][0]["chars"], len(BODY))
            self.assertNotIn(BODY, str(result))
            self.assertNotIn(PRIVATE, str(result))
        self.assertEqual(self.model.call_count, 4)
