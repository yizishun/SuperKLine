"""Server-only access to a locally selected Pi chat provider."""

import json
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from pathlib import Path

from holdings import HOME

_PI = Path.home() / ".pi" / "agent"
_MAX_BYTES = 256 * 1024


def _settings(path):
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        provider, model = config["provider"], config["model"]
        url = re.fullmatch(r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})/v1",
                           config["baseUrl"])
        if (url and len(url[1]) <= 253 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", provider)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", model)):
            return provider, url[1], model
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        pass
    return "", "", ""


_PROVIDER, _HOST, MODEL = _settings(HOME / "news-model.json")


class NewsModelError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _credential():
    # Only send a key for this exact provider and API. Never execute a Pi key
    # command, follow a configured endpoint elsewhere or persist a second copy.
    if not MODEL:
        raise NewsModelError("configuration")
    try:
        provider = json.loads((_PI / "models.json").read_text(encoding="utf-8"))["providers"][_PROVIDER]
        if provider["api"] == "openai-completions" and provider["baseUrl"] == f"https://{_HOST}/v1":
            key = json.loads((_PI / "auth.json").read_text(encoding="utf-8"))[_PROVIDER]["key"]
            if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._~+/-]{1,4096}=*", key) and len(key) <= 4096:
                return key
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        pass
    raise NewsModelError("configuration")


def available():
    """Check local configuration before reserving a background call."""
    try:
        _credential()
    except NewsModelError:
        return False
    return True


def _decode(body, key):
    if len(body) > _MAX_BYTES or key.encode() in body:
        raise NewsModelError("invalid")
    try:
        choice = json.loads(body.decode("utf-8"))["choices"][0]
        # Ignore reasoning_content and all other provider metadata.
        content = choice["message"]["content"]
        if choice["finish_reason"] == "stop" and isinstance(content, str):
            content = content.strip()
            if content.startswith("```") and content.endswith("```"):
                content = re.sub(r"^```(?:json)?", "", content[:-3], flags=re.I)
            data = json.loads(content)
            clean = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            if isinstance(data, dict) and key.encode() not in clean:
                return data
    except (IndexError, KeyError, ValueError, TypeError, RecursionError):
        pass
    raise NewsModelError("invalid")


def complete(system: str, prompt: str, *, max_tokens: int) -> dict:
    key = _credential()
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "max_tokens": max_tokens, "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"}, "stream": False,
    }).encode("utf-8")
    try:
        with closing(HTTPSConnection(_HOST, timeout=45)) as conn:
            conn.request("POST", "/v1/chat/completions", body=body, headers={
                "Content-Type": "application/json", "Authorization": "Bearer " + key,
            })
            with conn.getresponse() as response:
                if response.status != 200:
                    code = {401: "auth", 403: "auth", 429: "limited"}.get(response.status, "unavailable")
                    raise NewsModelError(code)
                return _decode(response.read(_MAX_BYTES + 1), key)
    except TimeoutError:
        code = "timeout"
    except (OSError, HTTPException, ValueError):
        code = "unavailable"
    # Discard provider diagnostics, including the original exception chain.
    raise NewsModelError(code)
