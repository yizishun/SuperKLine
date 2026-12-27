"""Read-only Futu market data and news. No broker account access."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from urllib.parse import urlencode

BASE = "https://webapi.futunn.com"
CALLBACK = "/futu/callback"
SERVICE = "SuperKLine Portfolio · Futu"
SCOPE = "quote:read"
LOGIN = "请在持仓面板连接富途，只勾选「查询行情」后再试。"
_CODE = re.compile(r"(?:HK\.[0-9]{5}|US\.[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*)")
_PLATE = re.compile(r"(?:HK|US)\.LIST[0-9]{1,12}")


class FutuError(ValueError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def market_code(symbol):
    ticker, _, market = symbol.rpartition(".")
    value = f"{market}.{ticker}"
    if len(value) > 28 or not _CODE.fullmatch(value):
        raise FutuError("仅支持港美股股票和 ETF。", 400)
    return value


def _send(path, **options):
    # Only fixed HTTPS endpoints. Never forward Authorization to a redirected URL,
    # or pass a vendor error body, auth code, or token into a chart or log.
    import httpx
    try:
        response = httpx.request("GET" if "params" in options else "POST",
                                 BASE + path, timeout=7, follow_redirects=False, **options)
        if response.status_code == 401 or (path == "/oauth2/token" and response.status_code == 400):
            raise FutuError(LOGIN, 401)
        if response.status_code == 429:
            raise FutuError("富途请求过于频繁，稍后重试。", 429)
        if response.status_code == 403:
            raise FutuError("当前富途账号暂无此项权限。", 403)
        if not response.is_success:
            raise FutuError("富途服务暂时不可用，请稍后重试。")
        if path == "/api/v1.0/news/search":
            token = options["headers"]["Authorization"].removeprefix("Bearer ")
            if len(response.content) > 5 * 1024 * 1024 or token.encode() in response.content:
                raise FutuError("富途资讯响应异常。")
        doc = response.json()
    except (httpx.HTTPError, json.JSONDecodeError, UnicodeError):
        raise FutuError("无法连接富途，请检查网络后重试。") from None
    if not isinstance(doc, dict):
        raise FutuError("富途返回格式异常。")
    return doc


def _keyring():
    # Dedicated Keychain item. Don't use the user's CLI credentials or fall
    # back to an unencrypted token file when a keychain isn't available.
    from keyring.backends.macOS import Keyring
    return Keyring()


class QuoteLogin:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending = None
        self._client = None
        self._session = None
        self._loaded = False

    def start(self, host, browser):
        redirect = "http://" + host + CALLBACK
        with self._lock:
            if not self._client or self._client[0] != redirect:
                doc = _send("/oauth2/register", json={
                    "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_method": "none", "response_types": ["code"],
                    "client_name": "SuperKLine Portfolio",
                })
                client_id = doc.get("client_id")
                if not isinstance(client_id, str) or not client_id:
                    raise FutuError("富途授权初始化失败，请稍后重试。")
                self._client = (redirect, client_id)
            state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
            self._pending = (state, verifier, time.monotonic() + 900, browser)
            return BASE + "/oauth2/authorize/confirm?" + urlencode({
                "client_id": self._client[1], "response_type": "code", "redirect_uri": redirect,
                "scope": SCOPE, "state": state, "code_challenge_method": "S256", "code_challenge": challenge,
            })

    @staticmethod
    def _exchange(client_id, **params):
        doc = _send("/oauth2/token", data={"client_id": client_id, **params})
        scope = doc.get("scope")
        if not isinstance(scope, str) or set(scope.split()) != {SCOPE}:
            raise FutuError("请重新连接，仅勾选行情读取权限，不勾选自选、账户或交易权限。", 403)
        access = doc.get("access_token")
        refresh = doc.get("refresh_token") or params.get("refresh_token")
        expires = doc.get("expires_in")
        if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh
                and isinstance(expires, int) and expires > 0):
            raise FutuError("富途授权信息不完整，请重新连接。", 401)
        return dict(client_id=client_id, refresh_token=refresh, access_token=access,
                    expires=time.time() + expires)

    def finish(self, state, code, browser):
        with self._lock:
            if (not self._pending or not state.isascii() or not browser.isascii()
                    or not secrets.compare_digest(self._pending[3], browser)
                    or not secrets.compare_digest(self._pending[0], state)
                    or time.monotonic() > self._pending[2]):
                raise FutuError("授权已失效，请从持仓面板重新连接。", 400)
            verifier = self._pending[1]
            self._pending = None
            if not code:
                raise FutuError("未完成富途授权。", 400)
            redirect, client_id = self._client
            self._session = self._exchange(client_id, grant_type="authorization_code", code=code,
                                           redirect_uri=redirect, code_verifier=verifier)
            self._loaded = True
            try:
                _keyring().set_password(SERVICE, SCOPE, json.dumps({
                    "client_id": client_id, "refresh_token": self._session["refresh_token"],
                }))
            except Exception:
                return False
            return True

    def access(self, expired=None):
        with self._lock:
            if not self._loaded:
                self._loaded = True
                try:
                    saved = json.loads(_keyring().get_password(SERVICE, SCOPE) or "{}")
                    if all(isinstance(saved.get(k), str) and saved[k] for k in ("client_id", "refresh_token")):
                        self._session = dict(client_id=saved["client_id"], refresh_token=saved["refresh_token"])
                except Exception:
                    pass
            session = self._session
            if not session:
                raise FutuError(LOGIN, 401)
            if expired == session.get("access_token") or session.get("expires", 0) < time.time() + 90:
                try:
                    self._session = self._exchange(session["client_id"], grant_type="refresh_token",
                                                    refresh_token=session["refresh_token"])
                except FutuError as exc:
                    if exc.status in (401, 403):
                        self._session = None
                    raise
            return self._session["access_token"]


login = QuoteLogin()
_CACHE = OrderedDict()
_LOCK = threading.Lock()
_STRIPES = [threading.Lock() for _ in range(32)]


def _read(kind, code, params):
    if kind in ("quote", "snapshot"):
        path = "stock-quote" if kind == "quote" else "snapshot"
        options = {"json": {"code_list": [code]}}
    elif kind == "snapshots":
        path, options = "snapshot", {"json": {"code_list": list(code)}}
    elif kind == "owner-plate":
        path, options = code + "/owner-plate", {"params": {}}
    elif kind in ("etf-search", "stock-search"):
        path, options = "search-quote", {"params": {"keyword": code, "page_size": 48}}
    elif kind in ("etf-top", "etf-distribution"):
        section = "top-holdings" if kind == "etf-top" else "investment-distribution"
        path, options = code + "/etf/" + section, {"params": {}}
    elif kind == "related-etf":
        query = {"page_size": 100}
        if "page_flag" in params:
            flag = params["page_flag"]
            if not isinstance(flag, str) or not 0 < len(flag.encode()) <= 20:
                raise FutuError("无效的 ETF 分页参数。", 400)
            query["page_flag"] = flag
        path, options = code + "/related-etf", {"params": query}
    elif kind == "plate-list":
        path, options = kind, {"params": {"market": code, "plate_class": "INDUSTRY"}}
    elif kind == "plate-stock":
        query = {"plate_code": code, "limit": 1000}
        if "next_key" in params:
            query["next_key"] = params["next_key"]
        path, options = kind, {"params": query}
    elif kind == "valuation":
        path, options = code + "/valuation/detail", {"params": params}
    elif kind == "order-book":
        path, options = "order-book", {"json": {"code": code, "num": params["num"]}}
    elif kind in ("rt-data", "history-kline", "kline"):
        path = code + "/" + ("cur-kline" if kind == "kline" else kind)
        options = {"params": params}
    else:
        raise FutuError("不支持的富途行情请求。", 400)
    response = _authorized("/api/v1.0/quote/" + path, **options)
    data = response.get("data")
    if kind in ("history-kline", "plate-stock", "related-etf"):
        return {"data": data or {}, "pagination": response.get("pagination") or {}}
    if not isinstance(data, (list, dict)):
        raise FutuError("富途未返回有效行情。")
    return data


def _authorized(path, **options):
    token = login.access()
    for attempt in range(2):
        try:
            response = _send(path, headers={"Authorization": "Bearer " + token}, **options)
            break
        except FutuError as exc:
            if exc.status != 401 or attempt:
                raise
            token = login.access(expired=token)
    status = response.get("ret_code")
    if status == -9:
        raise FutuError("当前富途账号没有此项行情权限。", 403)
    if status == -10:
        raise FutuError("富途暂无该标的对应时段的数据。", 404)
    if status == -11:
        raise FutuError("富途请求过于频繁，稍后重试。", 429)
    if status != 0:
        raise FutuError("富途未能返回行情，请检查标的和可用额度后重试。")
    return response


def news_search(name):
    """WebAPI news.search returns HTML alongside each result. Never put it in the quote cache."""
    if not isinstance(name, str) or not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9＊* .&+-]{2,32}", name):
        raise FutuError("无效的资讯关键词。", 400)
    response = _authorized("/api/v1.0/news/search", params={
        "keyword": name, "lang": "zh-CN", "news_type": "POST", "sort_type": "TIME", "page_size": 50,
    })
    data = response.get("data")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) > 50:
        raise FutuError("富途未返回有效的资讯列表。")
    return items


def _allowed(kind, code):
    if kind == "stock-search":
        return isinstance(code, str) and bool(re.fullmatch("[0-9]{6}", code))
    if kind == "etf-search":
        return (isinstance(code, str) and 1 <= len(code) <= 60 and code.isprintable()
                and all(char.isalnum() or char in " .-&/" for char in code))
    if kind == "snapshots":
        return (isinstance(code, tuple) and 1 <= len(code) <= 400
                and all(isinstance(c, str) and len(c) <= 28 and (_CODE.fullmatch(c) or _PLATE.fullmatch(c))
                        and c[:2] == code[0][:2] for c in code))
    if not isinstance(code, str) or len(code) > 28:
        return False
    if kind == "plate-list":
        return code in ("HK", "US")
    if kind == "plate-stock":
        return bool(_PLATE.fullmatch(code))
    if kind == "kline" and (code in ("HK.800000", "US..SPX") or _PLATE.fullmatch(code)):
        return True
    return bool(_CODE.fullmatch(code))


def request(kind, code, **params):
    """Coalesce simultaneous requests. Values are read-only, bounded and memory-only."""
    if not _allowed(kind, code):
        raise FutuError("无效的港美股代码。", 400)
    if kind == "snapshots":
        # Hundreds of raw snapshots can be several MB. Cache compact sector rows instead.
        return _read(kind, code, params)
    key = (kind, code, tuple(sorted(params.items())))
    with _STRIPES[hash(key) % len(_STRIPES)]:
        with _LOCK:
            entry = _CACHE.get(key)
            if entry and time.monotonic() < entry[0]:
                return entry[1]
        body = _read(kind, code, params)
        ttl = 2 if kind in ("quote", "order-book") else 10
        with _LOCK:
            _CACHE[key] = (time.monotonic() + ttl, body)
            _CACHE.move_to_end(key)
            if len(_CACHE) > 96:
                _CACHE.popitem(last=False)
        return body
