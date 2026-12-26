#!/usr/bin/env python3
"""Super K-Line Codex MCP server.

Desktop mode exposes a private MCP App and guarded drawing protocol.  CLI mode
registers only analysis tools and intentionally has no chart resource or write
operations.  This module never imports the DSH server or its loopback service.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import math
import time
import os
from pathlib import Path
from typing import Annotated, Any, Literal

# Disable DSH credential discovery before importing the shared provider.
# This server manages its own host-specific settings separately.
os.environ.setdefault("FT_KLINE_CODEX_MEMORY_ONLY", "1")

from mcp import types
from mcp.server.fastmcp import FastMCP
from pydantic import Field
from pydantic import BaseModel, ConfigDict

from codex_runtime import host_credentials
from tools import credential_sharing
from codex_runtime.analysis import (AVAILABLE_METRICS, analyze_rows, analyze_symbol, fetch_candles, import_candle_dates,
                                    resolve_symbol, search_symbols, validate_interval)
from codex_runtime.drawing_tasks import draw_many as draw_many_codex
from tools.drawing_requests import DrawingRequest
from tools.comparisons import attach_comparisons
from codex_runtime.functions import (list_chart_functions, list_ta_catalog, read_ta, run_chart_function, run_ta)
from codex_runtime.mcp_app import APP_META, register_resource
from codex_runtime.state import APP_RESOURCE_URI, CodexChartEdit, CodexChartStore
from core.adjustment import ADJUSTMENT_DESCRIPTION, normalize_adjustment
from core.calc import DEFAULT_ATR_PERIOD, DEFAULT_BOLL_PERIOD, DEFAULT_BOLL_STD, DEFAULT_MA_PERIODS, DEFAULT_RSI_PERIOD, DEFAULT_VOLUME_MA, calc_range
from core.rows import validate_rows
from tools.calc import run_calc_metrics
from tools.chart_indicators import calculate_chart_indicators
from tools.fetch import (clear_provider_caches, data_source_capability_contract, ftshare_capabilities,
                         fetch_comparison_candles, fetch_market_board_detail, fetch_market_pulse,
                         fetch_market_ticker, fetch_security_intelligence, fetch_security_workspace,
                         ftshare_index_kline_available, ftshare_status, symbol_directory, test_ftshare_connection)
from tools.fetch import _read_ftshare_key_file, _valid_ftshare_key, foreign_provider, foreign_market
from tools.drawing_templates import template_drawings
from tools.lines import LineError
from tools.scan import ScanRequest, scan_symbols
from core.stable_observation import stable_observation
from core.result_pages import json_text, paged_result, read_data_page

CLIENT = (os.environ.get("FT_KLINE_CLIENT") or "desktop").strip().lower()
IS_CLI = CLIENT == "cli"
WORKBUDDY = os.environ.get("FT_KLINE_HOST") == "workbuddy"
SHARE_TARGET = "workbuddy" if WORKBUDDY else "codex"
LOCAL_SOURCES = {"workbuddy_store", "codex_store"}
if WORKBUDDY and not IS_CLI and os.environ.get("FT_KLINE_WORKBUDDY_CHARTS"):
    from codex_runtime.workbuddy_store import WorkBuddyStore
    STORE = WorkBuddyStore(Path(os.environ["FT_KLINE_WORKBUDDY_CHARTS"]))
else:
    STORE = CodexChartStore()


class ToolOutput(BaseModel):
    """Declared schema for every Codex/App result, with extensible domain fields."""
    model_config = ConfigDict(extra="allow")
    ok: bool | None = None

INSTRUCTIONS = (
    (Path(__file__).parent / "codex_runtime" / "desktop-instructions.txt").read_text(encoding="utf-8").strip()
    if not IS_CLI else
    "Codex CLI provides Super K-Line market data, analysis and TA-Lib results only. CLI does not support interactive charts, current-chart context, or drawing writes."
)
mcp = FastMCP("ft-kline", instructions=INSTRUCTIONS, json_response=True)


def result(payload: dict[str, Any], text: str, *, error: bool = False, chart: bool = False,
           workbuddy_surface: str | None = None) -> types.CallToolResult:
    if not text.lstrip().startswith("{"):
        model_payload = {key: value for key, value in payload.items() if key not in {"chart", "chart_payload"}}
        text = text + " · " + json_text(paged_result(model_payload))
    # Only a complete, bound chart can initialize a new App surface.
    surface = payload.get("chart_payload") or payload
    chart = chart and bool(surface.get("context_ref")) and isinstance(surface.get("chartCommands"), list)
    meta = APP_META if chart and not IS_CLI else None
    if meta and workbuddy_surface and WORKBUDDY:
        # WorkBuddy 5.13.2 titles MCP artifacts from result metadata.
        # Keep protocol tool names and existing chart identities unchanged.
        parts = (" ".join(str(surface.get(field) or "").split())[:48] for field in ("name", "symbol"))
        title = " · ".join(dict.fromkeys(part for part in parts if part))
        meta = {
            **meta,
            "workbuddy.ai/artifact": {"title": title or "Super K-Line"},
            "workbuddy": {"ui": {"launchSurface": workbuddy_surface}},
        }
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], structuredContent=payload,
                                _meta=meta, isError=error)


# FastMCP reads raw docstrings. Register multiline descriptions explicitly so
# Python 3.11–3.13 expose the same text as the startup catalogs.
@mcp.tool(name="read_data_result", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True,
    description=(
        "Read a paginated array from this conversation's tool result; no fetching or chart writes.\n"
        "\n"
        "Use result_pagination.data_result_ref and its array path. Refs expire after\n"
        "30 minutes. Never guess refs or substitute TA/drawing result refs.\n"
    ))
async def read_data_result(data_result_ref: str, path: str,
                           offset: Annotated[int, Field(ge=0)] = 0,
                           limit: Annotated[int, Field(ge=1, le=200)] = 100) -> Annotated[types.CallToolResult, ToolOutput]:
    data = read_data_page(data_result_ref, path, offset=offset, limit=limit)
    return result(data, json_text(data), error=not data["ok"])


def failure(exc: Exception) -> types.CallToolResult:
    code = getattr(exc, "code", "codex_chart_error")
    return result({"ok": False, "error": code, "message": str(exc)}, str(exc), error=True)


@contextmanager
def _session_credential(context_ref: str | None, *, probe_key: str = ""):
    """Supply a credential for this synchronous provider call only."""
    original = os.environ.get("FTSHARE_API_KEY")
    key, source = (probe_key, "session") if probe_key else _credential_choice(context_ref)
    if probe_key:
        clear_provider_caches()
    try:
        if key: os.environ["FTSHARE_API_KEY"] = key
        else: os.environ.pop("FTSHARE_API_KEY", None)
        yield source
    finally:
        if original is None: os.environ.pop("FTSHARE_API_KEY", None)
        else: os.environ["FTSHARE_API_KEY"] = original
        if source in {"external_file", "session", "shared"} | LOCAL_SOURCES or probe_key: clear_provider_caches()


def _credential_choice(context_ref: str | None = None) -> tuple[str, str]:
    """Only consult an explicitly authorized plugin file after local settings."""
    key = _valid_ftshare_key(os.environ.get("FTSHARE_API_KEY"))
    if key: return key, "environment"
    filename = (os.environ.get("FTSHARE_API_KEY_FILE") or "").strip()
    if filename:
        key = _read_ftshare_key_file(Path(filename).expanduser())
        if key: return key, "external_file"
    if context_ref:
        key = STORE._state(context_ref).session_key
        if key: return key, "session"
    key = host_credentials.read(WORKBUDDY)
    if key: return key, "workbuddy_store" if WORKBUDDY else "codex_store"
    if not filename:
        shared = credential_sharing.authorized_file(SHARE_TARGET)
        if shared and (key := _read_ftshare_key_file(shared)):
            return key, "shared"
    return "", "none"


def _host_settings(state, action, arguments):
    source = _credential_choice(state.context_ref)[1]
    if source in {"environment", "external_file"}:
        raise LineError("external_credential_managed", "请在环境变量或指定文件中管理 FtShare Key。")
    try:
        if action == "clear_session_key":
            # A legacy or stale card cannot silently remove a shared credential.
            if source in LOCAL_SOURCES:
                if arguments.get("clear_source") != source:
                    raise LineError("credential_source_changed", "配置已变化，请刷新设置后再清除。")
                host_credentials.clear(WORKBUDDY)
            else:
                state.session_key = None
        else:
            key = _valid_ftshare_key(arguments.get("api_key"))
            if not key:
                raise LineError("invalid_api_key", "FtShare Key 格式无效。")
            persist = arguments.get("persist") is True
            if persist or arguments.get("test_connection") is True:
                try:
                    with _session_credential(None, probe_key=key):
                        probe = test_ftshare_connection()
                except Exception:
                    raise LineError("upstream_unavailable", "FtShare 连接测试失败，原配置未更改。") from None
                if not probe.get("ok"):
                    return {"ok": False, "error": probe.get("error", "upstream_unavailable"),
                            "message": "FtShare 测试未通过，原配置未更改。请检查 Key、权限和网络。"}
            if persist:
                host_credentials.save(WORKBUDDY, key)
                state.session_key = None
            else:
                state.session_key = key
    except OSError:
        raise LineError("credential_persist_failed", "无法更新本机配置，请检查目录权限。") from None
    clear_provider_caches()
    source = _credential_choice(state.context_ref)[1]
    return {"ok": True, "configured": source != "none", "credential_source": source,
            "persistent": source in LOCAL_SOURCES, "can_clear": source in {"session"} | LOCAL_SOURCES,
            "key_echoed": False}


def _current_commit(state):
    return next((candidate for candidate in reversed(state.candidates.values())
                 if candidate.status == "applied" and candidate.revision + 1 == state.revision), None)


def _record_display(state, owner, report):
    if not isinstance(report, dict) or not owner or owner not in state.app_instances:
        return
    if (report.get("session") != state.chart_session or type(report.get("revision")) is not int
            or report["revision"] != state.revision
            or report.get("symbol") != state.payload.get("symbol")
            or report.get("surface") not in ("inline", "fullscreen", "panel")):
        return
    if WORKBUDDY and report.get("rendered") is False:
        # A suspended panel can lose its canvas before its next observation.
        # Do not keep renewing a positive receipt from the previous frame.
        state.display_receipts.pop(owner, None)
        if state.panel_seen and state.panel_seen[0] == owner:
            state.panel_seen = None
        return
    previous = state.display_receipts.get(owner)
    rendered = report.get("rendered") is True
    if not rendered and not (previous and previous[:2] == (state.chart_session, state.revision)):
        return
    # A hidden or folded renderer can withdraw visibility, never confirm an edit.
    visible = report.get("visible") if rendered else False
    if type(visible) is not bool:
        visible = None
    state.display_receipts.pop(owner, None)
    state.display_receipts[owner] = (state.chart_session, state.revision, time.monotonic(),
                                     report["surface"], visible)
    if len(state.display_receipts) > 16:
        state.display_receipts.pop(next(iter(state.display_receipts)))


def _display_status(state):
    status = {"revision": state.revision, "rendered": None, "visible": None, "receipt": "pending"}
    views = [r for owner, r in state.display_receipts.items()
             if owner in state.app_instances and r[:2] == (state.chart_session, state.revision)]
    if views:
        now = time.monotonic()
        # A folded inline card must not override a visible panel.
        _, _, seen, surface, visible = max(views, key=lambda r: (r[4] is True and now - r[2] < 8, r[2]))
        fresh = now - seen < 8
        receipt = "pending_visibility" if visible is None else "confirmed"
        status.update(receipt=receipt if fresh else "stale", rendered=True,
                      visible=visible if fresh else None, surface=surface, age_ms=int((now - seen) * 1000))
    return status


def _prepared_guidance(data):
    if WORKBUDDY and data.get("apply_status") in ("not_requested", "prepared"):
        state = STORE._state(data["context_ref"])
        candidate = state.candidates[data["candidate_chart_session"]]
        current = candidate.revision == state.revision and candidate.status == "prepared"
        data.update(state_commit=False, can_undo=False, history_state="unavailable",
                    next_action="apply_chart_edit" if current else "get_chart_context",
                    receipt_guidance=("仅生成候选，尚未画到图上。等待或查询不会提交。用户已要求绘制且尚未尝试提交时，"
                                      "用此 context_ref 和 candidate_chart_session 调用一次 apply_chart_edit。"
                                      "只读预览或上次提交结果不明时不要提交。"
                                      if current else "候选已过期，不能提交。请先核对当前图表。"))
    return data


async def _edit_receipt(ref, token, wait_ms):
    # Yield to the panel's observe/ack calls. Never submit a second edit.
    deadline = time.monotonic() + wait_ms / 1000
    while True:
        status = STORE.status(ref, token)
        if not status["current_edit"]:
            return _prepared_guidance(status)
        if WORKBUDDY:
            status["chart_display"] = _display_status(STORE._state(ref))
        remaining = deadline - time.monotonic()
        pending = status["ui_receipt"] == "not_reported"
        if WORKBUDDY:
            # A renderer may acknowledge before IntersectionObserver delivers
            # its first measurement. Use the same budget for both signals.
            pending |= (status["ui_receipt"] == "rendered"
                        and status["chart_display"]["visible"] is None)
            status["can_undo"] = bool(status.get("history_session") and status["history_state"] == "available")
            if status["ui_receipt"] == "not_reported":
                status["receipt_guidance"] = ("已提交，图表会自动确认。用原候选调用一次 get_chart_edit_status"
                                              "(wait_ms=4500) 等待回执，不要重发绘图。")
        if not pending or remaining <= 0:
            return status
        await asyncio.sleep(min(0.05, remaining))


async def _drawing_result(data, label):
    if WORKBUDDY and data.get("candidate_chart_session") and data.get("state_commit"):
        ref = data["context_ref"]
        state = STORE._state(ref)
        # A recent visibility receipt does not prove that WorkBuddy can
        # deliver another App call while a model tool is awaiting its result.
        watching = any(owner in state.app_instances and revision == state.revision - 1
                       for owner, (_, revision) in state.workbuddy_edit_watchers.items())
        if hasattr(STORE, "record_edit_stage"):
            STORE.record_edit_stage(state, "edit_commit_wait" if watching else "edit_commit_no_watcher")
        status = await _edit_receipt(ref, data["candidate_chart_session"], 2200 if watching else 0)
        data = {**data, **status}
        if not status["current_edit"]:
            data.pop("chart_payload", None)
            label += " · 原操作已被后续版本替代"
        elif status["ui_receipt"] == "rendered":
            label += " · 已渲染" + (" · 可撤销" if status.get("can_undo") else "")
        elif status["ui_receipt"] == "failed":
            label += " · 界面渲染失败"
        else:
            label += " · 等待图表自动确认"
        if status["current_edit"] and hasattr(STORE, "record_edit_stage"):
            STORE.record_edit_stage(state, "edit_reply_" + status["ui_receipt"])
    return result(data, label, chart=WORKBUDDY)


def _auto_panel() -> bool:
    surface = "FT_KLINE_WORKBUDDY_SURFACE" if WORKBUDDY else "FT_KLINE_CODEX_SURFACE"
    return not IS_CLI and os.getenv(surface) == "panel"


def _attach_chart(analysis: dict[str, Any], *, inherit_context_ref: str | None = None, compact: bool = False) -> dict[str, Any]:
    payload = analysis.pop("chart_payload", None)
    if not analysis.get("ok") or not isinstance(payload, dict): return analysis
    state = STORE.create(payload, inherit_context_ref=inherit_context_ref)
    analysis["chart_display"] = _display_status(state)
    if _auto_panel():
        state.panel_launch_until = time.monotonic() + 60
        state.panel_launch_revision = state.revision
    if compact:
        analysis.update(context_ref=state.context_ref, chart_payload=STORE.chart_payload(state.context_ref))
        return analysis
    analysis.update(STORE.chart_payload(state.context_ref))
    analysis["chart_ready"] = True
    analysis["chart_host"] = {"ok": True, "mode": "mcp_apps_memory"}
    return analysis


async def _latest_release() -> dict[str, Any]:
    # The sandbox cannot contact GitHub directly. Only return a stable tag,
    # never accept a URL from the frame or forward a provider credential.
    import httpx
    import re
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get("https://api.github.com/repos/FtShare-Lab/SuperKLine/releases/latest")
            response.raise_for_status()
            release = response.json()
        if (isinstance(release, dict) and release.get("draft") is False and release.get("prerelease") is False
                and re.fullmatch(r"v?[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}", str(release.get("tag_name")))):
            return {"ok": True, "tag_name": release["tag_name"]}
    except (httpx.HTTPError, ValueError):
        pass
    return {"ok": False, "error": "release_check_unavailable"}


def _data_source_payload(credential_source: str = "none", *, chart_scope: bool = False) -> dict[str, Any]:
    """Describe the active process credential state without ever returning it."""
    ftshare = ftshare_status()
    return {"ok": True, "providers": {"ftshare": {"available": bool(ftshare.get("available")),
            "configured": bool(ftshare.get("configured")), "credential_source": credential_source,
            "persistent": credential_source in LOCAL_SOURCES | {"shared"}, "can_clear": credential_source in {"session"} | LOCAL_SOURCES, "capabilities": ftshare_capabilities(),
            "index_kline": ftshare_index_kline_available(), "contracts": ftshare.get("contracts", {})}},
            "capability_contract": data_source_capability_contract(),
            "anonymous_mode": not bool(ftshare.get("configured")),
            "probe_scope": "native_provider_only",
            "probe_notice": "not_tested means unverified. Imported FtShare MCP candles do not configure or test the native connection.",
            "credential_scope": "current_chart" if chart_scope else "server",
            "scope_notice": ("仅反映当前图表请求。临时 Key 不供新对话使用。" if chart_scope else
                             "只查询当前服务可用配置，不检查各图表临时 Key。"),
            "credential_notice": "WorkBuddy uses environment, explicit file, chart session, local WorkBuddy settings, then an authorized SuperKLine source." if WORKBUDDY else "Codex uses environment, explicit file, chart session, local Codex settings, then an authorized SuperKLine source."}


def _app_context(arguments: dict[str, Any], app_instance: str, *, consume: bool = False) -> str:
    """Validate the UI-provided context before an App-only action.

    Guarded chart methods still need ``context_ref`` as their explicit public
    parameter, while provider helpers must have it removed before dispatch.
    """
    context_ref = str(arguments.get("context_ref", "") or "")
    if not context_ref:
        raise LineError("chart_context_required", "当前 App 没有可用图表会话，请重新生成图表。")
    STORE._state(context_ref, app_instance=app_instance, claim=True)
    if consume:
        arguments.pop("context_ref", None)
    return context_ref


def _key_levels_from_rows(symbol: Any, supplied_rows: Any) -> dict[str, Any]:
    """Calculate the App's key-level cards from its displayed rows only."""
    if not isinstance(supplied_rows, list) or len(supplied_rows) > 4_000:
        return {"ok": False, "error": "invalid_rows", "message": "请提供不超过 4000 根已加载 K 线。"}
    rows = validate_rows(supplied_rows, min_len=1, strict_prices=True)
    if len(rows) < 5:
        return {"ok": False, "error": "insufficient_candles", "message": "关键点位分析至少需要 5 根有效 K 线。"}
    metrics = run_calc_metrics(rows, metrics=["support_resistance"])
    marks: list[dict[str, Any]] = []
    levels = metrics.get("support_resistance") if isinstance(metrics, dict) else None
    if isinstance(levels, dict):
        for kind, label, color in (("support", "支撑", "success"), ("resistance", "压力", "danger")):
            for index, level in enumerate(levels.get(kind, [])[:5] if isinstance(levels.get(kind), list) else []):
                try:
                    price, timestamp = float(level["price"]), int(level["last_time"])
                    touches = max(0, int(level.get("touches") or 0))
                except (KeyError, TypeError, ValueError):
                    continue
                if math.isfinite(price) and timestamp > 0:
                    text = f"{label} {price:.2f}" + (f" · 邻近{touches}根" if touches else "")
                    marks.append({"type": "TEXT_MARKER", "id": f"{kind}:{timestamp}:{index}", "time": timestamp,
                                  "price": round(price, 2), "text": text, "color": color})
    return {"ok": True, "symbol": str(symbol or ""), "count": len(rows), "chartCommands": marks,
            "metrics": metrics, "status": "ready" if marks else "no_levels"}


