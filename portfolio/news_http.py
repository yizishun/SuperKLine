"""Read public article pages without browser sessions or broker credentials."""

import gzip
import io
import ipaddress
import re
import socket
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import quote, urljoin, urlsplit


_MAX_BYTES = 5 * 1024 * 1024
_TIMEOUT = 20
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="news-html")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_CHARSET = re.compile(r"""charset\s*=\s*["']?([\w-]+)""", re.I)


class ArticleError(Exception):
    def __init__(self, code="article_unavailable"):
        super().__init__(code)
        self.code = code


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ArticleError()
    return remaining


def _connection(host, deadline):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses:
        raise ArticleError()
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or
                (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.scope_id))):
            raise ArticleError()

    def connect(*_):
        for family, kind, proto, _, address in addresses:
            timeout = min(7, _remaining(deadline))
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(timeout)
                sock.connect(address)
                return sock
            except OSError:
                sock.close()
        raise ArticleError()

    # Connect to a checked numeric sockaddr without a second DNS lookup. The
    # original hostname still drives Host, TLS SNI and certificate verification.
    conn = HTTPSConnection(host, timeout=_remaining(deadline))
    conn._create_connection = connect
    return conn


def _text(response, deadline, markdown):
    mime = response.getheader("Content-Type", "").lower()
    allowed = ("text/markdown",) if markdown else ("text/html", "application/xhtml+xml")
    if mime.partition(";")[0].strip() not in allowed or response.getheader("Content-Range"):
        raise ArticleError()
    if response.length and response.length > _MAX_BYTES:
        raise ArticleError("too_long")
    data = bytearray()
    while True:
        _remaining(deadline)
        chunk = response.read1(65536)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > _MAX_BYTES:
            raise ArticleError("too_long")
    if not data or response.length:
        raise ArticleError()  # Reject a premature EOF instead of analyzing a fragment.
    encoding = response.getheader("Content-Encoding", "identity").strip().lower()
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ArticleError("too_long")
    elif encoding != "identity":
        raise ArticleError()
    match = _CHARSET.search(mime) or _CHARSET.search(data[:4096].decode("ascii", "ignore"))
    charset = match[1].lower() if match else ""
    if charset in {"gb2312", "gbk", "gb18030"}:
        return data.decode("gb18030")
    if charset in {"big5", "windows-1252", "iso-8859-1"}:
        return data.decode(charset)
    return data.decode("utf-8-sig")


def _download(url, deadline):
    seen = set()
    for _ in range(5):
        if not isinstance(url, str) or len(url) > 4096 or re.search(r'[\s\\\x00-\x1f<>"\x7f]', url):
            raise ArticleError()
        url = url.partition("#")[0]
        link = urlsplit(url)
        host = link.hostname or ""
        if (url in seen or link.scheme != "https" or len(host) > 253 or not _HOST.fullmatch(host)
                or link.netloc.lower() not in (host, host + ":443")):
            raise ArticleError()
        seen.add(url)
        path = quote((link.path or "/") + ("?" + link.query if link.query else ""), safe="/?:@!$&'()*+,;=%-._~")
        chinese = host == "longbridge.com" or host.endswith(".longbridge.com")
        markdown = host == "longbridge.com" and bool(re.fullmatch(r"/zh-CN/news/[0-9]+\.md", path))
        headers = {"Accept": "text/markdown" if markdown else "text/html,application/xhtml+xml",
                   "Accept-Language": "zh-CN" if chinese else "en-US", "User-Agent": "SuperKLine/1.0"}
        with closing(_connection(host, deadline)) as conn:
            conn.request("GET", path, headers=headers)
            conn.sock.settimeout(_remaining(deadline))
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location or re.search(r"[\x00-\x1f]", location):
                        raise ArticleError()
                    url = urljoin(url, location)
                elif response.status in (401, 402, 403, 451):
                    raise ArticleError("restricted")
                elif response.status == 429:
                    raise ArticleError("article_limited")
                elif response.status == 200:
                    return url, _text(response, deadline, markdown)
                else:
                    raise ArticleError()
    raise ArticleError()


def download(url):
    # Bound the caller's wait even if the system resolver or HTTP headers stall.
    task = _POOL.submit(_download, url, time.monotonic() + _TIMEOUT)
    try:
        return task.result(timeout=_TIMEOUT)
    except ArticleError:
        raise
    except (OSError, HTTPException, EOFError, ValueError, zlib.error):
        task.cancel()
    raise ArticleError()
