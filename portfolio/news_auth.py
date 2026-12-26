"""Read-only news credentials for the loopback panel. Never expose them to the chart."""

import base64
import hashlib
import json
import re
import secrets
import threading
import time
from urllib.parse import urlencode

BASE = "https://openapi.longbridge.com"
CALLBACK = "/news/callback"
SERVICE = "SuperKLine Portfolio · News"
PROVIDERS = ("longbridge", "finnhub")


class AuthError(ValueError):
    def __init__(self, message, state="error"):
        super().__init__(message)
        self.state = state


def _keyring():
    from keyring.backends.macOS import Keyring
    return Keyring()


def _oauth(endpoint, **kwargs):
    import httpx
    try:
        res = httpx.post(BASE + "/oauth2/" + endpoint, **kwargs, timeout=10,
                         follow_redirects=False, trust_env=False)
        if endpoint == "token" and res.status_code in (400, 401, 403):
            raise AuthError("长桥授权已失效，请重新连接。", "expired")
        if not res.is_success:
            raise AuthError("长桥授权服务暂时不可用，请稍后重试。")
        data = res.json()
    except AuthError:
        raise
    except (httpx.HTTPError, ValueError, RecursionError):
        raise AuthError("无法连接长桥授权服务，请稍后重试。") from None
    if not isinstance(data, dict):
        raise AuthError("长桥授权响应不完整。")
    return data


def _token(value):
    return isinstance(value, str) and 0 < len(value) <= 16384 and value.isascii() and value.isprintable() and " " not in value


def _exchange(client_id, **params):
    data = _oauth("token", data={"client_id": client_id, **params})
    # Longbridge's basic data access needs no optional scopes. Decline additional
    # permissions even when the user left the watchlist checkbox on by accident.
    if data.get("scope") not in (None, "", []):
        raise AuthError("仅需基础数据。请重新授权，取消自选股、账户和交易等可选权限。", "forbidden")
    access, refresh = data.get("access_token"), data.get("refresh_token") or params.get("refresh_token")
    ttl = data.get("expires_in")
    if not (_token(access) and _token(refresh) and type(ttl) is int and ttl > 0):
        raise AuthError("长桥未返回完整的授权，请重新连接。")
    return dict(client_id=client_id, access=access, refresh=refresh, expires=time.time() + ttl)


