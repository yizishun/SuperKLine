"""Offline checks. No real account, network, browser or macOS Keychain."""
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
import news_auth as auth


class NewsLoginTests(unittest.TestCase):
    def setUp(self):
        self.ring = Mock()
        self.ring.get_password.return_value = None
        self.enterContext(patch.object(auth, "_keyring", return_value=self.ring))
        self.send = auth._oauth
        self.oauth = self.enterContext(patch.object(auth, "_oauth"))
        self.login = auth.NewsCredentials()

    def start(self):
        self.oauth.return_value = {"client_id": "app"}
        url = urlsplit(self.login.start("127.0.0.1:50000", "browser"))
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "openapi.longbridge.com", "/oauth2/authorize"))
        args = parse_qs(url.query)
        self.assertNotIn("scope", args)
        self.assertEqual(args["redirect_uri"], ["http://127.0.0.1:50000/news/callback"])
        self.assertEqual(args["code_challenge_method"], ["S256"])
        self.oauth.return_value = {"access_token": "public-data", "refresh_token": "fresh", "expires_in": 7200}
        return args

    def test_browser_binding_one_use_state_and_persistence(self):
        args = self.start()
        state = args["state"][0]
        for nonce, cookie in (("invalid", "browser"), (state, ""), (state, "other"), ("…", "browser")):
            with self.assertRaises(auth.AuthError):
                self.login.finish(nonce, cookie, "dummy")
        self.assertEqual(self.oauth.call_count, 1)
        self.assertTrue(self.login.finish(state, "browser", "dummy"))
        submitted = self.oauth.call_args.kwargs["data"]
        verifier = submitted["code_verifier"].encode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).decode().rstrip("=")
        self.assertEqual(args["code_challenge"], [challenge])
        self.assertEqual(self.login.credential("longbridge"), "public-data")
        with self.assertRaises(auth.AuthError):
            self.login.finish(state, "browser", "dummy")
        self.assertEqual(json.loads(self.ring.set_password.call_args.args[-1]),
                         {"client_id": "app", "refresh": "fresh"})
        self.assertEqual(self.login.status(), {"longbridge": "connected", "finnhub": "missing"})

    def test_no_optional_permissions_or_partial_tokens_saved(self):
        for extra in ({"scope": "watchlist"}, {"scope": "6 10"}, {"scope": "trade.write"},
                      {"refresh_token": ""}, {"access_token": "bad\nheader"}, {"expires_in": -1}):
            state = self.start()["state"][0]
            self.oauth.return_value.update(extra)
            with self.assertRaises(auth.AuthError):
                self.login.finish(state, "browser", "dummy")
        self.ring.set_password.assert_not_called()

    def test_refresh_serialized_and_rotated_after_restart(self):
        self.ring.get_password.return_value = json.dumps({"client_id": "app", "refresh": "old"})
        self.oauth.return_value = {"access_token": "one", "refresh_token": "new", "expires_in": 3600}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.login.credential, ["longbridge"] * 8))
        self.assertEqual(results, ["one"] * 8)
        self.oauth.assert_called_once_with("token", data={"client_id": "app", "grant_type": "refresh_token",
                                                        "refresh_token": "old"})
        self.assertEqual(json.loads(self.ring.set_password.call_args.args[-1])["refresh"], "new")
        self.login.invalidate("longbridge", "obsolete")
        self.assertEqual(self.login.credential("longbridge"), "one")
        self.login.invalidate("longbridge", "one")
        self.oauth.return_value = {"access_token": "two", "expires_in": 7200}
        self.assertEqual(self.login.credential("longbridge"), "two")
        self.assertEqual(self.oauth.call_args.kwargs["data"]["refresh_token"], "new")

    def test_disconnect_clears_pending_and_only_removes_chosen_provider(self):
        state = self.start()["state"][0]
        self.ring.get_password.return_value = "saved"
        self.login.disconnect("longbridge")
        self.ring.delete_password.assert_called_once_with(auth.SERVICE, "longbridge")
        with self.assertRaises(auth.AuthError):
            self.login.finish(state, "browser", "dummy")
        self.assertEqual(self.login.credential("longbridge"), "")

    def test_finnhub_validates_before_replacing_and_never_persists_plaintext_on_disk(self):
        vendor = Mock()
        self.enterContext(patch.dict(sys.modules, {"httpx":vendor}))
        key = "synthetic-read-only-key"
        result = vendor.get.return_value
        result.status_code, result.json.return_value = 200, []
        self.assertTrue(self.login.save_finnhub(key))
        vendor.get.assert_called_once_with("https://finnhub.io/api/v1/news", params={"category": "general"},
                                          headers={"X-Finnhub-Token": key}, trust_env=False, timeout=10,
                                          follow_redirects=False)
        result.status_code = 401
        with self.assertRaises(auth.AuthError):
            self.login.save_finnhub("rejected-credential-test")
        self.assertEqual(self.login.credential("finnhub"), key)
        self.login.invalidate("finnhub", key)
        with self.assertRaises(auth.AuthError):
            self.login.credential("finnhub")
        result.status_code = 200
        self.ring.set_password.side_effect = OSError()
        self.assertFalse(self.login.save_finnhub(key))
        self.assertEqual(self.login.status()["finnhub"], "temporary")
        self.assertEqual(auth.NewsCredentials().credential("finnhub"), "")

    def test_authentication_errors_are_redacted(self):
        vendor = Mock()
        vendor.HTTPError = OSError
        self.enterContext(patch.dict(sys.modules, {"httpx":vendor}))
        vendor.post.return_value.status_code = 400
        vendor.post.return_value.text = "untrusted token in response"
        with self.assertRaises(auth.AuthError) as ctx:
            self.send("token", data={})
        self.assertEqual(ctx.exception.state, "expired")
        self.assertNotIn("untrusted", str(ctx.exception))
        self.assertFalse(vendor.post.call_args.kwargs["follow_redirects"])
