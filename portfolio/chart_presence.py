"""Short-lived, process-local observations of the portfolio chart, never its account."""

import re
import time
from threading import Lock


TTL = 25  # Two missed eight-second reports, plus scheduling jitter.
RECENT = 5 * 60  # Only break ties between live windows for a short time.
_tabs = {}
_lock = Lock()


def _number(value, low=1, high=10_000_000_000):
    if type(value) is not int or not low <= value <= high:
        raise ValueError
    return value


def _field(data, key, pattern):
    value = data.get(key)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError
    return value


def _view(data):
    # Rebuild from approved scalar fields. Never return app/context identifiers,
    # chart commands (may include trade annotations), source URLs or raw HTML.
    result = dict(
        symbol=_field(data, "symbol", r"[A-Z0-9.-]{1,24}\.(?:XSHG|XSHE|XBSE|HK|US)|100\.[A-Z0-9]{1,8}"),
        name=_field(data, "name", r"[^\x00-\x1f<>]{0,100}"),
        active_page=_field(data, "active_page", "chart|news|company|sector|dragon"),
        interval=_field(data, "interval", "minute|day|week|month|quarter|year"),
        interval_value=_number(data["interval_value"], high=240),
        adjust=_field(data, "adjust", "none|forward|backward|unknown"),
        range_key=_field(data, "range_key", "1d|5d|10d|30d|ytd|1y|5y|custom"),
        source=_field(data, "source", r"[A-Za-z0-9_.-]{1,64}"),
        source_mode=_field(data, "source_mode", "auto|tencent|eastmoney|native|futu"),
        visible_range={"available": False},
    )
    if data.get("updated_at") is not None:
        result["updated_at"] = _number(data["updated_at"])
    if result["active_page"] == "news" and data.get("subpage"):
        result["subpage"] = _field(data, "subpage", "news|active|archive")
        article = data.get("selected_article")
        if result["subpage"] == "news" and isinstance(article, dict):
            result["selected_article"] = dict(
                title=_field(article, "title", r"[^\x00-\x1f]{1,512}"),
                ref=_field(article, "ref", "[0-9a-f]{64}"),
            )
    if result["active_page"] == "chart":
        viewport = data["visible_range"]
        if viewport.get("available") is True:
            start = _number(viewport["start_time"])
            end = _number(viewport["end_time"], low=start)
            result["visible_range"] = dict(available=True, start_time=start, end_time=end,
                                           count=_number(viewport["count"], high=10000))
        if data.get("selection"):
            selection = data["selection"]
            start = _number(selection["start_time"])
            result["selection"] = dict(start_time=start, end_time=_number(selection["end_time"], low=start))
    return result


def _record(data):
    tab = _field(data, "tab", "[a-f0-9-]{36}")
    sequence = _number(data["sequence"])
    now = time.time()
    sent = _number(data["sent"], high=10**14)
    if abs(now - sent / 1000) > 10:
        raise ValueError
    interaction = _number(data.get("interaction_at", 0), low=0, high=sent)
    if interaction > now * 1000 + 1000:
        raise ValueError
    visible = data.get("visible") is True
    focused = visible and data.get("focused") is True
    with _lock:
        # Keep hidden/closed entries briefly to reject delayed, out-of-order posts.
        for old in tuple(_tabs):
            if not 0 <= now - _tabs[old]["at"] <= TTL:
                del _tabs[old]
        previous = _tabs.get(tab, {})
        if previous and previous["sequence"] >= sequence:
            return
        if tab not in _tabs and len(_tabs) >= 64:
            raise ValueError
        # A malformed replacement is unknown, never a reason to keep reporting
        # the previous security after the user has switched.
        # A heartbeat refreshes liveness only. Keep the last actual focus gain
        # separate from clicks so periodic updates can never win a tie.
        focus_at = sent if focused and not previous.get("focused") else previous.get("focus_at", 0)
        _tabs[tab] = dict(at=now, sequence=sequence, visible=visible, focused=focused,
                          interaction=interaction, focus_at=focus_at if visible else 0, view=None)
        if visible and data.get("view") is not None:
            _tabs[tab]["view"] = _view(data["view"])


async def report(request):
    from starlette.responses import Response

    try:
        if not 0 < int(request.headers.get("content-length", "0")) <= 4096:
            raise ValueError
        _record(await request.json())
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
        return Response(status_code=400)
    return Response(status_code=204)


def current():
    now = time.time()
    with _lock:
        visible = [v for v in _tabs.values() if v["visible"] and 0 <= now - v["at"] <= TTL]
    if not visible:
        return dict(ok=False, error="no_visible_panel", message="没有近期可见的面板。请打开或刷新持仓面板，或指定股票代码。")
    choices = [v for v in visible if v["focused"]] or visible
    reason = None
    if len(choices) > 1:
        # Moving from the right-hand WebView into the chat blurs the document.
        # Several other WebViews can still report themselves as visible.
        for key in ("interaction", "focus_at"):
            latest = max(v[key] for v in choices)
            if not latest or not -1000 <= now * 1000 - latest <= RECENT * 1000:
                continue
            matches = [v for v in choices if v[key] == latest]
            if len(matches) == 1:
                choices, reason = matches, key
            break
        if len(choices) > 1 and all(v["view"] == choices[0]["view"] for v in choices):
            choices, reason = choices[:1], "same_view"
    if len(choices) != 1:
        return dict(ok=False, error="ambiguous_panel", panel_count=len(choices),
                    message="多个面板可见，无法区分。请在目标面板点一下再问，旧页面先刷新一次，或直接指定代码。")
    state = choices[0]
    if not state["view"]:
        return dict(ok=False, error="no_active_security", message="正在切换标的或没有打开个股页面，请稍后重试或指定代码。")
    return dict(ok=True, **state["view"], **(dict(selection_reason=reason) if reason else {}),
                focused=state["focused"], observed_at=int(state["at"]),
                age_seconds=round(now - state["at"], 2))