class NewsCredentials:
    def __init__(self):
        self.locks = {p: threading.Lock() for p in PROVIDERS}
        self.sessions = {}
        self.pending = None
        self.client = None

    def _load(self, provider):
        if provider not in self.sessions:
            try:
                saved = _keyring().get_password(SERVICE, provider)
                data = json.loads(saved) if saved else {}
            except Exception:
                raise AuthError("无法读取本机钥匙串，请解锁后重试。") from None
            fields = ("key",) if provider == "finnhub" else ("client_id", "refresh")
            if not isinstance(data, dict) or data and not all(_token(data.get(k)) for k in fields):
                raise AuthError("本机凭证不可用，请重新连接。", "expired")
            self.sessions[provider] = {key: data[key] for key in fields if key in data}
        return self.sessions[provider]

    def _save(self, provider, session):
        fields = ("key",) if provider == "finnhub" else ("client_id", "refresh")
        try:
            _keyring().set_password(SERVICE, provider, json.dumps({k: session[k] for k in fields}))
        except Exception:
            session["temporary"] = True
        self.sessions[provider] = session
        return not session.get("temporary")

    def save_finnhub(self, key):
        if not isinstance(key, str) or not re.fullmatch("[A-Za-z0-9_-]{20,96}", key):
            raise AuthError("请填写完整的 Finnhub API Key。")
        with self.locks["finnhub"]:
            # Verify before replacing an existing key. Do not put it in the URL.
            import httpx
            try:
                res = httpx.get("https://finnhub.io/api/v1/news", params={"category": "general"},
                                headers={"X-Finnhub-Token": key}, trust_env=False, timeout=10,
                                follow_redirects=False)
                if res.status_code in (401, 403):
                    raise AuthError("Finnhub 拒绝了这个 API Key，请检查后重试。")
                if res.status_code == 429:
                    raise AuthError("Finnhub 请求过于频繁，请稍后重试。")
                if not res.is_success or not isinstance(res.json(), list):
                    raise AuthError("暂时无法验证 Finnhub，未保存新密钥。")
            except AuthError:
                raise
            except (httpx.HTTPError, ValueError, RecursionError):
                raise AuthError("暂时无法验证 Finnhub，请检查网络。") from None
            return self._save("finnhub", {"key": key})

    def start(self, host, browser):
        redirect = "http://" + host + CALLBACK
        with self.locks["longbridge"]:
            if not self.client or self.client[0] != redirect:
                client_id = _oauth("register", json={
                    "client_name": "SuperKLine News", "redirect_uris": [redirect],
                    "response_types": ["code"], "grant_types": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_method": "none",
                }).get("client_id")
                if not _token(client_id):
                    raise AuthError("无法初始化长桥授权。")
                self.client = (redirect, client_id)
            state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
            self.pending = (state, browser, verifier, time.monotonic() + 900)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
            return BASE + "/oauth2/authorize?" + urlencode({
                "response_type": "code", "client_id": self.client[1], "redirect_uri": redirect,
                "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            })

    def finish(self, state, browser, code):
        with self.locks["longbridge"]:
            if (not self.pending or not state.isascii() or not browser.isascii()
                    or not secrets.compare_digest(self.pending[0], state)
                    or not secrets.compare_digest(self.pending[1], browser)
                    or time.monotonic() >= self.pending[3]):
                raise AuthError("本次授权已失效，请在原浏览器重新连接。")
            verifier = self.pending[2]
            self.pending = None
            if not _token(code):
                raise AuthError("长桥授权未完成。")
            redirect, client = self.client
            session = _exchange(client, grant_type="authorization_code", code=code,
                                code_verifier=verifier, redirect_uri=redirect)
            return self._save("longbridge", session)

    def status(self):
        result = {}
        for provider, lock in self.locks.items():
            with lock:
                try:
                    data = self._load(provider)
                    result[provider] = ("missing" if not data else "expired" if data.get("invalid")
                                        else "temporary" if data.get("temporary") else "connected")
                except AuthError as exc:
                    result[provider] = exc.state
        return result

    def disconnect(self, provider):
        with self.locks[provider]:
            try:
                ring = _keyring()
                if ring.get_password(SERVICE, provider) is not None:
                    ring.delete_password(SERVICE, provider)
            except Exception:
                raise AuthError("无法移除钥匙串中的凭证，请解锁后重试。") from None
            self.sessions[provider] = {}
            if provider == "longbridge":
                self.pending = None

    def credential(self, provider):
        with self.locks[provider]:
            data = self._load(provider)
            if not data:
                return ""
            if data.get("invalid"):
                raise AuthError("请重新连接资讯源。", "expired")
            if provider == "finnhub":
                return data["key"]
            if data.get("expires", 0) < time.time() + 90:
                try:
                    fresh = _exchange(data["client_id"], grant_type="refresh_token", refresh_token=data["refresh"])
                except AuthError as exc:
                    if exc.state in ("expired", "forbidden"):
                        data["invalid"] = True
                    raise
                if fresh["refresh"] != data["refresh"] or data.get("temporary"):
                    self._save(provider, fresh)
                else:
                    self.sessions[provider] = fresh
                data = fresh
            return data["access"]

    def invalidate(self, provider, token):
        with self.locks[provider]:
            data = self.sessions.get(provider, {})
            if provider == "longbridge" and data.get("access") == token:
                data.pop("expires", None)
            elif provider == "finnhub" and data.get("key") == token:
                data["invalid"] = True


login = NewsCredentials()


def credential(provider):
    return login.credential(provider)


def invalidate(provider, token):
    login.invalidate(provider, token)
