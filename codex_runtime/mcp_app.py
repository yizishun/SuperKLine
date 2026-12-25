"""MCP Apps resource assembly for the Codex Desktop chart."""
from __future__ import annotations

import base64
import json
from functools import lru_cache
from pathlib import Path

from .state import APP_RESOURCE_URI, MCP_APP_MIME

ROOT = Path(__file__).resolve().parents[1]
APP_META = {"ui": {"resourceUri": APP_RESOURCE_URI, "prefersBorder": False,
                    "csp": {"connectDomains": [], "resourceDomains": []}}}


def _bridge() -> str:
    """Return a standards-based ui/* bridge; no DSH loopback protocol is used."""
    return r'''<script>
(() => {
  const workBuddy = false;
  const parent = window.parent === window ? null : window.parent;
  const pending = new Map(); let serial = 0, mounted = false, first = true, buffered = null, lastDeliveryKey = '', activeContextRef = '';
  let resolvePayload, rejectPayload, resolveHost, rejectHost;
  const payloadReady = new Promise((resolve, reject) => { resolvePayload = resolve; rejectPayload = reject; }); payloadReady.catch(() => {});
  // A WorkBuddy tab may receive its original tool result only after it is
  // selected. Keep the one-shot readiness promise alive for that late result.
  let waiting;
  const payloadTimer = setTimeout(() => {
    if (!first || window.__DSH_KLINE_DISPOSED__) return;
    if (!workBuddy) {
      rejectPayload(new Error('Chart result was not delivered to the App. Reopen the original chart and check get_chart_edit_status before editing. Do not replay a submitted edit.'));
      return;
    }
    mark('waiting-for-result');
    waiting = document.createElement('div');
    waiting.setAttribute('role', 'status');
    waiting.style.cssText = 'position:fixed;inset:0;z-index:9999;display:grid;place-items:center;padding:24px;background:var(--bg);color:var(--text);font:14px/1.6 system-ui';
    waiting.textContent = hostElement.lang.startsWith('en')
      ? 'Waiting for the original chart. In the right panel, click + and select the chart, or ask to reopen the original chart in this task.'
      : '正在等待原图。请点右栏「＋」重新选择图表，或在本任务中说「恢复原图，保留画线」。';
    document.body?.append(waiting);
  }, workBuddy ? 8000 : 20000);
  const hostReady = new Promise((resolve, reject) => { resolveHost = resolve; rejectHost = reject; }); hostReady.catch(() => {});
  const appInstance = `ft-kline-${crypto.randomUUID()}`;
  let hostContext = { displayMode: 'inline', availableDisplayModes: ['inline'] };
  const hostElement = document.createElement('div');
  const paletteKeys = ['--color-background-primary', '--color-background-secondary',
    '--color-border-primary', '--color-border-secondary', '--color-text-primary', '--color-text-secondary'];
  let paletteRevision = 0;
  function applyHostAppearance(context) {
    hostElement.lang = hostContext.locale || navigator.language || 'en';
    if (hostElement.dataset.theme !== (hostContext.theme || '')) hostElement.dataset.theme = hostContext.theme || '';
    if (!Object.hasOwn(context, 'styles')) return;
    const variables = context.styles?.variables;
    const root = document.documentElement;
    let changed = false;
    for (const key of paletteKeys) {
      const candidate = variables?.[key];
      const value = typeof candidate === 'string' && !/var\(|currentcolor|^(?:inherit|initial|unset|revert)/i.test(candidate.trim())
        && window.CSS?.supports('color', candidate) ? candidate.trim() : '';
      if (root.style.getPropertyValue(key) === value) continue;
      if (value) root.style.setProperty(key, value);
      else root.style.removeProperty(key);
      changed = true;
    }
    if (changed) hostElement.dataset.paletteRevision = String(++paletteRevision);
  }
  const post = message => parent?.postMessage({ jsonrpc: '2.0', ...message }, '*');
  const request = (method, params = {}, timeout = 60000) => new Promise((resolve, reject) => {
    if (!parent) return reject(new Error('MCP Apps host is unavailable'));
    const id = `ft-kline-${++serial}`;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`${method} timed out`)); }, timeout);
    pending.set(id, { resolve, reject, timer }); post({ id, method, params });
  });
  // Desktop hosts can attach the first tool result to ui/initialize, while
  // subsequent results arrive through ui/notifications/tool-result.  Consume
  // both shapes so the chart never waits forever for a notification that was
  // already delivered with initialization.
  const extractDelivery = value => {
    const pendingValues = [value]; const seen = new Set();
    while (pendingValues.length) {
      const current = pendingValues.shift();
      if (!current || (typeof current !== 'object' && !Array.isArray(current)) || seen.has(current)) continue;
      seen.add(current);
      const payload = current.chart_payload || current;
      // Indicator calculations also contain chartCommands, but are not full
      // chart sessions. Delivering them here would replace the active session
      // with a payload that has no context_ref, breaking the next App action.
      if (Array.isArray(payload?.chartCommands) && payload?.context_ref) {
        const candidate = current.candidate_chart_session || payload.candidate_chart_session;
        return { payload, candidate: current.apply_status !== 'applied' ? null : candidate };
      }
      for (const field of ['structuredContent', 'result', 'toolResult', 'toolOutput', 'params', 'mcp_tool_result', 'mcpToolResult', 'call_tool_result', 'callToolResult', 'toolResponseMetadata']) {
        if (current[field]) pendingValues.push(current[field]);
      }
    }
    return null;
  };
  const consumeDelivery = value => {
    const delivery = extractDelivery(value);
    if (workBuddy && delivery?.candidate) mark('edit_result_received', delivery.payload.revision);
    return delivery ? deliver(delivery.payload, delivery.candidate) : Promise.resolve();
  };
  // ChatGPT's compatibility bridge preserves the first result here on hosts
  // that do not attach it to ui/initialize or replay it as a notification.
  // Read it only as a fallback; MCP ui/* remains the primary protocol.
  const consumeCompatibilityResult = async () => {
    const openai = window.openai;
    if (!openai) return;
    await consumeDelivery(openai.toolResponseMetadata);
    await consumeDelivery(openai.toolOutput);
  };
  // Keep display evidence separate from edit acknowledgment. The host can
  // change tabs, fold a card, or scroll it offscreen after a successful draw.
  let inViewport = null;
  const displayReport = () => {
    const chart = window.__DSH_CHART_SESSION__;
    const el = document.getElementById?.('klineChart');
    if (!chart || !el || window.__DSH_KLINE_DISPOSED__) return;
    let rendered = false;
    try { rendered = !!window.__DSH_KLINE_RENDERED__?.(chart); } catch { return; }
    const hidden = document.hidden || !rendered || !el.getClientRects?.().length ||
      window.getComputedStyle?.(el)?.visibility === 'hidden';
    return {session:chart.chart_session, revision:chart.revision, symbol:chart.symbol,
      surface:hostContext.displayMode, rendered, visible:hidden ? false : inViewport};
  };
  let unwatchDisplay;
  const watchDisplay = () => {
    unwatchDisplay?.();
    const el = document.getElementById?.('klineChart');
    if (!el || !window.IntersectionObserver) return;
    const update = () => {
      const ref = window.__DSH_CHART_SESSION__?.context_ref;
      if (ref && !window.__DSH_KLINE_DISPOSED__) void action('observe', {context_ref:ref}).catch(() => {});
    };
    const observer = new window.IntersectionObserver(([entry]) => {
      inViewport = entry.isIntersecting && entry.intersectionRatio > 0;
      update();
      if (workBuddy && mounted) launchFreshPanel();
    });
    observer.observe(el);
    document.addEventListener('visibilitychange', update);
    unwatchDisplay = () => {
      observer.disconnect();
      document.removeEventListener('visibilitychange', update);
      unwatchDisplay = null;
    };
    if (!workBuddy) window.addEventListener('pagehide', unwatchDisplay, {once:true});
  };
  const action = (actionName, arguments_ = {}, timeout) => hostReady.then(() => request('tools/call', {
    ...(workBuddy && actionName === 'open_panel' ? {_meta: {workbuddy: {ui: {launchSurface: 'panel'}}}} : {}),
    name: 'ft_kline_app_action', arguments: { action: actionName, arguments: (() => {
      if (actionName === 'observe' && arguments_.context_ref === window.__DSH_CHART_SESSION__?.context_ref) {
        const display = displayReport();
        if (display) arguments_ = { ...arguments_, display };
        // Repeat the bounded tail on the next read if a suspended host lost
        // a message. The backend deduplicates per renderer, never per symbol.
        if (workBuddy) arguments_ = { ...arguments_, lifecycle: lifecycle.slice(-8), surface: hostContext.displayMode };
      }
      const contextRef = arguments_.context_ref || window.__DSH_CHART_SESSION__?.context_ref || activeContextRef;
      return contextRef && actionName !== 'activate' ? { ...arguments_, context_ref: contextRef } : arguments_;
    })(), app_instance: appInstance },
  }, timeout)).then(async result => {
    const value = result?.structuredContent || result?.result?.structuredContent || result;
    if (!arguments_.check_edit && actionName !== 'open_panel') await consumeDelivery(result);
    return value;
  });
  const refreshObservation = async (mount = false) => {
    const active = window.__DSH_CHART_SESSION__;
    const ref = active?.context_ref;
    if (!ref) return null;
    const observed = await action('observe', { context_ref: ref,
      ...(mount === true ? {mount_session: window.__DSH_CHART_SESSION__.chart_session} : {}),
      selected_drawing_id: window.__DSH_KLINE_SELECTED_DRAWING__?.() || null });
    if (active !== window.__DSH_CHART_SESSION__ || window.__DSH_KLINE_DISPOSED__) return null;
    if (!observed?.ok) return observed;
    const key = String(observed.chart_session || '');
    window.__DSH_KLINE_OBSERVATION__ = { ok: true, context_ref: observed.context_ref, revision: observed.revision,
      source_status: { phase: 'aligned' }, observed_source_key: key };
    window.__DSH_KLINE_INITIAL_CHART_SESSION__ = key;
    window.__DSH_KLINE_SOURCE_KEY__ = () => key;
    return observed;
  };
  const deliver = async (payload, candidate) => {
    if (window.__DSH_KLINE_DISPOSED__ || !payload || !Array.isArray(payload.chartCommands)) return;
    const active = window.__DSH_CHART_SESSION__;
    if (active && ((payload.context_ref === active.context_ref && payload.revision < active.revision) ||
        (payload.context_ref !== active.context_ref && (workBuddy || candidate)))) return;
    if (candidate) payload.drawing_only = true;
    const deliveryKey = [payload.context_ref || '', payload.chart_session || payload.source_chart_session || '', payload.revision || '', candidate || ''].join('|');
    if (deliveryKey && deliveryKey === lastDeliveryKey) return;
    if (payload.context_ref) activeContextRef = String(payload.context_ref);
    payload._live_chart_session = payload.chart_session || payload.source_chart_session;
    window.__DSH_CHART_SESSION__ = payload;
    // The first chart result is consumed before the shared chart view starts.
    // Preserve it as the active App-owned session before resolving readiness:
    // `init()` and the App-only bridge both read this exact object.  Resolving
    // first left the view visually populated but unable to claim its context,
    // so manual workbench actions failed with “no available chart session”.
    if (first) {
      lastDeliveryKey = deliveryKey;
      first = false;
      clearTimeout(payloadTimer);
      waiting?.remove();
      if (workBuddy) mark('result');
      if (candidate) initialEdit = {payload, candidate};
      window.__DSH_CHART_SESSION__ = payload;
      resolvePayload(payload);
      return;
    }
    if (!mounted) { buffered = { payload, candidate }; return; }
    const targets = candidate ? window.__DSH_KLINE_CHANGE_TARGETS__?.(payload.chartCommands) : undefined;
    // An applied edit already contains the authoritative candle window.
    // Recomputing the local range here would post sync_chart_view, rotate
    // the committed revision and overwrite the edit with old drawing data.
    if (candidate || (workBuddy && payload.drawing_only)) {
      payload.drawing_only = true;
      window.rememberAnalysisCommands?.(payload);
    }
    if (workBuddy && candidate) mark('edit_draw_begin', payload.revision);
    await window.handleToolResult({ structuredContent: payload });
    if (workBuddy && candidate) mark('edit_draw_end', payload.revision);
    lastDeliveryKey = deliveryKey;
    if (workBuddy && candidate) {
      // The mounted frame already owns this context. A separate context
      // observation must not gate the committed edit's render receipt.
      await confirmEdit(payload, candidate, targets);
      await refreshObservation().catch(console.warn);
      return;
    }
    await refreshObservation().catch(console.warn);
    await confirmEdit(payload, candidate, targets);
  };
  let historySession, launchDeadline = 0, launchWhenReady, openPanel, panelButton, tabsLoaded = false, summary, keepInline = false, snapshotLabel = '';
  // WorkBuddy 5.13.2 ignores reports below 40px and clamps the inline
  // container to at least 160px. Report that floor while only showing the header.
  const workBuddyFoldedHeight = 160;
  const launchFreshPanel = () => {
    const chart = launchWhenReady;
    if (!chart || document.hidden || window.__DSH_KLINE_DISPOSED__ ||
        hostContext.displayMode !== 'inline') return;
    if (chart !== window.__DSH_CHART_SESSION__) { launchWhenReady = null; return; }
    if (window.IntersectionObserver && inViewport !== true) return;
    if (!window.__DSH_KLINE_RENDERED__?.(chart)) return;
    launchWhenReady = null;
    void openPanel?.(true);
  };
  const foldInline = collapsed => {
    if (!summary || summary.hidden === !collapsed) return;
    const chart = window.__DSH_CHART_SESSION__;
    summary.textContent = [...new Set([chart?.name, chart?.symbol, hostElement.lang.startsWith('en') ? 'Show chart' : '展开图表'].filter(Boolean))].join(' · ');
    summary.hidden = !collapsed;
    document.documentElement.classList.toggle('wb-folded', collapsed);
    post({method:'ui/notifications/size-changed',params:{height:collapsed ? workBuddyFoldedHeight : enlarged ? 760 : 540}});
    if (!collapsed) window.recalcChartHeight?.();
  };
  // Per-frame, bounded diagnostics. Never persist task or chart identifiers.
  const lifecycle = [];
  let eventNumber = 0;
  const mark = (event, revision) => {
    lifecycle.push({at: Date.now(), seq: ++eventNumber, event, ...(revision ? {revision} : {})});
    if (lifecycle.length > 32) lifecycle.shift();
  };
  let epoch = 0, detachLifecycle, resumePanel;
  let panelStatus, initialEdit, expandButton, enlarged = false, checking = false, checkTimer, checkActive = false;
  // Some hosts keep showing only the original analysis card. Reconcile
  // visible cards without replaying writes or crossing local tab changes.
  const showPanelState = message => {
    if (!panelStatus) return;
    const payload = window.__DSH_CHART_SESSION__;
    const en = hostElement.lang.startsWith('en');
    if (payload?.symbol) {
      document.title = [...new Set([payload.name, payload.symbol, en ? 'Super K-Line' : '超级K线'].filter(Boolean))].join(' · ');
    }
    const confirming = payload && payload === pendingPayload ? (en ? 'Confirming drawing' : '正在确认画线') : '';
    const label = message || [snapshotLabel, confirming].filter(Boolean).join(' · ');
    panelStatus.hidden = !label;
    if (panelStatus.textContent !== label) panelStatus.textContent = label;
    panelStatus.title = label;
  };
  // Schedule after each completed read. The shared view defines a global
  // setInterval for changing candle periods, so it is not a browser timer.
  const stopChecks = () => {
    checkActive = false;
    clearTimeout(checkTimer);
  };
  const startChecks = () => {
    if (checkActive || window.__DSH_KLINE_DISPOSED__) return;
    checkActive = true;
    void checkEdit();
  };
  const panelSnapshot = (current, result) => {
    const next = result?.chart_payload;
    if (!result?.ok || !result.panel_snapshot || !current?.context_ref ||
        result.context_ref !== current.context_ref || next?.context_ref !== current.context_ref ||
        !Array.isArray(next.chartCommands) || !next.chart_session ||
        next.revision !== result.revision || next.chart_session !== result.chart_session) return;
    if (next.revision > current.revision || (result.restored_snapshot_at &&
        next.revision === current.revision && next.chart_session !== current.chart_session)) return next;
  };
  const checkEdit = async () => {
    const current = window.__DSH_CHART_SESSION__;
    if (checking || !checkActive || window.__DSH_KLINE_DISPOSED__) return;
    const started = epoch;
    checking = true;
    let watchingEdit = false;
    try {
      if (document.hidden || !current?.context_ref) return;
      const panelRendered = !!panelStatus && !!window.__DSH_KLINE_RENDERED__?.(current);
      const visibleInline = !panelStatus && (!summary || summary.hidden) && inViewport === true &&
        !!window.__DSH_KLINE_RENDERED__?.(current);
      watchingEdit = (visibleInline || (panelRendered && tabsLoaded)) &&
        historySession === current.chart_session;
      const result = await action('observe', {
        context_ref: current.context_ref, check_edit: true,
        include_history: historySession !== current.chart_session,
        panel: !!panelStatus, panel_rendered: panelRendered,
        include_tabs: !!panelStatus && !tabsLoaded,
        wait_for_edit: watchingEdit,
        session: current.chart_session,
      });
      if (started !== epoch || !checkActive || document.hidden || current !== window.__DSH_CHART_SESSION__ || window.__DSH_KLINE_DISPOSED__) return;
      const en = hostElement.lang.startsWith('en');
      if (!result?.ok) { foldInline(false); showPanelState(en ? 'Chart disconnected' : '图表连接已断开'); stopChecks(); return; }
      const next = result.chart_payload;
      if (result.candidate_chart_session && next?.context_ref === current.context_ref) {
        mark('edit_observe_received', next.revision);
      }
      snapshotLabel = result.snapshot_warning ? (en ? 'Chart not saved' : '图表未保存') :
        result.restored_snapshot_at ? (en ? 'Restored snapshot' : '已恢复快照') : '';
      if (panelButton && summary) {
        const badge = document.getElementById('wb-snapshot');
        if (badge) {
          badge.hidden = !snapshotLabel;
          badge.textContent = snapshotLabel;
          badge.title = result.restored_snapshot_at ? new Date(result.restored_snapshot_at * 1000).toLocaleString() : badge.textContent;
        }
      }
      const recovering = result.restored_snapshot_at && next?.symbol === current.symbol;
      if ((panelStatus || recovering) && panelSnapshot(current, result)) {
        next.drawing_only = true;
        await deliver(next, result.apply_status === 'applied' ? result.candidate_chart_session : null);
        if (window.__DSH_CHART_SESSION__ === next) {
          window.restoreWorkBuddyTabs?.(result.inactive_charts);
          tabsLoaded = true;
        }
      } else if (panelStatus && !tabsLoaded && result.context_ref === current.context_ref &&
                 result.chart_session === current.chart_session && result.revision === current.revision) {
        if (result.inactive_charts?.length) window.restoreWorkBuddyTabs?.(result.inactive_charts);
        tabsLoaded = true;
      } else if (next?.context_ref === current.context_ref && next.symbol === current.symbol &&
          next.interval === current.interval && next.revision > current.revision &&
          result.apply_status === 'applied' && result.candidate_chart_session && !result.panel_snapshot) {
        await deliver(next, result.candidate_chart_session);
      }
      if (started !== epoch || window.__DSH_KLINE_DISPOSED__) return;
      const displayed = window.__DSH_CHART_SESSION__;
      if (result.context_ref === displayed?.context_ref && result.chart_session === displayed?.chart_session &&
          result.revision === displayed?.revision && window.__DSH_KLINE_RENDERED__?.(displayed)) {
        // A restored snapshot rotates edit authority, even at the same
        // revision. Drop the previous process's undo tokens only after the
        // replacement session is visible and its geometry has been verified.
        const reset = Boolean(result.restored_snapshot_at && result.panel_snapshot &&
          !result.candidate_chart_session && current.chart_session !== displayed.chart_session);
        if (result.drawing_history || reset) window.restoreWorkBuddyHistory?.(result.drawing_history, reset);
        if (result.drawing_history || !result.candidate_chart_session) historySession = displayed.chart_session;
      }
      if (result.panel_visible && result.context_ref === current.context_ref &&
          result.chart_session === window.__DSH_CHART_SESSION__?.chart_session) {
        launchWhenReady = null;
        if (!keepInline) foldInline(true);
      }
      else if (!result.panel_visible && Date.now() >= launchDeadline) foldInline(false);
      launchFreshPanel();
      showPanelState();
    } catch {
      if (started === epoch) {
        foldInline(false);
        showPanelState(hostElement.lang.startsWith('en') ? 'Chart sync interrupted' : '图表同步中断');
        stopChecks();
      }
    }
    finally {
      // A suspended frame can lose an outstanding reply. Only the active
      // generation owns the timer, even if an older read eventually returns.
      if (started === epoch) {
        checking = false;
        if (checkActive && !window.__DSH_KLINE_DISPOSED__) {
          checkTimer = setTimeout(checkEdit, watchingEdit ? 150 : panelStatus ? 700 : 3500);
        }
      }
    }
  };
  const setFocus = active => {
    document.documentElement?.classList?.toggle('wb-chart-focus', active);
    window.recalcChartHeight?.();
  };
  const updateExpand = () => {
    if (!expandButton) return;
    const full = hostContext.displayMode === 'fullscreen';
    const en = hostElement.lang.startsWith('en');
    const label = full || enlarged ? (en ? 'Restore chart' : '还原图表')
      : (en ? 'Focus inline chart' : '聚焦内嵌图表');
    expandButton.title = label;
    expandButton.setAttribute('aria-label', label);
    expandButton.setAttribute('aria-pressed', String(full || enlarged));
  };
  const installExpand = () => {
    const settings = document.querySelector('.settings-menu-wrap');
    if (!settings) return;
    const style = document.createElement('style');
    style.textContent = `
      html.wb-folded, html.wb-folded body { min-height:0!important; height:38px!important; overflow:hidden }
      .wb-folded #viewShell { display:none!important }
      .wb-card-header { position:relative; display:flex; align-items:center; gap:4px; flex:none;
        height:38px; padding:0 12px; color:var(--text-soft); border-bottom:1px solid var(--border);
        box-sizing:border-box }
      .wb-card-header ~ #viewShell { height:calc(100dvh - 38px) }
      .wb-folded .wb-card-title, .wb-folded .wb-focus { display:none }
      .wb-summary:not([hidden]) { display:flex; align-items:center; gap:8px; height:100%; min-width:0;
        padding:0 4px 0 0; border:0; border-radius:6px; background:transparent; color:var(--text-soft);
        font:inherit; cursor:pointer; text-align:left }
      .wb-summary::before { content:'›'; font-size:19px; line-height:1 }
      .wb-summary:hover { color:var(--text) }
      @media (max-height:500px) {
        html:not(.wb-chart-focus):has(.wb-panel):has(#chartWorkspacePanel:not([hidden])) :is(#timebar,#securityNav,#marketTicker,#workspaceTabbar,#chartMeta,.toolbar) { display:none!important }
        html:not(.wb-chart-focus):has(.wb-panel) #klineChart { --wb-preview:1 }
      }
      .wb-chart-focus:has(#chartWorkspacePanel:not([hidden])) :is(#timebar,#securityNav,#marketTicker,#workspaceTabbar,#chartMeta) { display:none!important }
      .wb-chart-focus .workspace-bar { position:sticky; top:0; z-index:30 }
      .workspace-bar .symbol-search { position:relative; inset:auto; transform:none; flex:1 1 0; min-width:0; max-width:none; width:auto }
      .workspace-bar .header-controls { position:static; margin-left:auto }
      @container (max-width:440px) {
        .workspace-bar { flex-wrap:wrap; max-width:calc(100vw - 16px) }
        .workspace-bar .symbol-search { order:1; flex-basis:100% }
      }
      .wb-action { display:grid; place-items:center; flex:none; padding:0; width:26px; height:28px;
        background:transparent; color:var(--text-soft); border:0; border-radius:6px; cursor:pointer }
      .wb-action:hover, .wb-action:focus-visible, .wb-action[data-hint] {
        background:color-mix(in srgb,var(--text) 7%,transparent); color:var(--text) }
      .wb-action:focus-visible { outline:2px solid var(--accent); outline-offset:1px }
      .wb-action[aria-busy=true], .wb-action:disabled { opacity:.55; cursor:progress }
      .wb-focus { width:22px }
      .wb-focus[aria-pressed=true] svg { transform:rotate(180deg) }
      .wb-action[data-hint]::after { content:attr(data-hint); position:absolute; top:42px; left:8px;
        z-index:100; padding:7px 10px; border-radius:7px; background:var(--bg); border:1px solid var(--border);
        box-shadow:var(--shadow); font:12px/1.4 system-ui; max-width:calc(100% - 36px); overflow-wrap:anywhere }
      .wb-state { min-width:0; max-width:115px; font-size:11px; color:var(--text-soft);
        overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
      @container (max-width:760px) { .wb-state { max-width:70px } }
      @container (max-width:400px) { .wb-state { max-width:44px } }
    `;
    document.head?.append(style);
    if (hostContext.displayMode === 'fullscreen') {
      panelStatus = document.createElement('span');
      panelStatus.className = 'wb-state';
      panelStatus.hidden = true;
      panelStatus.setAttribute?.('role', 'status');
      const recover = document.createElement('button');
      recover.type = 'button';
      recover.className = 'btn icon-btn';
      recover.title = hostElement.lang.startsWith('en') ? 'Recover chart' : '恢复图表';
      recover.setAttribute?.('aria-label', recover.title);
      recover.innerHTML = '<svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><path d="M2 7a6 6 0 1 1 1 4M2 2v5h5"/><path d="M5 10l2-2 2 1 2-3"/></svg>';
      recover.onclick = () => resumePanel?.('manual');
      settings.before(panelStatus, recover);
      showPanelState();
      return;
    }
    let controls;
    const icon = (path, size) => `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg>`;
    if (hostContext.displayMode === 'inline') {
      const panel = document.createElement('button');
      panel.type = 'button';
      panel.className = 'wb-action wb-panel';
      panel.innerHTML = icon('M9.5 2.5h4v4M13.5 2.5 9 7M6.5 13.5h-4v-4M2.5 13.5 7 9', 16);
      const en = hostElement.lang.startsWith('en');
      const title = en ? 'Open in right panel' : '展开到右侧栏';
      let confirmedSession;
      const hint = message => {
        panel.title = message || title;
        panel.setAttribute('aria-label', panel.title);
        if (message) panel.dataset.hint = message;
        else delete panel.dataset.hint;
      };
      hint();
      panel.onblur = () => { confirmedSession = null; hint(); };
      panel.onkeydown = event => { if (event.key === 'Escape') panel.onblur(); };
      openPanel = async (automatic = false) => {
        const chart = window.__DSH_CHART_SESSION__;
        if (!chart?.context_ref || panel.getAttribute('aria-busy') === 'true') return;
        launchWhenReady = null;
        panel.setAttribute('aria-busy', 'true');
        try {
          // A historical card may outlive its task or show a different stock.
          // Read first so a rejected launch never creates an empty native tab.
          const live = await action('observe', {context_ref: chart.context_ref});
          if (window.__DSH_CHART_SESSION__ !== chart || window.__DSH_KLINE_DISPOSED__) return;
          if (!live?.ok || live.context_ref !== chart.context_ref || !live.chart_session || !live.revision) {
            hint(en ? 'Session ended' : '会话已结束');
            throw Error(live?.message || (en ? 'Reopen the chart in this task.' : '请在本任务重新打开图表。'));
          }
          if (automatic && (document.hidden || (window.IntersectionObserver && inViewport !== true) ||
              live.chart_session !== chart.chart_session || live.revision !== chart.revision)) return;
          if (live.chart_session !== chart.chart_session && confirmedSession !== live.chart_session) {
            confirmedSession = live.chart_session;
            hint((en ? 'Open latest chart · ' : '打开最新图表 · ') + live.symbol);
            return;
          }
          confirmedSession = null;
          hint();
          // Keep the inline chart usable until the same chart checks in
          // from a rendered panel. WorkBuddy can accept a launch but leave
          // its New Tab selected.
          keepInline = false;
          if (live.chart_session === chart.chart_session) {
            launchDeadline = Date.now() + 8000;
            startChecks();
          }
          const result = await action('open_panel', {context_ref: chart.context_ref,
            chart_session: live.chart_session, revision: live.revision, automatic});
          if (!result?.ok) throw Error(result?.message || 'Chart unavailable');
        } catch (error) {
          launchDeadline = 0;
          foldInline(false);
          window.showError?.(error.message);
        }
        finally { panel.setAttribute('aria-busy', 'false'); }
      };
      panel.onclick = () => openPanel();
      panelButton = panel;
      if (document.body) {
        const badge = document.createElement('span');
        badge.className = 'wb-state';
        badge.id = 'wb-snapshot';
        badge.hidden = true;
        settings.before(badge);
        summary = document.createElement('button');
        summary.type = 'button';
        summary.className = 'wb-summary';
        summary.hidden = true;
        summary.onclick = () => { launchDeadline = 0; keepInline = true; foldInline(false); panel.focus(); };
        const label = document.createElement('span');
        label.className = 'wb-card-title';
        label.textContent = 'Super K-Line';
        controls = document.createElement('div');
        controls.className = 'wb-card-header';
        controls.append(label, summary, panel);
        document.body.prepend(controls);
      }
    }
    if (!controls) return;
    expandButton = document.createElement('button');
    expandButton.type = 'button';
    expandButton.className = 'wb-action wb-focus';
    expandButton.innerHTML = icon('M3.5 6 8 10.5 12.5 6', 14);
    controls.append(expandButton);
    updateExpand();
    expandButton.onclick = async () => {
      const full = hostContext.displayMode === 'fullscreen';
      expandButton.disabled = true;
      try {
        if (!enlarged && (full || hostContext.availableDisplayModes?.includes('fullscreen'))) {
          const result = await request('ui/request-display-mode', {mode: full ? 'inline' : 'fullscreen'}, 3500).catch(() => null);
          if (result?.mode) hostContext.displayMode = result.mode;
          if (full || hostContext.displayMode === 'fullscreen') return;
        }
        enlarged = !enlarged;
      } finally {
        const focused = enlarged || hostContext.displayMode === 'fullscreen';
        setFocus(focused);
        post({method:'ui/notifications/size-changed', params:{height:focused ? 760 : 540}});
        expandButton.disabled = false;
        updateExpand();
      }
    };
  };
  let confirmedPayload, pendingPayload;
  const confirmEdit = async (payload, candidate, targets) => {
    if (!candidate || window.__DSH_CHART_SESSION__ !== payload) return;
    if (workBuddy && payload !== confirmedPayload) {
      pendingPayload = payload;
      showPanelState();
    }
    const args = {context_ref: payload.context_ref, candidate_chart_session: candidate, rendered: true};
    // A commit can be the first delivery to a newly mounted card.
    // Confirm only the matching, visible SDK overlays, including on tab return.
    await new Promise(resolve => window.requestAnimationFrame(() => window.requestAnimationFrame(resolve)));
    if (document.hidden || window.__DSH_KLINE_DISPOSED__ || window.__DSH_CHART_SESSION__ !== payload ||
        !window.__DSH_KLINE_RENDERED__?.(payload, targets)) {
      if (workBuddy) mark('edit_render_deferred', payload.revision);
      return;
    }
    args.rendered_revision = payload.revision;
    args.rendered_session = payload.chart_session;
    if (workBuddy) {
      mark('edit_ack_sent', payload.revision);
      args.display = displayReport();
      args.surface = hostContext.displayMode;
      args.lifecycle = lifecycle.slice(-8);
    }
    const receipt = await action('ack_render', args).catch(() => null);
    if (window.__DSH_CHART_SESSION__ !== payload || window.__DSH_KLINE_DISPOSED__) return;
    if (receipt?.ui_receipt === 'rendered') {
      confirmedPayload = payload;
      if (workBuddy) {
        pendingPayload = null;
        showPanelState();
      }
      window.__DSH_KLINE_RECORD_DRAWING__?.(candidate, payload.drawing_history_event || null, payload.drawing_focus_ids || [], targets);
      if (receipt.drawing_history) window.restoreConfirmedHistory?.(receipt.drawing_history);
    } else {
      if (workBuddy) {
        pendingPayload = null;
        showPanelState();
      }
      window.drawingInteractionMessage?.(hostElement.lang.startsWith('en')
        ? 'Edit submitted. Reopen this chart and check the original status before editing again.'
        : '修改已提交，界面回执未确认。请重新打开原图并查询原操作状态，不要重复提交。');
    }
  };
  const recoverEdit = async () => {
    const active = window.__DSH_CHART_SESSION__;
    if (!mounted || workBuddy || !active || document.hidden || window.__DSH_KLINE_DISPOSED__) return;
    const result = await action('observe', {context_ref: active.context_ref, check_edit:true,
      session:active.chart_session, symbol:active.symbol, interval:active.interval}).catch(() => null);
    if (active !== window.__DSH_CHART_SESSION__ || window.__DSH_KLINE_DISPOSED__ ||
        result?.apply_status !== 'applied' || result.context_ref !== active.context_ref) return;
    if (result.chart_session === active.chart_session && result.revision === active.revision) {
      if (active !== confirmedPayload) await confirmEdit(active, result.candidate_chart_session);
    } else if (result.chart_payload && result.revision > active.revision) {
      await deliver(result.chart_payload, result.candidate_chart_session);
    }
  };
  // Codex may keep the original analysis card visible without delivering
  // model-originated edits to it. Observe only while the chart is on screen.
  let stopObserving;
  const watchVisibleChart = () => {
    if (!window.IntersectionObserver) return;
    let visible = false, running = false, timer;
    const poll = async () => {
      if (!visible || running || document.hidden || window.__DSH_KLINE_DISPOSED__) return;
      running = true;
      try { await recoverEdit(); }
      catch (error) { console.warn(error); }
      finally {
        running = false;
        if (visible && !document.hidden && !window.__DSH_KLINE_DISPOSED__) timer = setTimeout(poll, 2500);
      }
    };
    const refresh = () => { clearTimeout(timer); void poll(); };
    const observer = new window.IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting;
      refresh();
    });
    observer.observe(document.documentElement);
    document.addEventListener('visibilitychange', refresh);
    stopObserving = () => {
      visible = false;
      clearTimeout(timer);
      observer.disconnect();
      document.removeEventListener('visibilitychange', refresh);
    };
    window.addEventListener('pagehide', stopObserving, {once:true});
  };
  const syncCredentialPresentation = () => {
    // Re-apply the host-specific credential controls after mounting.
    window.__FT_KLINE_SYNC_SETTINGS__?.();
  };
  // WorkBuddy constructs a new iframe with the ORIGINAL tool payload on
  // task return. Resolve the bound revision before init paints that payload.
  // Never substitute the most recent chart from another task or symbol.
  const rehydratePanel = async ready => {
    if (hostContext.displayMode !== 'fullscreen') return ready;
    const en = hostElement.lang.startsWith('en');
    const notice = document.createElement('div');
    notice.setAttribute?.('role', 'status');
    notice.style && (notice.style.cssText = 'position:fixed;inset:0;z-index:9999;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:24px;background:var(--bg);color:var(--text);font:14px/1.6 system-ui');
    document.body?.append(notice);
    while (!window.__DSH_KLINE_DISPOSED__) {
      const current = window.__DSH_CHART_SESSION__;
      notice.textContent = en ? 'Checking saved chart and drawings…' : '正在核对原图与画线…';
      mark('checking');
      let result;
      // After reconnecting, the launcher can still be preparing Python. A
      // bounded retry can recover this same read without replaying an edit
      // or swapping in a chart from elsewhere.
      for (let attempt = 0; attempt < 4; attempt++) {
        if (window.__DSH_KLINE_DISPOSED__ || current !== window.__DSH_CHART_SESSION__) break;
        result = await action('observe', {context_ref:current.context_ref, session:current.chart_session,
          check_edit:true, panel:true, include_history:true, include_tabs:true}, 6500).catch(() => null);
        if (result?.error !== 'runtime_preparing') break;
        if (attempt < 3) {
          notice.textContent = en ? 'Waiting for the plugin runtime…' : '正在等待插件启动…';
          await new Promise(resolve => setTimeout(resolve, 500));
        }
      }
      if (window.__DSH_KLINE_DISPOSED__) break;
      if (current !== window.__DSH_CHART_SESSION__) continue;
      const next = panelSnapshot(current, result);
      const same = result?.ok && result.context_ref === current.context_ref &&
        result.chart_session === current.chart_session && result.revision === current.revision;
      if (next || same) {
        if (next) {
          next._live_chart_session = next.chart_session;
          window.__DSH_CHART_SESSION__ = next;
          initialEdit = result.apply_status === 'applied' && result.candidate_chart_session
            ? {payload:next, candidate:result.candidate_chart_session} : null;
          if (initialEdit) mark('edit_observe_received', next.revision);
          buffered = null;
        }
        mark(next ? 'rehydrated' : 'current');
        notice.remove?.();
        return [ready[0], next || current];
      }
      mark('unconfirmed');
      if (result?.error === 'runtime_unavailable') {
        notice.textContent = en ? 'The plugin did not start. Reconnect it and reopen this chart.'
          : '插件启动失败。请重连插件后重新打开原图。';
      } else {
        notice.textContent = en ? 'Could not verify this chart. Retry or reopen the original chart in this task.'
          : '暂时无法核对原图。请重试，或在本任务中要求恢复原图。';
      }
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'btn';
      retry.textContent = en ? 'Retry' : '重新核对';
      notice.append(retry);
      await new Promise(resolve => { retry.onclick = resolve; });
    }
    throw new Error('App closed');
  };
  const ready = Promise.all([hostReady, payloadReady]);
  window.__FT_KLINE_APP__ = { workBuddy, ...(workBuddy ? {lifecycle: () => lifecycle.slice()} : {}), appInstance, hostElement, ready: workBuddy ? ready.then(rehydratePanel) : ready, action, refreshObservation,
    async mounted() {
      mounted = true;
      syncCredentialPresentation();
      if (workBuddy) installExpand();
      if (buffered) { const next = buffered; buffered = null; await deliver(next.payload, next.candidate); }
      const chart = window.__DSH_CHART_SESSION__;
      watchDisplay();
      const live = await refreshObservation(true).catch(console.warn);
      if (window.__DSH_KLINE_DISPOSED__) return;
      if (!initialEdit && live?.launch_panel && (workBuddy || !document.hidden) &&
          !window.__DSH_KLINE_DISPOSED__ && hostContext.displayMode === 'inline' &&
          window.__DSH_CHART_SESSION__ === chart &&
          live.context_ref === chart.context_ref && live.chart_session === chart.chart_session) {
        if (workBuddy) {
          if (live.revision === chart.revision) launchWhenReady = chart;
        }
        else if (hostContext.availableDisplayModes?.includes('fullscreen')) {
          // Codex owns both the panel and inline collapse. Leave the native
          // expand control available if the host declines or times out.
          void request('ui/request-display-mode', {mode:'fullscreen'}, 3500).catch(() => {});
        }
      }
      if (!workBuddy) {
        if (!window.IntersectionObserver) document.addEventListener?.('visibilitychange', recoverEdit);
        if (live?.revision > chart?.revision) await recoverEdit();
      }
      if (initialEdit) {
        const edit = initialEdit;
        initialEdit = null;
        await confirmEdit(edit.payload, edit.candidate);
        // Only a fresh, single-use launch for the same confirmed revision.
        // A read, a hidden card or a failed render cannot claim the panel.
        if (workBuddy && live?.launch_panel && !window.__DSH_KLINE_DISPOSED__ &&
            hostContext.displayMode === 'inline' && confirmedPayload === chart &&
            window.__DSH_CHART_SESSION__ === chart && live.context_ref === chart.context_ref &&
            live.revision === chart.revision && live.chart_session === chart.chart_session) {
          launchWhenReady = chart;
        }
      }
      if (!workBuddy) watchVisibleChart();
      if (workBuddy) {
        // Reuse the same bound observation path on mount, panel resume and
        // manual repair. The host must deliver an original chart capability.
        let observer, parked = false, visible = !!panelStatus;
        const pause = event => {
          mark(event);
          epoch++;
          checking = false;
          stopChecks();
        };
        resumePanel = event => {
          if (parked || document.hidden || window.__DSH_KLINE_DISPOSED__) return;
          mark(event);
          historySession = undefined;
          tabsLoaded = false;
          window.recalcChartHeight?.();
          window.scheduleChartResize?.();
          if (checking) return;
          stopChecks();
          startChecks();
        };
        const attach = event => {
          if (!panelStatus || document.hidden) mark(event);
          if (panelStatus) resumePanel(event);
          else if (window.IntersectionObserver) {
            observer = new window.IntersectionObserver(([entry]) => {
              visible = entry.isIntersecting;
              if (visible) startChecks(); else stopChecks();
            });
            observer.observe(document.documentElement);
          }
        };
        const hide = () => {
          parked = true;
          pause('pagehide');
          observer?.disconnect();
          unwatchDisplay?.();
          inViewport = null;
        };
        const show = () => {
          if (!parked) return;
          parked = false;
          watchDisplay();
          attach('pageshow');
        };
        const visibility = () => {
          if (document.hidden) pause('hidden');
          else if (visible) resumePanel('visible');
        };
        document.addEventListener?.('visibilitychange', visibility);
        window.addEventListener('pagehide', hide);
        window.addEventListener('pageshow', show);
        detachLifecycle = () => {
          hide();
          mark('teardown');
          document.removeEventListener?.('visibilitychange', visibility);
          window.removeEventListener?.('pagehide', hide);
          window.removeEventListener?.('pageshow', show);
        };
        attach('mount');
        launchFreshPanel();
      }
    } };
  window.__DSH_KLINE_SYNC_CONTEXT__ = refreshObservation;
  window.__DSH_KLINE_REPORT_CONTEXT__ = () => { void refreshObservation().catch(console.warn); };
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    const match = url.match(/^\/dsh-kline\/api\/tools\/([^/?#]+)$/);
    if (!match) return nativeFetch(input, init);
    let args = {}; try { args = init.body ? JSON.parse(init.body) : {}; } catch (error) { return Promise.reject(error); }
    let actionName = decodeURIComponent(match[1]);
    if (actionName === 'configure_ftshare') {
      const argumentsForSettings = args;
      const apiKey = String(args.api_key || '').trim();
      actionName = apiKey ? 'configure_session_key' : 'clear_session_key';
      args = apiKey ? { api_key: apiKey } : {};
      if (apiKey) Object.assign(args, {persist: argumentsForSettings.persist === true, test_connection: true});
      else args.clear_source = argumentsForSettings.clear_source;
    }
    return action(actionName, args).then(result => new Response(JSON.stringify(result || {}), {
      status: result?.ok === false ? 400 : 200, headers: { 'Content-Type': 'application/json' },
    }));
  };
  window.addEventListener('message', event => {
    if (!parent || event.source !== parent) return; const message = event.data;
    if (!message || message.jsonrpc !== '2.0') return;
    if (pending.has(message.id) && ('result' in message || 'error' in message)) {
      const item = pending.get(message.id); pending.delete(message.id); clearTimeout(item.timer);
      return message.error ? item.reject(new Error(message.error.message || 'Host request failed')) : item.resolve(message.result);
    }
    if (message.method === 'ui/notifications/tool-result') consumeDelivery(message.params).catch(console.warn);
    if (message.method === 'ui/notifications/host-context-changed') {
      const context = message.params || {};
      hostContext = { ...hostContext, ...context };
      applyHostAppearance(context);
      if (workBuddy && context.displayMode) setFocus(enlarged || hostContext.displayMode === 'fullscreen');
      updateExpand();
    }
    if (message.method === 'ui/resource-teardown' && message.id != null) {
      clearTimeout(payloadTimer);
      if (workBuddy) {
        detachLifecycle?.();
        unwatchDisplay?.();
        stopChecks();
      } else stopObserving?.();
      const ref = window.__DSH_CHART_SESSION__?.context_ref; if (ref) void action('close', { context_ref: ref }).catch(() => {});
      for (const item of pending.values()) { clearTimeout(item.timer); item.reject(new Error('App closed')); } pending.clear();
      window.__DSH_KLINE_DISPOSED__ = true; post({ id: message.id, result: {} });
    }
  });
  const initialize = () => request('ui/initialize', { protocolVersion: '2026-01-26',
    appInfo: { name: 'ft-kline', version: '__FT_KLINE_VERSION__' }, appCapabilities: { availableDisplayModes: ['inline', 'fullscreen'] },
  }, 15000).then(async result => {
    hostContext = { ...hostContext, ...(result?.hostContext || {}) };
    window.__FT_KLINE_APP__.portfolio = result?.hostContext?.portfolio === true;
    const hostVersion = result?.hostInfo?.version;
    if (typeof hostVersion === 'string' && /^\d{1,6}\.\d{1,6}(?:\.\d{1,6})?$/.test(hostVersion)) {
      window.__FT_KLINE_APP__.hostVersion = hostVersion;
    }
    applyHostAppearance(result?.hostContext || {});
    await consumeDelivery(result);
    await consumeCompatibilityResult();
    post({ method: 'ui/notifications/initialized' });
    resolveHost(result);
  }).catch(rejectHost);
  const start = () => {
    // The bridge now knows which host owns this view, even if no payload arrives.
    window.__FT_KLINE_SYNC_SETTINGS__?.();
    if (workBuddy) {
      // A sandboxed cross-origin frame may not expose its embedding element.
      let container = window.parent === window ? 'top' : 'child-frame';
      try { if (window.frameElement?.tagName === 'IFRAME') container = 'iframe'; } catch {}
      mark(container);
    }
    initialize();
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true }); else start();
})();
</script>'''


