"""Offline OAuth and market-data contracts. No access to a real keychain or network."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import futu_client as client


class FutuTests(unittest.TestCase):
    def setUp(self):
        self.ring = Mock()
        self.ring.get_password.return_value = None
        self.enterContext(patch.object(client, "_keyring", return_value=self.ring))
        self.auth = client.QuoteLogin()
        self.enterContext(patch.object(client, "login", self.auth))
        self.send = self.enterContext(patch.object(client, "_send"))
        client._CACHE.clear()
        self.addCleanup(client._CACHE.clear)

    def start(self):
        self.send.return_value = {"client_id": "sample"}
        url = self.auth.start("127.0.0.1:50000", "browser")
        self.assertEqual(urlsplit(url).netloc, "webapi.futunn.com")
        args = parse_qs(urlsplit(url).query)
        self.assertEqual(args["scope"], ["quote:read"])
        self.assertEqual(args["redirect_uri"], ["http://127.0.0.1:50000/futu/callback"])
        self.assertEqual(args["code_challenge_method"], ["S256"])
        self.send.return_value = dict(scope="quote:read", access_token="session",
                                      refresh_token="renew", expires_in=7200)
        return args

    def test_only_original_browser_and_matching_single_use_state(self):
        args = self.start()
        state = args["state"][0]
        for nonce, browser in (("forged", "browser"), (state, "other"), ("错", "browser")):
            with self.assertRaises(client.FutuError):
                self.auth.finish(nonce, "test", browser)
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.auth.finish(state, "test", "browser"))
        verifier = self.send.call_args.kwargs["data"]["code_verifier"]
        digest = hashlib.sha256(verifier.encode()).digest()
        self.assertEqual(args["code_challenge"][0], base64.urlsafe_b64encode(digest).decode().rstrip("="))
        with self.assertRaises(client.FutuError):
            self.auth.finish(state, "test", "browser")
        self.assertEqual(self.auth.access(), "session")
        self.assertEqual(json.loads(self.ring.set_password.call_args.args[2]),
                         dict(client_id="sample", refresh_token="renew"))

    def test_excess_scope_not_accepted_or_stored(self):
        for scope in ("quote:read trade:read", "quote:read quote:write", "", None):
            state = self.start()["state"][0]
            self.send.return_value["scope"] = scope
            with self.assertRaises(client.FutuError) as ctx:
                self.auth.finish(state, "test", "browser")
            self.assertEqual(ctx.exception.status, 403)
        self.ring.set_password.assert_not_called()

    def test_locked_keychain_only_keeps_session_in_memory(self):
        state = self.start()["state"][0]
        self.ring.set_password.side_effect = RuntimeError()
        self.assertFalse(self.auth.finish(state, "test", "browser"))
        self.assertEqual(self.auth.access(), "session")
        with self.assertRaises(client.FutuError):
            client.QuoteLogin().access()

    def test_restart_single_refresh_and_request_coalescing(self):
        self.ring.get_password.return_value = json.dumps(dict(client_id="sample", refresh_token="renew"))
        self.send.side_effect = [
            dict(scope="quote:read", access_token="updated", expires_in=7200),
            dict(ret_code=0, data=dict(quote_list=[dict(code="HK.09888")]))
        ]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: client.request("quote", "HK.09888"), range(12)))
        self.assertTrue(all(x["quote_list"][0]["code"] == "HK.09888" for x in results))
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args.kwargs["json"], {"code_list": ["HK.09888"]})
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/stock-quote")

    def test_company_reads_use_only_fixed_quote_endpoints(self):
        self.auth.finish(self.start()["state"][0], "test", "browser")
        self.send.return_value = dict(ret_code=0, data={"snapshot_list": []})
        client.request("snapshot", "US.BIDU")
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/snapshot")
        self.assertEqual(self.send.call_args.kwargs["json"], {"code_list": ["US.BIDU"]})
        client.request("valuation", "HK.09888", valuation_type=2, interval_type=6)
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/HK.09888/valuation/detail")
        self.assertEqual(self.send.call_args.kwargs["params"], {"valuation_type": 2, "interval_type": 6})

    def test_sector_routes_and_market_boundaries(self):
        for kind, code in (("plate-list", "SH"), ("owner-plate", "SH.600000"),
                           ("plate-stock", "US.AAPL"), ("plate-stock", "HK.LIST1/../orders"),
                           ("snapshots", ()), ("snapshots", ("HK.09888", "US.AAPL")),
                           ("snapshots", ("US.TEST",)*401), ("kline", "US..OTHER"),
                           ("quote", "US..SPX"), ("snapshot", "HK.800000")):
            with self.assertRaises(client.FutuError):
                client.request(kind, code)
        self.send.assert_not_called()
        self.auth.finish(self.start()["state"][0], "test", "browser")
        self.send.return_value = dict(ret_code=0, data={}, pagination={"has_more": False})
        client.request("owner-plate", "US.BIDU")
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/US.BIDU/owner-plate")
        client.request("plate-list", "US")
        self.assertEqual(self.send.call_args.kwargs["params"], {"market": "US", "plate_class": "INDUSTRY"})
        result = client.request("plate-stock", "HK.LIST23360", next_key="next")
        self.assertEqual(self.send.call_args.kwargs["params"],
                         {"plate_code": "HK.LIST23360", "limit": 1000, "next_key": "next"})
        self.assertFalse(result["pagination"]["has_more"])
        client.request("snapshots", ("HK.LIST1", "HK.LIST2"))
        self.assertEqual(self.send.call_args.kwargs["json"]["code_list"], ["HK.LIST1", "HK.LIST2"])
        for code in ("HK.LIST1", "US.LIST2004", "HK.800000", "US..SPX"):
            client.request("kline", code, ktype=2, autype=0, num=280)
            self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/" + code + "/cur-kline")

    def test_etf_endpoints_restrict_query_and_page_keys(self):
        self.auth.finish(self.start()["state"][0], "test", "browser")
        self.send.return_value = dict(ret_code=0, data={"items":[]}, pagination={"completed":True})
        for kind, tail in (("etf-top","top-holdings"), ("etf-distribution","investment-distribution")):
            client.request(kind, "HK.03067")
            self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/HK.03067/etf/" + tail)
        client.request("etf-search", "恒生科技", ignored="ignored")
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/search-quote")
        self.assertEqual(self.send.call_args.kwargs["params"], {"keyword":"恒生科技", "page_size":48})
        result = client.request("related-etf", "US.BIDU", page_flag="100", ignored="ignored")
        self.assertTrue(result["pagination"]["completed"])
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/US.BIDU/related-etf")
        self.assertEqual(self.send.call_args.kwargs["params"], {"page_flag":"100","page_size":100})
        with self.assertRaises(client.FutuError):
            client.request("etf-search", "x"*100)
        with self.assertRaises(client.FutuError):
            client.request("related-etf", "US.BIDU", page_flag="x"*21)

    def test_expired_access_retries_only_once(self):
        self.auth.finish(self.start()["state"][0], "test", "browser")
        self.send.side_effect = [client.FutuError("expired", 401),
                                 dict(scope="quote:read", access_token="fresh", expires_in=7200),
                                 dict(ret_code=0, data={"kline_list": []}, pagination={"has_more": False})]
        reply = client.request("history-kline", "US.BIDU", ktype=6, num=370)
        self.assertFalse(reply["pagination"]["has_more"])
        self.assertEqual(self.send.call_args.kwargs["params"], dict(ktype=6, num=370))
        self.assertEqual(self.send.call_args.kwargs["headers"]["Authorization"], "Bearer fresh")
        self.assertEqual(self.send.call_count, 5)

    def test_no_mainland_index_or_arbitrary_endpoint(self):
        for symbol in ("000001.XSHE", "000001.XSHG", "100.HSI", "BAD/.US", "../trade.US"):
            with self.assertRaises(client.FutuError):
                client.market_code(symbol)
        self.assertEqual(client.market_code("BRK.B.US"), "US.BRK.B")
        with self.assertRaises(client.FutuError):
            client.request("account", "US.AAPL")
        with self.assertRaises(client.FutuError):
            client.request("quote", "SH.600000")
        self.send.assert_not_called()

    def test_endpoint_allowlist_does_not_forward_internal_data(self):
        self.auth.finish(self.start()["state"][0], "test", "browser")
        self.send.return_value = dict(ret_code=0, data=[])
        client.request("order-book", "HK.09888", num=10)
        self.assertEqual(self.send.call_args.kwargs["json"], {"code": "HK.09888", "num": 10})
        client.request("kline", "US.AAPL", ktype=2, autype=0, num=60)
        self.assertEqual(self.send.call_args.args[0], "/api/v1.0/quote/US.AAPL/cur-kline")
        self.send.return_value = dict(ret_code=-9, ret_msg="private diagnostic")
        with self.assertRaises(client.FutuError) as ctx:
            client.request("rt-data", "US.AAPL")
        self.assertNotIn("private", str(ctx.exception))
        self.assertEqual(ctx.exception.status, 403)
