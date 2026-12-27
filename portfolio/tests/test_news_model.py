"""No network or Pi credentials required."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_model as client


CONFIG = dict(provider="fixture-one", baseUrl="https://news.example.org/v1", model="Model-1.0")
TOKEN = "test-only-credential"


def reply(content, finish="stop"):
    message = dict(content=content, reasoning_content="private reasoning")
    return json.dumps({"choices": [dict(message=message, finish_reason=finish)]}).encode()


class NewsModelTests(unittest.TestCase):
    def setUp(self):
        self.pi = Path(self.enterContext(TemporaryDirectory()))
        self.settings = self.pi / "news-model.json"
        self.settings.write_text(json.dumps(CONFIG))
        provider, host, model = client._settings(self.settings)
        self.enterContext(patch.multiple(client, _PI=self.pi, _PROVIDER=provider, _HOST=host, MODEL=model))
        self.set_provider()
        self.set_key(TOKEN)
        self.https = self.enterContext(patch.object(client, "HTTPSConnection"))
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = reply('{"summary":"新闻"}')

    def set_provider(self, **values):
        provider = dict({"api": "openai-completions", "baseUrl": CONFIG["baseUrl"]}, **values)
        (self.pi / "models.json").write_text(json.dumps({"providers": {"fixture-one": provider}}))

    def set_key(self, key):
        (self.pi / "auth.json").write_text(json.dumps({"fixture-one": {"key": key}, "other": {"key": TOKEN}}))

    def complete(self):
        return client.complete("只输出 JSON", "标题", max_tokens=350)

    def expect_error(self, code):
        with self.assertRaises(client.NewsModelError) as ctx:
            self.complete()
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(str(ctx.exception), code)
        self.assertIsNone(ctx.exception.__context__)

    def test_uses_pinned_endpoint_and_reloads_key(self):
        self.assertEqual(self.complete(), {"summary": "新闻"})
        self.https.assert_called_once_with("news.example.org", timeout=45)
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ("POST", "/v1/chat/completions"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(json.loads(kwargs["body"]), {
            "model": "Model-1.0", "max_tokens": 350, "stream": False,
            "messages": [{"role": "system", "content": "只输出 JSON"}, {"role": "user", "content": "标题"}],
            "thinking": {"type": "disabled"}, "response_format": {"type": "json_object"},
        })
        self.response.read.assert_called_once_with(client._MAX_BYTES + 1)
        self.conn.close.assert_called_once()
        self.set_key("rotated")
        self.response.read.return_value = reply('```json\n{"ok":true}\n```')
        self.assertEqual(self.complete(), {"ok": True})
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Authorization"], "Bearer rotated")

    def test_opt_in_requires_a_model_and_plain_https_domain(self):
        self.settings.unlink()
        self.assertEqual(client._settings(self.settings), ("", "", ""))
        for change in (dict(provider=None), dict(model="../private"), dict(model=""), dict(provider="bad name"),
                       dict(baseUrl="http://news.example.org/v1"), dict(baseUrl="https://127.0.0.1/v1"),
                       dict(baseUrl="https://user@news.example.org/v1"), dict(baseUrl="https://news.example.org:443/v1"),
                       dict(baseUrl="https://news.example.org/v1/other"), dict(baseUrl="https://news.example.org/v1?x")):
            self.settings.write_text(json.dumps({**CONFIG, **change}))
            self.assertEqual(client._settings(self.settings), ("", "", ""))
        with patch.object(client, "MODEL", ""):
            self.expect_error("configuration")
        self.https.assert_not_called()

    def test_missing_or_mismatched_pi_config_never_sends_credentials(self):
        for change in (dict(api="other"), dict(baseUrl="https://other.example.org/v1")):
            self.set_provider(**change)
            self.expect_error("configuration")
        self.set_provider()
        for key in ("", "bad\nheader", "!command", None, {}):
            self.set_key(key)
            self.expect_error("configuration")
        (self.pi / "auth.json").write_text("invalid")
        self.expect_error("configuration")
        (self.pi / "auth.json").unlink()
        self.expect_error("configuration")
        self.https.assert_not_called()

    def test_no_redirects_retries_or_provider_diagnostics(self):
        for status, code in ((301, "unavailable"), (401, "auth"), (403, "auth"), (429, "limited"), (503, "unavailable")):
            self.response.status = status
            self.expect_error(code)
        self.response.read.assert_not_called()
        self.assertEqual(self.conn.request.call_count, 5)
        self.conn.request.side_effect = TimeoutError(TOKEN)
        self.expect_error("timeout")
        self.conn.request.side_effect = OSError(TOKEN)
        self.expect_error("unavailable")

    def test_invalid_or_sensitive_model_output_is_discarded(self):
        for body in (b"private", b'{"choices":[]}', b" " * client._MAX_BYTES + reply("{}"),
                     reply("<think>private</think>{}"), reply("[]"), reply(None), reply("{}", "length"),
                     reply('{"x":NaN}'), reply(json.dumps({"echo": TOKEN})),
                     reply(r'{"echo":"\u0074est-only-credential"}')):
            self.response.read.return_value = body
            self.expect_error("invalid")