@lru_cache(maxsize=2)
def mcp_app_html(workbuddy=False) -> str:
    html = (ROOT / "view" / "kline.html").read_text(encoding="utf-8")
    campaign = "workbuddy" if workbuddy else "codex"
    html = html.replace("utm_campaign=dsh", "utm_campaign=" + campaign).replace("utm_campaign%253Ddsh", "utm_campaign%253D" + campaign)
    if workbuddy:
        for left, right in (("Codex 桌面版", "WorkBuddy 桌面版"), ("Codex Desktop displays", "WorkBuddy Desktop displays"),
                            ("在 Codex 中", "在 WorkBuddy 中"), ("in Codex;", "in WorkBuddy;"),
                            ("Codex 模板", "WorkBuddy 模板"), ("Codex templates", "WorkBuddy templates")):
            html = html.replace(left, right)
    vendor = (ROOT / "view" / "vendor" / "klinecharts.min.js").read_text(encoding="utf-8").replace("</script>", "<\\/script>")
    html = html.replace('<script id="klinecharts-vendor" src="./vendor/klinecharts.min.js"></script>', f'<script id="klinecharts-vendor">{vendor}</script>')
    logo = ROOT / "assets" / "superkline-market.png"
    if logo.exists(): html = html.replace("__KLINE_ICON_DATA__", "data:image/png;base64," + base64.b64encode(logo.read_bytes()).decode("ascii"))
    version = str(json.loads((ROOT / "package.json").read_text(encoding="utf-8")).get("version") or "0.6.0")
    html = html.replace("__DSH_KLINE_VERSION__", version)
    bridge = _bridge().replace("__FT_KLINE_VERSION__", version)
    if workbuddy:
        bridge = bridge.replace("const workBuddy = false;", "const workBuddy = true;")
    marker = "init().catch((error) => {"
    if marker not in html: raise RuntimeError("chart view no longer exposes an MCP Apps initialization point")
    html = html.replace(marker, "window.__FT_KLINE_APP__.ready.then(() => init()).then(() => window.__FT_KLINE_APP__.mounted()).catch((error) => {", 1)
    return html.replace("</head>", bridge + "</head>", 1)


def register_resource(mcp, *, workbuddy=False) -> None:
    @mcp.resource(APP_RESOURCE_URI, name="ft_kline_chart_v7", title="Super K-Line", mime_type=MCP_APP_MIME, meta=APP_META)
    def chart_resource() -> str:
        return mcp_app_html(workbuddy)

