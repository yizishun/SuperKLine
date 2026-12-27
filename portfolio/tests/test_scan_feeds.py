"""Offline fixtures of the public scanner routes. No brokerage credentials."""

from datetime import datetime
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scan_feeds as feeds


def quote(key="sh600000", code=None, stamp="20240516100102", *, status="", volume="100",
          price="10.5", prev="10", marker=None):
    fields = [""] * 41
    fields[0] = marker or {"sh": "1", "sz": "51", "hk": "100", "us": "200"}[key[:2]]
    fields[1:5] = ["测试证券", code or key[2:], price, prev]
    fields[6], fields[30], fields[40] = volume, stamp, status
    return f'v_{key}="{"~".join(fields)}";'


class ScanFeedTests(unittest.TestCase):
    def test_strict_market_and_symbol_filter_before_network(self):
        for m, syms in [("CN", ["600000.XSHG", "000001.XSHE", "510300.XSHG", "159919.XSHE"]),
                        ("HK", ["00700.HK", "02800.HK"]), ("US", ["ABC.US", "BRK.B.US"])]:
            for symbol in syms:
                self.assertEqual(feeds.market_for(symbol), m)
        with patch.object(feeds, "_read") as read:
            for s in [None, {}, "600000", "000001.XSHG", "600000.XSHE", "900100.BJ", "700.HK",
                      "五五五五五.HK", "００７００.HK", "A.%.US", "A,usB.US", "A\nB.US"]:
                self.assertIsNone(feeds.market_for(s))
            self.assertEqual(feeds.quotes("HK", ["600000.XSHG", "AAPL.US", "A.B.HK"]), {})
            with self.assertRaises(ValueError):
                feeds.quotes("US", ["AAA.US"] * 81)
            with self.assertRaises(ValueError):
                feeds.quotes("XX", [])
            read.assert_not_called()

    def test_tencent_batch_uses_source_clock_and_omits_unrequested_records(self):
        text = "\n".join([quote(), quote("sz159919"), quote("sh600001")])
        with patch.object(feeds, "urlopen", return_value=io.BytesIO(text.encode("gbk"))) as request:
            result = feeds.quotes("CN", ["600000.XSHG", "159919.XSHE", "600000.XSHG"])
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0].full_url, "https://qt.gtimg.cn/q=sh600000,sz159919")
        self.assertEqual(request.call_args.kwargs["timeout"], 4)
        self.assertEqual(set(result), {"600000.XSHG", "159919.XSHE"})
        expected_stamp = int(datetime.fromisoformat("2024-05-16T02:01:02+00:00").timestamp())
        self.assertEqual(result["600000.XSHG"], dict(symbol="600000.XSHG", name="测试证券", price=10.5,
                                                     previous=10, source="腾讯行情", stamp=expected_stamp))

    def test_foreign_exchange_time_dst_and_entire_us_class_suffix(self):
        cases = [("HK", "00700.HK", quote("hk00700", stamp="2024/05/16 10:01:02"), "2024-05-16T02:01:02"),
                 ("US", "BRK.B.US", quote("usBRK.B", "BRK.B.N", "2024-07-18 10:01:02"), "2024-07-18T14:01:02"),
                 ("US", "AAPL.US", quote("usAAPL", "AAPL.OQ", "2024-01-18 10:01:02"), "2024-01-18T15:01:02"),
                 ("US", "SPY.US", quote("usSPY", "SPY.AM", "2024-01-18 10:01:02"), "2024-01-18T15:01:02")]
        for market, symbol, record, utc in cases:
            with self.subTest(symbol=symbol), patch.object(feeds, "_read", return_value=record):
                self.assertEqual(feeds.quotes(market, [symbol])[symbol]["stamp"],
                                 int(datetime.fromisoformat(utc + "+00:00").timestamp()))
        with patch.object(feeds, "_read", return_value=quote("usBRK.B", "BRK.A.N", "2024-07-18 10:01:02")):
            self.assertEqual(feeds.quotes("US", ["BRK.B.US"]), {})

    def test_suspended_empty_invalid_or_ambiguous_rows_do_not_mask_good_rows(self):
        for invalid in [quote(status="S"), quote(status="U"), quote(volume="0"), quote(price="nan"),
                        quote(price="0"), quote(prev="-1"), quote(prev="inf"), quote(code="600001"),
                        quote(marker="51"), quote(stamp="2024051600102"), quote(stamp="20240230100000"),
                        'v_sh600000="1";', quote() + "\n" + quote(price="21")]:
            text = invalid + "\n" + quote("sz000001")
            with self.subTest(record=invalid), patch.object(feeds, "_read", return_value=text):
                self.assertEqual(set(feeds.quotes("CN", ["600000.XSHG", "000001.XSHE"])), {"000001.XSHE"})

    def test_network_or_blocked_response_is_not_an_empty_market(self):
        with patch.object(feeds, "urlopen", side_effect=OSError("blocked?q=usABC")):
            with self.assertRaises(OSError) as exc:
                feeds.quotes("US", ["ABC.US"])
            self.assertNotIn("usABC", str(exc.exception))
        for data in (b"", b"Unexpected HTML", b"a" * (feeds._LIMIT + 1)):
            with patch.object(feeds, "urlopen", return_value=io.BytesIO(data)):
                with self.assertRaises(ValueError):
                    feeds.quotes("US", ["ABC.US"])
        with patch.object(feeds, "_read", return_value='v_pv_none_match="1";\n'):
            self.assertEqual(feeds.quotes("US", ["ABC.US"]), {})

    def test_cn_equities_survive_partial_etf_directory(self):
        with patch.object(feeds.mainland, "_calendar", return_value=["2024-05-16"]), \
                patch.object(feeds.mainland, "_prices", return_value={"600000.XSHG": {"name": "示例"}}), \
                patch.object(feeds.etf, "directory", side_effect=[
                    {"items": [{"symbol": "159919.XSHE", "name": "测试 ETF"}]}, OSError()]):
            complete = feeds.directory("CN")
            self.assertEqual(complete["items"], {"600000.XSHG": "示例", "159919.XSHE": "测试 ETF"})
            self.assertIn("2024-05-16", complete["note"])
            partial = feeds.directory("CN")
            self.assertEqual(partial["items"], {"600000.XSHG": "示例"})
            self.assertIn("ETF 目录暂不可用", partial["note"])

    def test_hk_us_only_use_public_directories_and_recheck_market(self):
        listed = [{"symbol": "00700.HK", "name": "港股"}, {"symbol": "ABC.US", "name": "美股"}]
        with patch.object(feeds.fetch, "symbol_directory", side_effect=AssertionError()), \
                patch.object(feeds.fetch, "_fetch_hk_symbol_directory", return_value=listed), \
                patch.object(feeds.fetch, "_fetch_public_us_symbol_directory", return_value=listed):
            self.assertEqual(feeds.directory("HK")["items"], {"00700.HK": "港股"})
            self.assertEqual(feeds.directory("US")["items"], {"ABC.US": "美股"})
            with self.assertRaises(ValueError):
                feeds.directory("other")