@mcp.tool(name="health", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
async def health() -> Annotated[types.CallToolResult, ToolOutput]:
    return result({"ok": True, "server": "ft-kline", "client": "cli" if IS_CLI else "desktop",
                   "interactive_chart": not IS_CLI, "credential_storage": "workbuddy_local_or_session" if WORKBUDDY else "codex_local_or_session"}, "health ok")


@mcp.tool(name="data_source_status", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
async def data_source_status() -> Annotated[types.CallToolResult, ToolOutput]:
    # The selected file is made available only within this provider call;
    # FT_KLINE_CODEX_MEMORY_ONLY still disables DSH/plugin discovery.
    with _session_credential(None) as source:
        return result(_data_source_payload(source), "data_source_status ok")


@mcp.tool(name="search_symbols", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
async def search_symbols_tool(query: Annotated[str, Field(min_length=1, max_length=120)],
                              limit: Annotated[int, Field(ge=1, le=20)] = 8,
                              market: Literal["CN", "HK", "US"] | None = None) -> Annotated[types.CallToolResult, ToolOutput]:
    with _session_credential(None): data = search_symbols(query, limit=limit, **({"market": market} if market else {}))
    return result(data, "search_symbols ok" if data.get("ok") else str(data.get("message") or data.get("error")), error=not data.get("ok", False))


@mcp.tool(name="fetch_candles", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
async def fetch_candles_tool(symbol: str, interval: str = "day", interval_value: Annotated[int, Field(ge=1, le=240)] = 1,
                             session_count: Annotated[int | None, Field(ge=1, le=10)] = None,
                             limit: Annotated[int, Field(ge=2, le=4000)] = 220,
                             adjust: str = "none") -> Annotated[types.CallToolResult, ToolOutput]:
    canonical = normalize_adjustment(adjust)
    valid_interval, interval_error = validate_interval(interval)
    resolved, _name, symbol_error = resolve_symbol(symbol)
    if canonical is None: return result(adjustment_error(), "invalid adjustment", error=True)
    if interval_error: return result({"ok": False, **interval_error}, interval_error["message"], error=True)
    if symbol_error: return result({"ok": False, **symbol_error}, symbol_error["message"], error=True)
    with _session_credential(None):
        data = fetch_candles(resolved or symbol, interval=valid_interval or "day", interval_value=interval_value,
                             session_count=session_count, limit=limit, adjust=canonical)
    return result(data, "fetch_candles ok" if data.get("ok") else str(data.get("message") or data.get("error")), error=not data.get("ok", False))


@mcp.tool(name="calc_metrics", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
async def calc_metrics(rows: list[dict[str, Any]], metrics: list[str] | None = None,
                       rsi_period: Annotated[int, Field(ge=2, le=100)] = DEFAULT_RSI_PERIOD,
                       boll_period: Annotated[int, Field(ge=2, le=200)] = DEFAULT_BOLL_PERIOD,
                       boll_std: Annotated[float, Field(ge=0.5, le=5)] = DEFAULT_BOLL_STD,
                       atr_period: Annotated[int, Field(ge=2, le=100)] = DEFAULT_ATR_PERIOD,
                       volume_ma: Annotated[int, Field(ge=2, le=200)] = DEFAULT_VOLUME_MA) -> Annotated[types.CallToolResult, ToolOutput]:
    if not isinstance(rows, list) or len(rows) > 12000:
        return result({"ok": False, "error": "invalid_external_rows", "message": "rows must contain at most 12000 values"}, "invalid rows", error=True)
    try: data = run_calc_metrics(rows, public_input=True, metrics=metrics, rsi_period=rsi_period, boll_period=boll_period, boll_std=boll_std, atr_period=atr_period, volume_ma=volume_ma)
    except Exception as exc: return result({"ok": False, "error": "calc_failed", "message": str(exc)}, str(exc), error=True)
    return result(data, "calc_metrics ok")


async def _analyze_rows(rows: list[dict[str, Any]], symbol: str, name: str | None, interval: str, limit: int, adjust: str,
                        indicators: list[str] | None, metrics: list[str] | None, mark_support_resistance: bool,
                        ma_periods: list[int] | None, rsi_period: int, boll_period: int, boll_std: float,
                        volume_ma: int, atr_period: int, data_source: str | None, data_source_url: str | None,
                        compact: bool = False) -> types.CallToolResult:
    canonical, error = normalize_adjustment(adjust), None
    valid_interval, interval_error = validate_interval(interval)
    if canonical is None: return result(adjustment_error(), "invalid adjustment", error=True)
    if interval_error: return result({"ok": False, **interval_error}, interval_error["message"], error=True)
    try:
        rows = import_candle_dates(rows, valid_interval or "day")
        data = analyze_rows(rows, symbol=symbol, name=name, interval=valid_interval or "day", limit=limit, adjust=canonical,
                             indicators=indicators, metrics=metrics, mark_support_resistance=mark_support_resistance,
                             ma_periods=ma_periods, rsi_period=rsi_period, boll_period=boll_period, boll_std=boll_std,
                             volume_ma=volume_ma, atr_period=atr_period, data_source=data_source, data_source_url=data_source_url, compact=compact)
    except Exception as exc: return result({"ok": False, "error": "analysis_failed", "message": str(exc)}, str(exc), error=True)
    if compact:
        summary = {key: data[key] for key in ("ok", "symbol", "interval", "adjust", "source", "freshness", "count")}
        summary.update(last_close=data["latest"]["close"], chart_ready=not IS_CLI)
        if data["warnings"]:
            summary["warnings"] = data["warnings"]
        if metrics or mark_support_resistance:
            summary["metrics"] = data["metrics"]
        if indicators:
            summary["indicator_last"] = data["indicator_last"]
        if not IS_CLI:
            summary["chart_payload"] = data["chart_payload"]
            _attach_chart(summary, compact=True)
        return result(summary, "analyze_kline_rows ok", workbuddy_surface="inline", chart=not IS_CLI)
    if IS_CLI:
        data.pop("chart_payload", None); data.update({"chart_ready": False, "chart_host": {"ok": False, "error": "cli_interactive_chart_unsupported"}, "cli_notice": "CLI 不支持交互图表。"})
        return result(data, "analyze_kline_rows ok · CLI 不支持交互图表")
    return result(_attach_chart(data), "analyze_kline_rows ok", workbuddy_surface="inline", chart=True)


@mcp.tool(name="analyze_kline_rows", meta={"ui": {"resourceUri": APP_RESOURCE_URI}} if not IS_CLI else None, structured_output=True)
async def analyze_kline_rows_tool(rows: list[dict[str, Any]], symbol: str, name: str | None = None, interval: str = "day",
                                  limit: Annotated[int, Field(ge=2, le=4000)] = 60, adjust: str = "none",
                                  indicators: list[str] | None = None, metrics: list[str] | None = None,
                                  mark_support_resistance: bool = False, ma_periods: list[int] | None = None,
                                  rsi_period: Annotated[int, Field(ge=2, le=100)] = DEFAULT_RSI_PERIOD,
                                  boll_period: Annotated[int, Field(ge=2, le=200)] = DEFAULT_BOLL_PERIOD,
                                  boll_std: Annotated[float, Field(ge=0.5, le=5)] = DEFAULT_BOLL_STD,
                                  volume_ma: Annotated[int, Field(ge=2, le=200)] = DEFAULT_VOLUME_MA,
                                  atr_period: Annotated[int, Field(ge=2, le=100)] = DEFAULT_ATR_PERIOD,
                                  data_source: str | None = None, data_source_url: str | None = None,
                                  compact: bool = False) -> Annotated[types.CallToolResult, ToolOutput]:
    """Chart caller-supplied OHLCV only. Use time in Unix seconds or YYYY-MM-DD (+08:00 midnight, non-minute bars). Set compact=true for count and last_close without default indicators or metrics."""
    return await _analyze_rows(rows, symbol, name, interval, limit, adjust, indicators, metrics, mark_support_resistance,
                               ma_periods, rsi_period, boll_period, boll_std, volume_ma, atr_period, data_source, data_source_url, compact)


@mcp.tool(name="analyze_kline", annotations=types.ToolAnnotations(readOnlyHint=True) if IS_CLI else None,
          meta={"ui": {"resourceUri": APP_RESOURCE_URI}} if not IS_CLI else None, structured_output=True)
async def analyze_kline_tool(symbol: str, interval: str = "day", interval_value: Annotated[int, Field(ge=1, le=240)] = 1,
                             session_count: Annotated[int | None, Field(ge=1, le=10)] = None,
                             limit: Annotated[int, Field(ge=2, le=4000)] = 220, adjust: str = "none",
                             indicators: list[str] | None = None, metrics: list[str] | None = None,
                             mark_support_resistance: bool = False, ma_periods: list[int] | None = None,
                             rsi_period: Annotated[int, Field(ge=2, le=100)] = DEFAULT_RSI_PERIOD,
                             boll_period: Annotated[int, Field(ge=2, le=200)] = DEFAULT_BOLL_PERIOD,
                             boll_std: Annotated[float, Field(ge=0.5, le=5)] = DEFAULT_BOLL_STD,
                             volume_ma: Annotated[int, Field(ge=2, le=200)] = DEFAULT_VOLUME_MA,
                             atr_period: Annotated[int, Field(ge=2, le=100)] = DEFAULT_ATR_PERIOD,
                             context_ref: str | None = None,
                             compare_symbols: Annotated[list[str] | None, Field(max_length=4, description="Up to four peer symbols for normalized comparison on the same chart. Drawings target the primary only.")] = None) -> Annotated[types.CallToolResult, ToolOutput]:
    try:
        # context_ref is an opaque per-connection capability, never a secret.
        # The temporary environment value is restored before this tool returns.
        with _session_credential(context_ref):
            data = analyze_symbol(symbol, interval=interval, interval_value=interval_value, session_count=session_count, limit=limit,
                                  adjust=adjust, indicators=indicators, metrics=metrics, mark_support_resistance=mark_support_resistance,
                                  ma_periods=ma_periods, rsi_period=rsi_period, boll_period=boll_period, boll_std=boll_std,
                                  volume_ma=volume_ma, atr_period=atr_period)
            attach_comparisons(data, compare_symbols, resolve_symbol=resolve_symbol, fetch_candles=fetch_candles,
                               interval_value=interval_value, session_count=session_count, limit=limit)
    except Exception as exc: return result({"ok": False, "error": "analysis_failed", "message": str(exc)}, str(exc), error=True)
    if not data.get("ok"): return result(data, str(data.get("message") or data.get("error")), error=True)
    if IS_CLI:
        data.pop("chart_payload", None); data.update({"chart_ready": False, "chart_host": {"ok": False, "error": "cli_interactive_chart_unsupported"}, "cli_notice": "CLI 不支持交互图表。"})
        return result(data, "analyze_kline ok · CLI 不支持交互图表")
    return result(_attach_chart(data, inherit_context_ref=context_ref), "analyze_kline ok", workbuddy_surface="inline", chart=True)


@mcp.tool(name="scan_kline", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True,
    description=(
        "Set request.compact=true for a watchlist table. Scan up to 50 symbols, returning MA/RSI snapshots without opening or changing an App.\n"
        "\n"
        "input_indices maps duplicate symbols back to the input list. Per-symbol\n"
        "errors, dates and source metadata remain explicit. No automatic rankings.\n"
        "context_ref may reuse this conversation's App credential; omit it in CLI.\n"
    ))
async def scan_kline_tool(request: ScanRequest, context_ref: str | None = None) -> Annotated[types.CallToolResult, ToolOutput]:
    import json
    with _session_credential(context_ref):
        data = scan_symbols(request, fetch=fetch_candles, resolve=resolve_symbol)
    return result(data, json.dumps(data, ensure_ascii=False, separators=(",", ":")), error=not data["ok"])


if not IS_CLI:
    register_resource(mcp, workbuddy=WORKBUDDY)
    template_state = {}

    @mcp.tool(name="drawing_templates", structured_output=True)
    async def drawing_templates_tool(action: Literal["list", "save", "delete"], name: str | None = None,
                                     drawings: list[DrawingRequest] | None = None) -> Annotated[types.CallToolResult, ToolOutput]:
        """Manage named target-recalculated recipes in this Codex MCP session. No DSH state is read."""
        from tools.drawing_templates import template_operation
        try:
            data, _ = template_operation(template_state, action, name=name, drawings=[item.model_dump() for item in drawings] if drawings is not None else None)
            return result({**data, "storage_scope": "codex_mcp_session"}, "drawing templates")
        except Exception as exc: return failure(exc)

    @mcp.tool(name="apply_drawing_template", structured_output=True)
    async def apply_drawing_template_tool(context_ref: str, symbol: str, name: str, request_id: str) -> Annotated[types.CallToolResult, ToolOutput]:
        """Recalculate a named recipe on the explicit target chart; atomic, undoable, no guessed coordinates."""
        try:
            item = next((item for item in template_state.get("templates", []) if item["name"] == name), None)
            if item is None: raise LineError("template_not_found", "请先读取或保存模板。")
            return await _drawing_result(draw_many_codex(STORE, context_ref, symbol, request_id, template_drawings(item)), "template task")
        except Exception as exc: return failure(exc)

    @mcp.tool(name="reopen_chart", meta={"ui": {"resourceUri": APP_RESOURCE_URI}}, structured_output=True,
              description=(
                  "Reopen this conversation's original interactive chart by context_ref, including after WorkBuddy restarts.\n"
                  "Use for a blank or missing panel. No new analysis, price fetch or edit. Never guess a ref or substitute a symbol.\n"
              ))
    async def reopen_chart(context_ref: str) -> Annotated[types.CallToolResult, ToolOutput]:
        try:
            state = STORE._state(context_ref)
            chart = STORE.chart_payload(context_ref)
            data = {"ok": True, "context_ref": context_ref, "symbol": chart["symbol"],
                    "revision": state.revision, "chart_ready": True, "chart_payload": chart}
            data["chart_display"] = _display_status(state)
            if WORKBUDDY and state.restored_at:
                data["restored_snapshot_at"] = state.restored_at
            if _auto_panel():
                state.panel_launch_until = time.monotonic() + 60
                state.panel_launch_revision = state.revision
            # Only the current commit may be confirmed by the remounted view.
            current = _current_commit(state)
            if current:
                data.update(STORE.status(context_ref, current.token))
            return result(data, "reopen_chart ok", workbuddy_surface="inline", chart=True)
        except Exception as exc:
            return failure(exc)

    @mcp.tool(name="get_chart_context", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def get_chart_context(context_ref: str, wait_for_stable: bool = True, detail: Literal["summary", "full", "ohlcv"] = "summary",
                                page_size: Annotated[int, Field(ge=1, le=200, strict=True)] | None = None) -> Annotated[types.CallToolResult, ToolOutput]:
        """Read chart_display for render and visibility evidence (null = unknown, stale = expired), revision, source_chart_session and next action. Use detail=ohlcv for compact loaded bars (page_size 1–200, default 50). Continue rows via read_data_result. Use full for object inventory."""
        from tools.context_response import context_response
        try:
            if page_size is not None and detail != "ohlcv":
                raise LineError("invalid_context_arguments", "page_size 只适用于 detail=ohlcv。")
            data = await stable_observation(lambda: STORE.context(context_ref, summary=detail == "summary", compact_rows=detail == "ohlcv"), wait=wait_for_stable)
            if detail == "ohlcv":
                from tools.context_response import candle_page
                page = candle_page(data, page_size or 50)
                page["chart_display"] = _display_status(STORE._state(context_ref))
                return result(page, json_text(page), error=not page["ok"])
            response = context_response(data, summary=detail == "summary")
            response["chart_display"] = _display_status(STORE._state(context_ref))
            if WORKBUDDY:
                response.update({key: data[key] for key in ("restored_snapshot_at", "snapshot_warning", "drawing_history") if key in data})
                if detail == "full" and hasattr(STORE, "frame_events"):
                    response["frame_events"] = STORE.frame_events(context_ref)
            return result(response, "get_chart_context ok", chart=True)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="list_chart_functions", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def list_chart_functions_tool() -> Annotated[types.CallToolResult, ToolOutput]:
        return result(list_chart_functions(), "list_chart_functions ok", chart=True)

    @mcp.tool(name="list_ta_functions", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def list_ta_functions_tool(group: str | None = None, query: str | None = None,
                                     offset: Annotated[int, Field(ge=0)] = 0, limit: Annotated[int, Field(ge=1, le=50)] = 25) -> Annotated[types.CallToolResult, ToolOutput]:
        try: return result(list_ta_catalog(group=group, query=query, offset=offset, limit=limit), "list_ta_functions ok", chart=True)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="run_ta_function", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def run_ta_function(context_ref: str, expected_revision: Annotated[int, Field(gt=0)], chart_session: str, symbol: str,
                              function: str, parameters: dict[str, int | float] | None = None,
                              price_sources: dict[str, str] | None = None, periods_constant: Annotated[int, Field(ge=2, le=4000)] = 14) -> Annotated[types.CallToolResult, ToolOutput]:
        try: return result(run_ta(STORE, context_ref, expected_revision, chart_session, symbol, function, parameters, price_sources, periods_constant), "run_ta_function ok", chart=True)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="read_ta_result", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def read_ta_result(context_ref: str, expected_revision: Annotated[int, Field(gt=0)], chart_session: str, symbol: str,
                             result_ref: str, output_name: str, offset: Annotated[int, Field(ge=0)] = 0,
                             limit: Annotated[int, Field(ge=1, le=250)] = 200) -> Annotated[types.CallToolResult, ToolOutput]:
        try: return result(read_ta(STORE, context_ref, expected_revision, chart_session, symbol, result_ref, output_name, offset, limit), "read_ta_result ok", chart=True)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="run_chart_function", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def run_chart_function_tool(context_ref: str, expected_revision: Annotated[int, Field(gt=0)], chart_session: str,
                                      symbol: str, function: str, parameters: dict[str, Any]) -> Annotated[types.CallToolResult, ToolOutput]:
        try: return result(run_chart_function(STORE, context_ref, expected_revision, chart_session, symbol, function, parameters), "run_chart_function ok", chart=True)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="draw_chart", structured_output=True)
    async def draw_chart(context_ref: str, symbol: str, request_id: str,
                         drawings: Annotated[list[DrawingRequest], Field(min_length=1, max_length=8)]) -> Annotated[types.CallToolResult, ToolOutput]:
        """Automatic candidates only. For an exact price use prepare_chart_edit with horizontal_line and price, never a numeric label. Analyze and draw 1–8 requested tools in one guarded task. Stable request_id prevents duplicates. Each tool uses shared analysis and reports applied/no_candidate. State commit and optional App receipt do not prove visible pixels. No fetching or guessed anchors. ABC interpretation records price geometry, not Elliott subwave or wave-completion validation; failed review sequences are not drawable candidates."""
        try: return await _drawing_result(draw_many_codex(STORE, context_ref, symbol, request_id, drawings), "drawing task completed; check item outcomes")
        except (LineError, ValueError, TypeError) as exc: return failure(exc)

    @mcp.tool(name="prepare_chart_edit", structured_output=True,
        description=(
            "Prepare a guarded current-chart edit. Read context first, then apply and check status.\n"
            "\n"
            "Explicit bulk cleanup uses edit={kind:all_drawings,action:delete}; removes\n"
            "all drawings only on this chart. Read inventory first; never silently\n"
            "use bulk cleanup when the user requested removal of a single object.\n"
        ))
    async def prepare_chart_edit(context_ref: str, expected_revision: Annotated[int, Field(gt=0)], chart_session: str, symbol: str,
                                 request_id: Annotated[str, Field(min_length=1, max_length=128)], edit: CodexChartEdit) -> Annotated[types.CallToolResult, ToolOutput]:
        try:
            data = _prepared_guidance(STORE.prepare(context_ref, expected_revision, chart_session, symbol, request_id, edit))
            label = "仅生成候选，未提交" if data.get("state_commit") is False else "prepare_chart_edit ok"
            return result(data, label, chart=True)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="apply_chart_edit", structured_output=True)
    async def apply_chart_edit(context_ref: str, candidate_chart_session: str) -> Annotated[types.CallToolResult, ToolOutput]:
        try: return await _drawing_result(STORE.apply(context_ref, candidate_chart_session), "apply_chart_edit committed")
        except LineError as exc:
            if exc.code == "chart_context_unavailable":
                return result({"ok": False, "error": exc.code, "apply_status": "outcome_unknown", "retry_mutation": False,
                               "message": "原图表会话已关闭或过期，无法核实此前是否已应用。重新打开后先核对图形，不要重发。"},
                              "原会话不可用，未重发", error=True)
            return failure(exc)
        except Exception as exc: return failure(exc)

    @mcp.tool(name="get_chart_edit_status", annotations=types.ToolAnnotations(readOnlyHint=True), structured_output=True)
    async def get_chart_edit_status(context_ref: str, candidate_chart_session: str,
                                    wait_ms: Annotated[int, Field(ge=0, le=5000)] = 0) -> Annotated[types.CallToolResult, ToolOutput]:
        try:
            status = await _edit_receipt(context_ref, candidate_chart_session, wait_ms)
            # A UI resource here mounts another chart on every status check.
            return result(status, "get_chart_edit_status ok")
        except Exception as exc: return failure(exc)

    APP_ACTIONS = frozenset({"check_release", "install_update", "activate", "observe", "close", "sync_chart_view", "analyze_kline", "search_symbols", "fetch_candles", "data_source_status",
                             "symbol_directory", "watchlist_get", "watchlist_save", "fetch_market_ticker", "scan_kline", "drawing_templates", "price_alerts", "workbench_apply_template",
                             "fetch_market_pulse", "fetch_market_board_detail", "fetch_security_intelligence",
                             "fetch_security_workspace", "fetch_comparison_candles", "market_ticker",
                             "calculate_chart_indicators", "calc_range", "analyze_key_levels", "test_ftshare_connection",
                             "configure_session_key", "clear_session_key", "share_ftshare", "workbench_run_ta", "workbench_run_chart_function",
                             "workbench_prepare_edit", "workbench_apply_edit", "workbench_edit_status", "workbench_draw_many", "ack_render"})

    @mcp.tool(name="ft_kline_app_action", meta={"ui": {"resourceUri": APP_RESOURCE_URI, "visibility": ["app"]}}, structured_output=True)
    async def ft_kline_app_action(action: str, arguments: dict[str, Any], app_instance: str) -> Annotated[types.CallToolResult, ToolOutput]:
        """Private MCP App bridge. Model-visible tools cannot invoke this action."""
        if action not in APP_ACTIONS and not (WORKBUDDY and action == "open_panel"): return result({"ok": False, "error": "unsupported_app_action"}, "unsupported_app_action", error=True)
        try:
            if action == "activate": data = STORE.claim(str(arguments.get("context_ref") or ""), app_instance)
            elif action == "open_panel":
                ref = str(arguments.get("context_ref") or "")
                state = STORE._state(ref, app_instance=app_instance)
                if arguments.get("chart_session") != state.chart_session or arguments.get("revision") != state.revision:
                    raise LineError("chart_context_revision_conflict", "图表已变化，请从最新图表打开右侧栏。")
                if arguments.get("automatic") is True and (
                    state.panel_launch_revision != state.revision
                    or time.monotonic() >= state.panel_launch_until
                ):
                    return result({"ok": False, "error": "panel_launch_expired"}, "panel_launch_expired", error=True)
                state.panel_launch_until = 0.0
                data = {"ok": True, "chart_payload": STORE.chart_payload(ref, app_instance=app_instance)}
            elif action == "observe":
                state = STORE._state(str(arguments.get("context_ref") or ""), app_instance=app_instance, claim=True)
                _record_display(state, app_instance, arguments.get("display"))
                displayed = state.display_receipts.get(app_instance)
                visible_chart = (displayed and displayed[:2] == (state.chart_session, state.revision)
                                 and displayed[4] is True and time.monotonic() - displayed[2] < 4)
                if (WORKBUDDY and arguments.get("wait_for_edit") is True
                        and arguments.get("check_edit") is True
                        and (visible_chart or (arguments.get("panel") is True and arguments.get("panel_rendered") is True))
                        and arguments.get("session") == state.chart_session):
                    # Wait on this panel's version so a commit need not wait
                    # for the browser's next polling interval. Release the
                    # event loop to serve the commit and later render receipt.
                    session = state.chart_session
                    deadline = time.monotonic() + 1.2
                    watchers = state.workbuddy_edit_watchers
                    watch = (object(), state.revision)
                    watchers[app_instance] = watch
                    try:
                        while state.chart_session == session and time.monotonic() < deadline:
                            await asyncio.sleep(0.04)
                            state = STORE._state(state.context_ref, app_instance=app_instance)
                    finally:
                        if watchers.get(app_instance) == watch:
                            watchers.pop(app_instance, None)
                if WORKBUDDY and hasattr(STORE, "record_frame"):
                    STORE.record_frame(state, app_instance, arguments.get("surface"), arguments.get("lifecycle"))
                selected = arguments.get("selected_drawing_id")
                if "selected_drawing_id" in arguments:
                    state.selected_drawing_id = selected if any(d["id"] == selected for d in STORE.context(state.context_ref)["drawings"]) else None
                data = {"ok": True, "context_ref": state.context_ref, "revision": state.revision, "chart_session": state.chart_session}
                if WORKBUDDY:
                    data["symbol"] = state.payload.get("symbol")
                    if state.restored_at:
                        data["restored_snapshot_at"] = state.restored_at
                    if state.save_failed:
                        data["snapshot_warning"] = "local_snapshot_unavailable"
                    if arguments.get("panel") is True and arguments.get("include_tabs") is True:
                        data["inactive_charts"] = list(state.inactive_charts.values())
                # Some hosts ignore launchSurface on model-originated calls.
                # WorkBuddy can remount an inline card before it becomes visible.
                # Consume its grant only when the matching panel request arrives.
                if arguments.get("mount_session") == state.chart_session and state.panel_launch_until:
                    launch_fresh = state.revision == state.panel_launch_revision and time.monotonic() < state.panel_launch_until
                    if launch_fresh:
                        data["launch_panel"] = True
                    if not WORKBUDDY or not launch_fresh:
                        state.panel_launch_until = 0.0
                if not WORKBUDDY and arguments.get("check_edit") is True:
                    current = _current_commit(state)
                    if (current and arguments.get("symbol") == state.payload.get("symbol")
                            and arguments.get("interval") == state.payload.get("interval")):
                        data.update(candidate_chart_session=current.token, apply_status="applied")
                        if arguments.get("session") != state.chart_session:
                            data["chart_payload"] = STORE.chart_payload(state.context_ref)
                if WORKBUDDY and arguments.get("check_edit") is True:
                    # Only a committed edit on this exact context can refresh a
                    # card. Never return a prepared candidate or a local view.
                    if (arguments.get("include_history") or arguments.get("session") != state.chart_session) and hasattr(STORE, "history_hint"):
                        data["drawing_history"] = STORE.history_hint(state)
                    if arguments.get("panel") is True and arguments.get("panel_rendered") is True and arguments.get("session") == state.chart_session:
                        state.panel_seen = (app_instance, state.chart_session, time.monotonic())
                    if state.panel_seen:
                        owner, session, seen = state.panel_seen
                        data["panel_visible"] = (owner != app_instance and owner in state.app_instances and
                                                 session == state.chart_session and time.monotonic() - seen < 8)
                    current = _current_commit(state)
                    changed = arguments.get("session") != state.chart_session
                    if changed and (arguments.get("panel") is True or state.restored_at):
                        # WorkBuddy remounts the original tool result on task return.
                        # Restore only this capability's validated, committed views.
                        data.update(panel_snapshot=True, chart_payload=STORE.chart_payload(state.context_ref),
                                    inactive_charts=list(state.inactive_charts.values()))
                    if current and changed:
                        data.update(candidate_chart_session=current.token, apply_status="applied",
                                    chart_payload=STORE.chart_payload(state.context_ref))
                        if hasattr(STORE, "record_edit_stage"):
                            STORE.record_edit_stage(state, "edit_observe_reply_panel" if arguments.get("panel") is True else "edit_observe_reply_inline")
            elif action == "close": STORE.close(str(arguments.get("context_ref") or ""), app_instance=app_instance); data = {"ok": True}
            elif action == "sync_chart_view":
                context_ref = _app_context(arguments, app_instance)
                state = STORE._state(context_ref, app_instance=app_instance)
                if arguments.get("base_session") != state.chart_session or arguments.get("base_revision") != state.revision:
                    raise LineError("chart_context_revision_conflict", "图表已变化，请回到最新图表核对标的。")
                previous = state.payload
                data = STORE.sync_view(context_ref, arguments.get("payload"), app_instance=app_instance)
                if WORKBUDDY and previous.get("symbol") != data["symbol"]:
                    state.selected_drawing_id = None
                    tabs = state.inactive_charts
                    tabs.pop(data["symbol"], None)
                    if previous.get("symbol"):
                        tabs[previous["symbol"]] = previous
                    while len(tabs) > 7:
                        del tabs[next(iter(tabs))]
                if WORKBUDDY and hasattr(STORE, "save_view"):
                    STORE.save_view(state)
            elif action == "share_ftshare":
                _app_context(arguments, app_instance)
                data = credential_sharing.change(SHARE_TARGET, arguments)
                clear_provider_caches()
            elif action in {"configure_session_key", "clear_session_key"}:
                state = STORE._state(_app_context(arguments, app_instance))
                data = _host_settings(state, action, arguments)
            elif action == "workbench_run_ta":
                _app_context(arguments, app_instance); data = run_ta(STORE, **arguments)
            elif action == "workbench_run_chart_function":
                _app_context(arguments, app_instance); data = run_chart_function(STORE, **arguments)
            elif action == "workbench_draw_many":
                _app_context(arguments, app_instance)
                data = draw_many_codex(STORE, **arguments)
            elif action == "workbench_apply_template":
                _app_context(arguments, app_instance)
                item = next((item for item in template_state.get("templates", []) if item["name"] == arguments.get("name")), None)
                if item is None: raise LineError("template_not_found", "请先保存模板。")
                data = draw_many_codex(STORE, arguments["context_ref"], arguments["symbol"], arguments["request_id"], template_drawings(item))
            elif action == "drawing_templates":
                from tools.drawing_templates import template_operation
                _app_context(arguments, app_instance, consume=True)
                data, _ = template_operation(template_state, **arguments)
                data["storage_scope"] = "codex_mcp_session"
            elif action == "scan_kline":
                ref = _app_context(arguments, app_instance, consume=True)
                with _session_credential(ref): data = scan_symbols(ScanRequest.model_validate(arguments["request"]), fetch=fetch_candles, resolve=resolve_symbol)
            elif action == "price_alerts":
                _app_context(arguments, app_instance, consume=True)
                data = {"ok": False, "error": "background_alerts_require_harness", "message": "后台监测需要本地 DeepSeek Harness 行情服务；Codex App 不提供关闭后推送。"}
            elif action == "workbench_prepare_edit":
                _app_context(arguments, app_instance)
                arguments["edit"] = CodexChartEdit.model_validate(arguments.get("edit"))
                data = STORE.prepare(**arguments)
            elif action == "workbench_apply_edit":
                _app_context(arguments, app_instance); data = STORE.apply(**arguments)
            elif action == "workbench_edit_status":
                _app_context(arguments, app_instance); data = STORE.status(**arguments)
            elif action == "ack_render":
                if not arguments.get("rendered_session") or type(arguments.get("rendered_revision")) is not int or type(arguments.get("rendered")) is not bool:
                    raise LineError("chart_context_revision_conflict", "请重新打开图表后确认当前版本。")
                ref = _app_context(arguments, app_instance)
                display = arguments.pop("display", None)
                if WORKBUDDY and hasattr(STORE, "record_edit_stage"):
                    state = STORE._state(ref)
                    STORE.record_frame(state, app_instance, arguments.pop("surface", None), arguments.pop("lifecycle", None))
                    if arguments["rendered_revision"] == state.revision and arguments["rendered_session"] == state.chart_session:
                        STORE.record_edit_stage(state, "edit_ack_arrived")
                data = STORE.acknowledge(**arguments)
                if data["ui_receipt"] == "rendered" and data["current_edit"]:
                    if WORKBUDDY:
                        _record_display(STORE._state(ref), app_instance, display)
                        if hasattr(STORE, "record_edit_stage"):
                            STORE.record_edit_stage(STORE._state(ref), "edit_ack_saved")
                    candidate = STORE._state(ref).candidates[data["candidate_chart_session"]]
                    if candidate.edit["kind"] == "drawing_history":
                        event = candidate.edited_payload["drawing_history_event"]
                        data["drawing_history"] = {"history_session": event["session"],
                                                   "history_direction": "redo" if event["direction"] == "undo" else "undo"}
            elif action == "analyze_kline":
                context_ref = _app_context(arguments, app_instance, consume=True)
                with _session_credential(context_ref): analyzed = analyze_symbol(**arguments)
                data = _attach_chart(analyzed, inherit_context_ref=context_ref) if analyzed.get("ok") else analyzed
            elif action == "search_symbols":
                _app_context(arguments, app_instance, consume=True); data = search_symbols(**arguments)
            elif action == "fetch_candles":
                context_ref = _app_context(arguments, app_instance, consume=True)
                if foreign_provider.get() and foreign_market(str(arguments.get("symbol", ""))):
                    # This provider has its own auth. Never hold a process-wide
                    # FtShare credential override across an await.
                    data = await asyncio.to_thread(fetch_candles, **arguments)
                else:
                    with _session_credential(context_ref): data = fetch_candles(**arguments)
            elif action == "check_release":
                _app_context(arguments, app_instance)
                from codex_runtime import managed_update, release_checks
                data = await release_checks.check(WORKBUDDY, arguments, _latest_release)
                host = "workbuddy" if WORKBUDDY else "codex"
                package_root = Path(__file__).resolve().parent
                managed = managed_update.installation(host, package_root)
                if managed:
                    data["update_source"] = "managed"
                    rollback = managed[1].get("rolled_back_from")
                    if isinstance(rollback, str):
                        data["update_rolled_back_from"] = rollback
                else:
                    cache = Path.home() / (".workbuddy" if WORKBUDDY else ".codex") / "plugins"
                    data["update_source"] = "host_market" if package_root.is_relative_to(cache) else "unmanaged"
            elif action == "install_update":
                _app_context(arguments, app_instance)
                from codex_runtime import managed_update
                host = "workbuddy" if WORKBUDDY else "codex"
                data = await asyncio.to_thread(managed_update.update, host, Path(__file__).resolve().parent,
                                               arguments.get("target_version"))
            elif action == "data_source_status":
                context_ref = _app_context(arguments, app_instance)
                with _session_credential(context_ref) as source: data = _data_source_payload(source, chart_scope=True)
                data["sharing"] = credential_sharing.options(SHARE_TARGET)
            elif action == "symbol_directory":
                context_ref = _app_context(arguments, app_instance)
                with _session_credential(context_ref): data = symbol_directory(force_refresh=bool(arguments.get("refresh", False)))
            elif action == "watchlist_get":
                data = STORE.get_watchlist(_app_context(arguments, app_instance), app_instance=app_instance)
            elif action == "watchlist_save":
                data = STORE.save_watchlist(_app_context(arguments, app_instance), arguments.get("watchlist"), app_instance=app_instance)
            elif action == "calculate_chart_indicators":
                _app_context(arguments, app_instance, consume=True); data = calculate_chart_indicators(**arguments)
            elif action == "calc_range":
                _app_context(arguments, app_instance, consume=True); data = {"ok": True, **calc_range(**arguments)}
            elif action == "analyze_key_levels":
                _app_context(arguments, app_instance, consume=True); data = _key_levels_from_rows(arguments.get("symbol"), arguments.get("rows"))
            elif action == "test_ftshare_connection":
                context_ref = _app_context(arguments, app_instance, consume=True)
                with _session_credential(context_ref) as source: data = test_ftshare_connection()
                data["persistent"] = source in LOCAL_SOURCES
                data["credential_source"] = source
            else:
                context_ref = _app_context(arguments, app_instance, consume=True)
                market_action = {
                    "fetch_market_ticker": fetch_market_ticker, "market_ticker": fetch_market_ticker,
                    "fetch_market_pulse": fetch_market_pulse,
                    "fetch_market_board_detail": fetch_market_board_detail,
                    "fetch_security_intelligence": fetch_security_intelligence,
                    "fetch_security_workspace": fetch_security_workspace,
                    "fetch_comparison_candles": fetch_comparison_candles,
                }[action]
                with _session_credential(context_ref): data = market_action(**arguments)
            return result(data, "app action ok" if data.get("ok") else str(data.get("message") or data.get("error")),
                          error=not data.get("ok", False), chart=True,
                          workbuddy_surface="panel" if action == "open_panel" else None)
        except Exception as exc:
            return failure(exc)


if __name__ == "__main__":
    mcp.run()
