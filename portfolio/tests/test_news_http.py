"""Exercise HTTP parsing and TLS targets using only fake sockets."""

import gzip
import io
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import news_http as http


URL = "https://news.longbridge.com/story?id=123#section"


def address(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443)


def response(status=200, body=b"<html>Article</html>", headers="", mime="text/html"):
    return io.BytesIO((f"HTTP/1.1 {status} Status\r\n{headers}Content-Type: {mime}\r\n\r\n").encode() + body)


class NewsHTTPTests(unittest.TestCase):
    def setUp(self):
        network = self.enterContext(patch.object(http, "socket", SOCK_STREAM=socket.SOCK_STREAM))
        self.resolve = network.getaddrinfo
        self.resolve.return_value = [address("1.1.1.1")]
        self.sock = network.socket.return_value
        self.wrap = self.enterContext(patch("ssl.SSLContext.wrap_socket"))
        self.stream = self.wrap.return_value
        self.stream.makefile.return_value = response()

    def reject(self, url=URL, code="article_unavailable"):
        with self.assertRaises(http.ArticleError) as ctx:
            http.download(url)
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(str(ctx.exception), code)
        self.assertIsNone(ctx.exception.__context__)

    def test_public_address_is_pinned_and_redirect_has_no_cookies_or_referer(self):
        target = "https://paper.example.com/a?query=abc"
        self.stream.makefile.side_effect = [
            response(302, headers=f"Location: {target}\r\nSet-Cookie: private=yes\r\n"),
            response(body="报道正文".encode()),
        ]
        self.resolve.side_effect = [[address("1.1.1.1")], [address("8.8.8.8")]]
        self.assertEqual(http.download(URL), (target, "报道正文"))
        self.assertEqual([call.args[0] for call in self.sock.connect.call_args_list],
                         [("1.1.1.1", 443), ("8.8.8.8", 443)])
        self.assertEqual([call.kwargs["server_hostname"] for call in self.wrap.call_args_list],
                         ["news.longbridge.com", "paper.example.com"])
        first, second = [call.args[0] for call in self.stream.sendall.call_args_list]
        self.assertIn(b"GET /story?id=123 HTTP/1.1", first)
        self.assertIn(b"Accept-Language: zh-CN", first)
        self.assertIn(b"Host: paper.example.com", second)
        self.assertIn(b"Accept-Language: en-US", second)
        for word in (b"Cookie", b"Authorization", b"Referer", b"longbridge"):
            self.assertNotIn(word, second)

    def test_invalid_destinations_do_not_resolve(self):
        for url in ("http://news.example.com", "https://user@news.example.com", "https://127.0.0.1",
                    "https://[::1]", "https://1.1.1.1", "https://a.example.com:8443", "file:///private",
                    "https://news.example.com\\@bad.example", "https://news.example.com/\r\nX:unsafe", None):
            self.reject(url)
        self.resolve.assert_not_called()

    def test_markdown_only_for_longbridge_article_paths(self):
        url = "https://longbridge.com/zh-CN/news/123.md"
        self.stream.makefile.return_value = response(body=b"# Article", mime="text/markdown; charset=UTF-8")
        self.assertEqual(http.download(url), (url, "# Article"))
        self.assertIn(b"Accept: text/markdown", self.stream.sendall.call_args.args[0])
        for wrong in (url.replace("longbridge.com", "other.org"), url.replace("news", "other")):
            self.stream.makefile.return_value = response(mime="text/markdown")
            self.reject(wrong)
        self.stream.makefile.return_value = response()
        self.reject(url)

    def test_mixed_dns_and_private_redirects_never_connect(self):
        for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "224.0.0.1", "::1",
                   "fe80::1", "fc00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1"):
            self.resolve.return_value = [address("1.1.1.1"), address(ip)]
            self.reject()
        self.sock.connect.assert_not_called()
        self.resolve.side_effect = [[address("8.8.8.8")], [address("192.168.1.1")]]
        self.stream.makefile.return_value = response(302, headers="Location: https://private.example/\r\n")
        self.reject()
        self.sock.connect.assert_called_once_with(("8.8.8.8", 443))

    def test_loop_downgrade_and_too_many_hops(self):
        for location in ("#again", "http://insecure.example/news"):
            self.stream.makefile.return_value = response(301, headers=f"Location: {location}\r\n")
            self.reject()
        self.stream.makefile.side_effect = [response(307, headers=f"Location: /next{i}\r\n") for i in range(5)]
        self.reject()
        self.assertEqual(self.sock.connect.call_count, 7)

    def test_limited_restricted_invalid_partial_and_timeout_errors(self):
        for code, expected in ((401, "restricted"), (402, "restricted"), (403, "restricted"),
                               (451, "restricted"), (429, "article_limited"), (206, "article_unavailable")):
            self.stream.makefile.return_value = response(code, body=b"private")
            self.reject(code=expected)
        for headers in ("Content-Type: application/json\r\n", "Content-Length: 1000\r\n",
                        "Content-Range: bytes 0-15/100\r\n"):
            self.stream.makefile.return_value = response(headers=headers)
            self.reject()
        self.resolve.side_effect = TimeoutError("private diagnostic")
        self.reject()

    def test_declared_actual_and_inflated_size_limits_and_chinese_decoding(self):
        text = '<meta charset="GB2312">中文'
        self.stream.makefile.return_value = response(body=gzip.compress(text.encode("gbk")),
                                                     headers="Content-Encoding: gzip\r\n")
        self.assertEqual(http.download(URL)[1], text)
        with patch.object(http, "_MAX_BYTES", 100):
            for item in (response(headers="Content-Length: 101\r\n"), response(body=b"a"*101),
                         response(body=gzip.compress(b"a"*101), headers="Content-Encoding: gzip\r\n")):
                self.stream.makefile.return_value = item
                self.reject(code="too_long")
