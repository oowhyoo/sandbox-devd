importScripts('bg_ui.js', 'bg_tab_telemetry.js', 'bg_pool_challenge.js', 'bg_pool.js', 'bg_warm.js', 'bg_lease.js', 'bg_history.js', 'bg_usage.js');

(() => {
  'use strict';

  const DEFAULT_SETTINGS = {
    enabled: true, delayMs: 200, onlyCommandCards: false, useTrustedFallback: true,
    preventDiscard: true, notifyOnComplete: true, notifyMinSec: 3
  };
  const CONTENT_FILES = ['reflex_core.js', 'content_lease.js', 'content_history.js', 'content_main.js', 'notifier.js'];
  const SERVER_CONTENT_FILES = ['reflex_core.js', 'content_lease.js', 'content_history.js', 'content_main.js'];
  const MAX_LOGS = 30;
  const MAX_DESKTOP_DIAG_LOGS = 150;
  const DESKTOP_SETTLE_MS = 2000;
  const DESKTOP_APPROVE_GRACE_MS = 6000;
  const DESKTOP_MIN_NOTIFY_SEC = 3;
  const DESKTOP_SESSION_KEY = 'gaaDesktopTabsV1';
  const EXT_VERSION = (chrome.runtime?.getManifest?.() || {}).version || '0.0.0';
  const desktopTabs = new Map();

  let serverRole = false;
  let bridgeUrl = '';
  let serverMode = 'standby';
  let serverStopReason = null;
  let passiveGuard = false;
  let maxTabs = 8;
  let appOrigin = 'https://gemini.google.com';
  let tabStaggerSec = 10.0;
  let captchaGraceMs = 20000;
  let totalApproved = 0;
  let lastActivitySec = Date.now() / 1000;
  let ws = null;
  let wsReconnectTimer = null;
  let statusDirty = true;
  let statusPushBusy = false;
  let logWriteQueue = Promise.resolve();
  let diagWriteQueue = Promise.resolve();
  let dynOriginRegistered = '';

  const ui = self.GautoUI.createForegroundUI();
  const sidenavBackoff = self.GautoUI.createSidenavBackoff();
  let pool = null, warmCtl = null, leaseCtl = null, historyCtl = null, usageCtl = null, tabTelemetry = null;

  const ctx = {
    getMode: () => serverMode,
    getStopReason: () => serverStopReason,
    requestAutoResume: async (prevReason) => {
      if (!serverRole || serverMode !== 'standby') return false;
      if (prevReason !== 'captcha_challenge' && prevReason !== 'auth_required') return false;
      serverMode = 'guard';
      serverStopReason = null; ctx.noteActivity();
      await chrome.storage.local.set({ gaaServerState: { active: true, mode: serverMode, stopReason: null, appOrigin, passiveGuard } }).catch(() => {});
      sendBridgeFrame({ type: 'AUTO_RESUME_GUARD', prev_reason: prevReason });
      updateBadge().catch(() => {});
      ctx.markDirty();
      return true;
    },
    isPassiveGuard: () => Boolean(passiveGuard),
    getMaxTabs: () => maxTabs,
    getAppOrigin: () => appOrigin,
    getTabStaggerSec: () => tabStaggerSec,
    getCaptchaGraceMs: () => captchaGraceMs,
    getTotalApproved: () => totalApproved,
    getLastActivitySec: () => lastActivitySec,
    isWsConnected: () => Boolean(ws && ws.readyState === WebSocket.OPEN),
    noteActivity: () => { lastActivitySec = Date.now() / 1000; },
    markDirty: () => { statusDirty = true; scheduleStatusPush(); },
    emitEvent: (kind, fields = {}) => sendBridgeFrame({ type: 'EVENT', kind, fields }),
    emitDiag: (kind, severity = 'warn', fields = {}) => {
      if (serverRole) sendBridgeFrame({ type: 'DIAG', kind, severity, fields });
    },
    isLeased: (tabId) => Boolean((leaseCtl && leaseCtl.isLeased(tabId)) || (historyCtl && historyCtl.isHistoryTab(tabId)) || (usageCtl && usageCtl.isUsageTab(tabId))),
    releaseTabLease: (tabId) => { const lid = leaseCtl ? leaseCtl.getLeaseIdForTab(tabId) : ''; if (lid) leaseCtl.onTabRemoved(tabId); return lid; },
    isWarmTab: (tabId) => Boolean(warmCtl && warmCtl.isWarmTab(tabId)),
    claimWarmTab: () => (warmCtl ? warmCtl.claimTab() : null),
    scheduleWarmReplenish: () => { if (warmCtl) warmCtl.scheduleReplenish(); },
    getWarmPoolStatus: () => (warmCtl ? warmCtl.getStatus() : null),
    isHistoryTab: (tabId) => Boolean((historyCtl && historyCtl.isHistoryTab(tabId)) || (usageCtl && usageCtl.isUsageTab(tabId))),
    isHistoryOnlyTab: (tabId) => Boolean(historyCtl && historyCtl.isHistoryTab(tabId)),
    isUsageTab: (tabId) => Boolean(usageCtl && usageCtl.isUsageTab(tabId)),
    getExtVersion: () => EXT_VERSION,
    sendTabTelemetry: (frame) => sendBridgeFrame(frame),
    getCachedUsage: () => (usageCtl ? usageCtl.getCachedUsage() : null),
    getLeaseIdForTab: (tabId) => (leaseCtl ? leaseCtl.getLeaseIdForTab(tabId) : ''),
    getLeaseChatUrlForTab: (tabId) => (leaseCtl ? leaseCtl.getLeaseChatUrlForTab(tabId) : ''),
    getActiveLeaseCount: () => (leaseCtl ? leaseCtl.getActiveCount() : 0),
    getLeasedNormUrls: () => (leaseCtl ? leaseCtl.getLeasedNormUrls(self.GautoPool.normUrl) : []),
    getAuthState: () => (pool ? pool.getAuthState() : 'CHECKING'),
    isCaptchaHalt: () => Boolean(pool && pool.isCaptchaHalt()),
    isTabCaptchaConfirmed: (tabId, now) => Boolean(pool && pool.isTabCaptchaConfirmed(tabId, now)),
    getPoolRec: (tabId) => (pool ? pool.getRec(tabId) : null),
    getHubTabId: () => (pool ? pool.getHubTabId() : 0),
    onLeaseReport: (tabId, rec) => { if (leaseCtl) leaseCtl.onLeaseReport(tabId, rec); },
    onContentReport: (tab, docId, report) => { if (pool) pool.onContentReport(tab, docId, report); },
    ensureTabInjected: async (tabId) => {
      try {
        const ok = await chrome.tabs.sendMessage(tabId, { type: 'LEASE_GET_SNAPSHOT' });
        if (ok?.report) return;
      } catch (_) {}
      await chrome.scripting.executeScript({ target: { tabId }, files: serverRole ? SERVER_CONTENT_FILES : CONTENT_FILES }).catch((err) => {
        ctx.emitDiag('ext_inject_failed', 'error', { tab_id: tabId, error: String(err?.message || err || 'inject_failed') });
      });
    }
  };

  tabTelemetry = ctx.tabTelemetry = self.GautoTabTelemetry ? self.GautoTabTelemetry.createTabTelemetry(ctx) : null;
  pool = self.GautoPool.createPoolController(ctx); warmCtl = self.GautoWarm ? self.GautoWarm.createWarmController(ctx) : null;
  leaseCtl = self.GautoLease.createLeaseController(ctx, ui); historyCtl = self.GautoHistory.createHistoryController(ctx, ui);
  usageCtl = self.GautoUsage ? self.GautoUsage.createUsageController(ctx) : null;

  function sendBridgeFrame(doc) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify(doc)); } catch (_) {}
    }
  }

  async function scheduleStatusPush() {
    if (!serverRole || statusPushBusy || !statusDirty || !ws || ws.readyState !== WebSocket.OPEN) return;
    statusPushBusy = true;
    try {
      while (statusDirty && ws && ws.readyState === WebSocket.OPEN) {
        statusDirty = false;
        const summary = await pool.buildSummary();
        sendBridgeFrame({ type: 'STATUS_PUSH', summary: { ...summary, ext_version: EXT_VERSION } });
      }
    } finally {
      statusPushBusy = false;
    }
  }

  async function ensureOriginScripts(origin) {
    if (!origin || origin === 'https://gemini.google.com' || dynOriginRegistered === origin) return;
    dynOriginRegistered = origin;
    await chrome.scripting.unregisterContentScripts({ ids: ['gauto-dyn-origin'] }).catch(() => {});
    await chrome.scripting.registerContentScripts([{
      id: 'gauto-dyn-origin', matches: [`${origin}/*`],
      js: SERVER_CONTENT_FILES, runAt: 'document_idle', allFrames: false
    }]).catch(() => {});
    const tabs = await chrome.tabs.query({ url: `${origin}/*` }).catch(() => []);
    for (const t of tabs) {
      if (t.id) await ctx.ensureTabInjected(t.id);
    }
  }

  async function applyServerModeFrame(msg) {
    serverMode = String(msg.mode || serverMode);
    serverStopReason = msg.stop_reason ? String(msg.stop_reason) : null;
    maxTabs = Math.max(2, Number(msg.max_tabs) || maxTabs);
    if (msg.app_origin) {
      appOrigin = String(msg.app_origin).replace(/\/+$/, '');
      await ensureOriginScripts(appOrigin);
    }
    if (msg.passive_guard !== undefined) passiveGuard = Boolean(msg.passive_guard);
    if (msg.tab_stagger_sec !== undefined) tabStaggerSec = Number(msg.tab_stagger_sec) || tabStaggerSec;
    if (msg.captcha_grace_ms !== undefined && Number.isFinite(Number(msg.captcha_grace_ms))) {
      captchaGraceMs = Math.max(0, Number(msg.captcha_grace_ms));
    } else if (msg.captcha_grace_sec !== undefined && Number.isFinite(Number(msg.captcha_grace_sec))) {
      captchaGraceMs = Math.max(0, Math.round(Number(msg.captcha_grace_sec) * 1000));
    }
    if (Number(msg.total_approved) > totalApproved) totalApproved = Number(msg.total_approved);
    if (Number(msg.total_refreshes) > 0) pool.setSeedRefreshes(Number(msg.total_refreshes));
    await chrome.storage.local.set({ gaaServerState: { active: true, mode: serverMode, stopReason: serverStopReason, appOrigin, passiveGuard } });
    updateBadge().catch(() => {});
    const tabs = await chrome.tabs.query({}).catch(() => []);
    for (const t of tabs) {
      if (t.id && (t.url || '').startsWith(appOrigin)) {
        chrome.tabs.sendMessage(t.id, { type: 'GAUTO_PUSH_NOW' }).catch(async () => { await ctx.ensureTabInjected(t.id); });
      }
    }
    await pool.reconcile();
    ctx.markDirty();
  }

  function connectBridge() {
    if (!serverRole || !bridgeUrl) return;
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
    let sock = null;
    try { sock = new WebSocket(bridgeUrl); ws = sock; } catch (_) {
      wsReconnectTimer = setTimeout(connectBridge, 1000);
      return;
    }
    const sendOnSock = (doc) => {
      if (ws === sock && sock.readyState === WebSocket.OPEN) {
        try { sock.send(JSON.stringify(doc)); } catch (_) {}
      }
    };
    sock.onopen = () => { if (ws === sock) { statusDirty = true; scheduleStatusPush(); } };
    sock.onmessage = async (ev) => {
      if (ws !== sock) return;
      let msg = null;
      try { msg = JSON.parse(String(ev.data || '{}')); } catch (_) { return; }
      if (msg.type === 'SET_MODE') {
        await applyServerModeFrame(msg);
      } else if (msg.type === 'RPC' && msg.id) {
        try {
          const act = String(msg.action || '');
          const rpcCtx = { deadlineMs: Number(msg.deadline_ms) || 0 };
          const out = act.startsWith('history_')
            ? await historyCtl.handleRpc(act, msg.payload || {}, rpcCtx)
            : (act === 'get_usage' && usageCtl
              ? await usageCtl.handleRpc(act, msg.payload || {}, rpcCtx)
              : ((act === 'warm_status' || act === 'replenish_warm') && warmCtl
                ? await warmCtl.handleRpc(act, msg.payload || {}, rpcCtx)
                : await leaseCtl.handleRpc(act, msg.payload || {}, rpcCtx)));
          sendOnSock({ reply_to: msg.id, gen: msg.gen, ok: true, http_status: out.httpStatus || 200, data: out.data });
        } catch (err) {
          const error = { code: err.code || 'ERR_RPC_FAILED', message: String(err.message || err) };
          if (err.existingLeaseId) error.existing_lease_id = String(err.existingLeaseId);
          sendOnSock({ reply_to: msg.id, gen: msg.gen, ok: false, http_status: err.httpStatus || 502, error });
        }
      }
    };
    sock.onclose = () => {
      if (ws === sock) ws = null;
      if (wsReconnectTimer) clearTimeout(wsReconnectTimer);
      wsReconnectTimer = setTimeout(connectBridge, 800);
    };
    sock.onerror = () => { try { sock.close(); } catch (_) {} };
  }

  async function getDesktopState() {
    const d = await chrome.storage.local.get({ settings: DEFAULT_SETTINGS, totalApproved: 0, logs: [] });
    return {
      settings: { ...DEFAULT_SETTINGS, ...(d.settings || {}) },
      totalApproved: d.totalApproved || 0,
      logs: Array.isArray(d.logs) ? d.logs : []
    };
  }

  async function updateBadge() {
    if (serverRole) {
      await chrome.action.setBadgeText({ text: serverMode === 'guard' ? 'SRV' : 'STB' }).catch(() => {});
      return;
    }
    const { settings, totalApproved: cnt } = await getDesktopState();
    await chrome.action.setBadgeText({ text: settings.enabled ? (cnt > 0 ? String(cnt) : 'ON') : 'OFF' }).catch(() => {});
    await chrome.action.setBadgeBackgroundColor({ color: settings.enabled ? '#10b981' : '#64748b' }).catch(() => {});
  }

  function appendDesktopLog(entry) {
    logWriteQueue = logWriteQueue.then(async () => {
      const { totalApproved: cnt, logs } = await getDesktopState();
      const stamped = { extVersion: EXT_VERSION, ...entry };
      await chrome.storage.local.set({ totalApproved: cnt + 1, logs: [stamped, ...logs].slice(0, MAX_LOGS) });
      await updateBadge();
    }).catch(() => {});
    return logWriteQueue;
  }

  function appendDesktopDiag(kind, severity = 'info', fields = {}) {
    if (serverRole) return Promise.resolve();
    const entry = { ts: Date.now(), extVersion: EXT_VERSION, kind: String(kind), severity: String(severity), ...fields };
    diagWriteQueue = diagWriteQueue.then(async () => {
      const d = await chrome.storage.local.get({ desktopDiagLogs: [] });
      const prev = Array.isArray(d.desktopDiagLogs) ? d.desktopDiagLogs : [];
      await chrome.storage.local.set({ desktopDiagLogs: [entry, ...prev].slice(0, MAX_DESKTOP_DIAG_LOGS) });
    }).catch(() => {});
    return diagWriteQueue;
  }

  function persistDesktopTabs() {
    if (serverRole || !chrome.storage?.session) return;
    const snap = {};
    for (const [tid, st] of desktopTabs.entries()) {
      snap[String(tid)] = {
        running: st.running, runStartedAt: st.runStartedAt, quietSince: st.quietSince,
        domGenerating: st.domGenerating, domPending: st.domPending, approveGraceUntil: st.approveGraceUntil,
        lastPath: st.lastPath, pageOpenedAt: st.pageOpenedAt, triggerSource: st.triggerSource
      };
    }
    chrome.storage.session.set({ [DESKTOP_SESSION_KEY]: snap }).catch(() => {});
  }

  async function hydrateDesktopTabs() {
    if (serverRole || !chrome.storage?.session) return;
    try {
      const d = await chrome.storage.session.get(DESKTOP_SESSION_KEY);
      const snap = d?.[DESKTOP_SESSION_KEY];
      if (!snap || typeof snap !== 'object') return;
      for (const [k, v] of Object.entries(snap)) {
        const tid = Number(k);
        if (!tid || desktopTabs.has(tid) || !v || typeof v !== 'object') continue;
        desktopTabs.set(tid, {
          running: Boolean(v.running), runStartedAt: Number(v.runStartedAt) || 0,
          quietSince: Number(v.quietSince) || 0, activeStreams: new Set(),
          domGenerating: Boolean(v.domGenerating), domPending: Boolean(v.domPending),
          approveGraceUntil: Number(v.approveGraceUntil) || 0, settleTimer: null,
          lastPath: String(v.lastPath || ''), pageOpenedAt: Number(v.pageOpenedAt) || Date.now(),
          triggerSource: String(v.triggerSource || ''), sawIdle: true, coldOpenLogged: false
        });
        if (v.running) scheduleDesktopSettle(tid);
      }
    } catch (_) {}
  }

  async function clearNotificationsForTab(tabId) {
    if (!tabId || !chrome.notifications?.getAll) return;
    const all = await chrome.notifications.getAll();
    for (const id of Object.keys(all || {})) {
      if (id.startsWith(`gaa-alert-${tabId}-`)) await chrome.notifications.clear(id).catch(() => {});
    }
  }

  async function raiseTaskAlert(tab, msg) {
    if (serverRole || !tab?.id) return { ok: false };
    await clearNotificationsForTab(tab.id);
    const isWarn = msg.kind === 'attention';
    const notifId = `gaa-alert-${tab.id}-${tab.windowId || 0}-${Date.now()}`;
    await chrome.notifications.create(notifId, {
      type: 'basic', iconUrl: 'icons/icon128.png',
      title: isWarn ? 'Gemini 需要手动确认' : 'Gemini 任务已完成',
      message: isWarn ? `${msg.reason || '自动审批未生效'}\n${msg.snippet || ''}`.trim() : (msg.pageTitle || tab.title || 'Gemini').slice(0, 60),
      silent: true, requireInteraction: true, priority: 2
    });
    appendDesktopDiag('alert_shown', isWarn ? 'warn' : 'info', {
      kind: isWarn ? 'attention' : 'completed',
      tabId: tab.id,
      tabTitle: String(msg.pageTitle || tab.title || '').slice(0, 80),
      reason: String(msg.reason || ''),
      durationSec: Number(msg.durationSec) || 0,
      trigger: String(msg.trigger || ''),
      snippet: String(msg.snippet || '').slice(0, 120)
    });
    return { ok: true, notifId };
  }

  function pathOfUrl(u) {
    try { return new URL(u).pathname || ''; } catch (_) { return ''; }
  }

  function ensureDesktopTab(tabId) {
    let st = desktopTabs.get(tabId);
    if (!st) {
      st = {
        running: false, runStartedAt: 0, quietSince: 0, activeStreams: new Set(),
        domGenerating: false, domPending: false, approveGraceUntil: 0, settleTimer: null,
        lastPath: '', pageOpenedAt: Date.now(), triggerSource: '', sawIdle: false, coldOpenLogged: false
      };
      desktopTabs.set(tabId, st);
    }
    return st;
  }

  function clearDesktopSettleTimer(st) {
    if (st && st.settleTimer) { clearTimeout(st.settleTimer); st.settleTimer = null; }
  }

  function resetDesktopTab(tabId, clearNotif = false) {
    const st = desktopTabs.get(tabId);
    if (st) clearDesktopSettleTimer(st);
    desktopTabs.delete(tabId);
    persistDesktopTabs();
    if (clearNotif) {
      clearNotificationsForTab(tabId).catch(() => {});
      chrome.tabs.sendMessage(tabId, { type: 'GAA_DISMISS_ALERT' }).catch(() => {});
    }
  }

  function markDesktopActive(tabId, now, source = 'dom') {
    const st = ensureDesktopTab(tabId);
    clearDesktopSettleTimer(st);
    st.quietSince = 0;
    st.approveGraceUntil = 0;
    if (!st.running) {
      st.running = true;
      st.runStartedAt = now;
      st.triggerSource = source;
      persistDesktopTabs();
      clearNotificationsForTab(tabId).catch(() => {});
      chrome.tabs.sendMessage(tabId, { type: 'GAA_DISMISS_ALERT' }).catch(() => {});
    } else if (source === 'stream' && st.triggerSource !== 'stream') {
      st.triggerSource = 'stream';
      persistDesktopTabs();
    }
  }

  async function finalizeDesktopRun(tabId) {
    if (serverRole) return;
    const st = desktopTabs.get(tabId);
    if (!st || !st.running) return;
    st.settleTimer = null;
    const now = Date.now();
    if (st.activeStreams.size > 0 || st.domGenerating || st.domPending) return;
    if (now < st.approveGraceUntil) { scheduleDesktopSettle(tabId); return; }
    const live = await chrome.tabs.sendMessage(tabId, { type: 'GAA_CHECK_ACTIVE' }).catch(() => null);
    if (!desktopTabs.has(tabId) || !st.running || st.activeStreams.size > 0) return;
    if (live?.ok && (live.generating || live.pending || live.thinking)) {
      st.domGenerating = Boolean(live.generating);
      st.domPending = Boolean(live.pending);
      st.quietSince = 0;
      if (!st.domGenerating && !st.domPending) {
        st.settleTimer = setTimeout(() => finalizeDesktopRun(tabId), 1000);
      }
      return;
    }
    const endTs = st.quietSince || now;
    const durationSec = Math.max(0, Math.round((endTs - st.runStartedAt) / 1000));
    const trigger = st.triggerSource || 'dom';
    st.running = false;
    st.runStartedAt = 0;
    st.quietSince = 0;
    st.approveGraceUntil = 0;
    st.triggerSource = '';
    persistDesktopTabs();
    const { settings } = await getDesktopState();
    const minSec = DESKTOP_MIN_NOTIFY_SEC;
    if (!settings.notifyOnComplete || durationSec < minSec) {
      appendDesktopDiag('alert_suppressed', 'info', {
        reason: !settings.notifyOnComplete ? 'notify_disabled' : 'too_short',
        tabId, durationSec, minSec, trigger
      });
      return;
    }
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab) return;
    await raiseTaskAlert(tab, { kind: 'completed', pageTitle: tab.title, durationSec, trigger });
    chrome.tabs.sendMessage(tabId, { type: 'GAA_SHOW_ALERT', kind: 'completed', durationSec }).catch(() => {});
  }

  function scheduleDesktopSettle(tabId) {
    if (serverRole) return;
    const st = desktopTabs.get(tabId);
    if (!st || !st.running) return;
    if (st.activeStreams.size > 0 || st.domGenerating || st.domPending) {
      clearDesktopSettleTimer(st);
      st.quietSince = 0;
      return;
    }
    const now = Date.now();
    if (!st.quietSince) st.quietSince = now;
    const settleLeft = Math.max(0, (st.quietSince + DESKTOP_SETTLE_MS) - now);
    const graceLeft = Math.max(0, st.approveGraceUntil - now);
    const waitMs = Math.max(settleLeft, graceLeft);
    clearDesktopSettleTimer(st);
    st.settleTimer = setTimeout(() => finalizeDesktopRun(tabId), waitMs);
  }

  function onDesktopStreamStart(tabId, reqId) {
    if (tabId <= 0) return;
    const st = ensureDesktopTab(tabId);
    st.activeStreams.add(reqId);
    markDesktopActive(tabId, Date.now(), 'stream');
  }

  function onDesktopStreamEnd(tabId, reqId) {
    const st = desktopTabs.get(tabId);
    if (!st) return;
    st.activeStreams.delete(reqId);
    if (st.activeStreams.size === 0) st.domGenerating = false;
    scheduleDesktopSettle(tabId);
  }

  function noteDesktopApproved(tabId) {
    if (serverRole || !tabId) return;
    const st = desktopTabs.get(tabId);
    if (!st || !st.running) return;
    st.approveGraceUntil = Date.now() + DESKTOP_APPROVE_GRACE_MS;
    scheduleDesktopSettle(tabId);
  }

  function onDesktopActivity(tab, msg) {
    if (serverRole || !tab?.id) return;
    const tabId = tab.id;
    const nextPath = pathOfUrl(msg.url || tab.url || '');
    const existing = desktopTabs.get(tabId);
    if (existing && existing.lastPath && nextPath && existing.lastPath !== nextPath) {
      resetDesktopTab(tabId, true);
    }
    const st = ensureDesktopTab(tabId);
    if (nextPath && st.lastPath !== nextPath) {
      st.lastPath = nextPath;
      st.pageOpenedAt = Date.now();
      st.sawIdle = false;
      st.coldOpenLogged = false;
    }
    st.domGenerating = Boolean(msg.generating);
    st.domPending = Boolean(msg.pending);
    if (st.domGenerating) {
      const now = Date.now();
      const pageAgeMs = now - (st.pageOpenedAt || now);
      if (!st.running && st.activeStreams.size === 0 && !st.sawIdle) {
        if (!st.coldOpenLogged) {
          st.coldOpenLogged = true;
          appendDesktopDiag('alert_suppressed', 'info', {
            reason: 'cold_open_dom_hydration', tabId, tabTitle: String(tab.title || '').slice(0, 80),
            pageAgeMs, url: String(msg.url || tab.url || '').slice(0, 140)
          });
        }
        return;
      }
      markDesktopActive(tabId, now, 'dom');
    } else if (st.domPending) {
      clearDesktopSettleTimer(st);
      st.quietSince = 0;
    } else {
      st.sawIdle = true;
      scheduleDesktopSettle(tabId);
    }
  }

  if (chrome.notifications?.onClicked) {
    chrome.notifications.onClicked.addListener(async (notifId) => {
      const m = /^gaa-alert-(\d+)-(\d+)-/.exec(String(notifId || ''));
      await chrome.notifications.clear(notifId).catch(() => {});
      if (!m) return;
      const tabId = Number(m[1]);
      const winId = Number(m[2]);
      if (winId > 0 && chrome.windows?.update) {
        await chrome.windows.update(winId, { focused: true }).catch(() => {});
      }
      if (tabId > 0) {
        await chrome.tabs.update(tabId, { active: true }).catch(() => {});
        chrome.tabs.sendMessage(tabId, { type: 'GAA_DISMISS_ALERT' }).catch(() => {});
      }
    });
  }

  async function broadcastDesktopScan(reason) {
    const tabs = await chrome.tabs.query({ url: 'https://gemini.google.com/*' });
    let notified = 0;
    for (const t of tabs) {
      if (!t.id) continue;
      try { await chrome.tabs.sendMessage(t.id, { type: 'GAA_SCAN', reason }); notified++; }
      catch (_) { await ctx.ensureTabInjected(t.id); }
    }
    return { totalTabs: tabs.length, notified };
  }

  chrome.webRequest.onBeforeRequest.addListener(
    (d) => {
      if (!d.url.includes('StreamGenerate')) return;
      if (serverRole) pool.onStreamStart(d.tabId, d.requestId);
      else onDesktopStreamStart(d.tabId, d.requestId);
    },
    { urls: ['https://gemini.google.com/*', 'http://127.0.0.1:18080/*'] }
  );
  chrome.webRequest.onCompleted.addListener(
    (d) => {
      if (!d.url.includes('StreamGenerate')) return;
      if (serverRole) pool.onStreamEnd(d.tabId, d.requestId);
      else onDesktopStreamEnd(d.tabId, d.requestId);
    },
    { urls: ['https://gemini.google.com/*', 'http://127.0.0.1:18080/*'] }
  );
  chrome.webRequest.onErrorOccurred.addListener(
    (d) => {
      if (serverRole && d.tabId > 0) pool.onNetworkError(d.tabId, d.error || '');
      if (!d.url.includes('StreamGenerate')) return;
      if (serverRole) pool.onStreamEnd(d.tabId, d.requestId);
      else onDesktopStreamEnd(d.tabId, d.requestId);
    },
    { urls: ['https://gemini.google.com/*', 'http://127.0.0.1:18080/*'] }
  );

  chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
    const url = tab?.url || '';
    if (!url) return;
    if (serverRole) {
      if (changeInfo.status === 'complete' && url.startsWith(appOrigin) && appOrigin !== 'https://gemini.google.com') {
        await ctx.ensureTabInjected(tabId);
      }
      if (changeInfo.url) {
        leaseCtl.onTabUrlChanged(tabId, changeInfo.url);
        if (warmCtl) warmCtl.onTabUrlChanged(tabId, changeInfo.url);
      }
      if (changeInfo.status === 'complete' || changeInfo.url) {
        await pool.reconcile();
        if (warmCtl) await warmCtl.reconcile();
        ctx.markDirty();
      }
      return;
    }
    if (!url.startsWith('https://gemini.google.com/')) { resetDesktopTab(tabId, true); return; }
    if (changeInfo.url) {
      const st = desktopTabs.get(tabId);
      const nextPath = pathOfUrl(changeInfo.url);
      if (st && st.lastPath && nextPath && st.lastPath !== nextPath) resetDesktopTab(tabId, true);
    }
    const { settings } = await getDesktopState();
    if (settings.preventDiscard && tab.autoDiscardable !== false) chrome.tabs.update(tabId, { autoDiscardable: false }).catch(() => {});
    if (settings.enabled && changeInfo.status === 'complete') chrome.tabs.sendMessage(tabId, { type: 'GAA_SCAN', reason: 'tabUpdated' }).catch(() => {});
  });

  if (chrome.tabs.onCreated) chrome.tabs.onCreated.addListener((t) => { if (serverRole && tabTelemetry && t?.id) tabTelemetry.noteTransition(t.id, { url: t.pendingUrl || t.url || '' }); });
  chrome.tabs.onRemoved.addListener((tabId) => {
    if (serverRole) { leaseCtl.onTabRemoved(tabId); historyCtl.onTabRemoved(tabId); if (warmCtl) warmCtl.onTabRemoved(tabId); if (tabTelemetry) tabTelemetry.onTabRemoved(tabId); pool.reconcile(); ctx.markDirty(); }
    else resetDesktopTab(tabId, true);
  });

  chrome.alarms.onAlarm.addListener(async (a) => {
    if (a.name !== 'gaa-heartbeat') return;
    if (serverRole) { connectBridge(); await pool.reconcile(); if (warmCtl) await warmCtl.reconcile(); scheduleStatusPush(); }
    else { const { settings } = await getDesktopState(); if (settings.enabled) await broadcastDesktopScan('alarm'); }
  });

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    (async () => {
      const tab = sender?.tab;
      if (msg?.type === 'GAUTO_STATE_REPORT' && serverRole) {
        pool.onContentReport(tab, sender?.documentId || '', msg.report || {});
        const sKey = pool.normUrl(tab?.url || '') || (tab?.id ? `tab:${tab.id}` : '');
        if (msg.report?.sidenavOpen === true) sidenavBackoff.reset(sKey);
        sendResponse({ ok: true, sidenavBackoff: sidenavBackoff.getState(sKey) });
        return;
      }
      if (msg?.type === 'GAUTO_DIAG') {
        const fields = { ...(msg.fields || {}) };
        if (serverRole) {
          if (fields.attachSnapshot) {
            delete fields.attachSnapshot;
            fields.snapshot = pool.buildIncidentSnapshot();
          }
          ctx.emitDiag(String(msg.kind || 'unknown_diag'), String(msg.severity || 'warn'), fields);
        } else {
          delete fields.attachSnapshot;
          await appendDesktopDiag(String(msg.kind || 'unknown_diag'), String(msg.severity || 'warn'), {
            tabId: tab?.id || null, tabTitle: String(tab?.title || '').slice(0, 80), ...fields
          });
        }
        sendResponse({ ok: true });
        return;
      }
      if (msg?.type === 'GAA_RECORD_CLICK') {
        if (serverRole) {
          totalApproved += 1;
          ctx.noteActivity();
          if (tab?.id) { pool.noteClick(tab.id); leaseCtl.noteApprovalOnTab(tab.id); }
          ctx.emitEvent('auto_approved', {
            url: tab?.url || msg.url || '', title: tab?.title || msg.pageTitle || '',
            button: msg.buttonText || '', mode: msg.mode || 'DOM-Instant',
            latency_ms: msg.latencyMs || 1, snippet: (msg.snippet || '').slice(0, 160)
          });
          ctx.markDirty();
        } else {
          if (tab?.id) noteDesktopApproved(tab.id);
          await appendDesktopLog({
            ts: Date.now(), tabId: tab?.id || null, tabTitle: tab?.title || msg.pageTitle || 'Gemini',
            url: tab?.url || msg.url || '', buttonText: msg.buttonText || '', mode: msg.mode || 'DOM',
            snippet: (msg.snippet || '').slice(0, 140)
          });
        }
        sendResponse({ ok: true });
        return;
      }
      if (msg?.type === 'GAA_TRUSTED_CLICK') {
        const t0 = Number(msg.detectedEpochMs) || Date.now();
        const reqDocId = sender?.documentId || '';
        const canExec = () => {
          if (serverRole) {
            const rec = tab?.id ? pool.getRec(tab.id) : null;
            if (rec?.captchaChallenge || pool.isCaptchaUrl(tab?.url || rec?.url || '')) return false;
            const guardOk = serverMode === 'guard' || (serverMode === 'standby' && serverStopReason === 'captcha_challenge');
            if (!guardOk) return false;
            if (reqDocId && rec && rec.docId && rec.docId !== reqDocId) return false;
          }
          return true;
        };
        const res = await ui.performTrustedClick(tab?.id, msg.pid || msg.uid, serverRole, canExec);
        if (res.ok) {
          if (serverRole) {
            totalApproved += 1;
            ctx.noteActivity();
            if (tab?.id) { pool.noteClick(tab.id); leaseCtl.noteApprovalOnTab(tab.id); }
            ctx.emitEvent('auto_approved', {
              url: tab?.url || '', title: tab?.title || '', button: msg.buttonText || '',
              mode: 'CDP+Front', latency_ms: Math.max(1, Date.now() - t0), snippet: (msg.snippet || '').slice(0, 160)
            });
            ctx.markDirty();
          } else {
            if (tab?.id) noteDesktopApproved(tab.id);
            await appendDesktopLog({
              ts: Date.now(), tabId: tab?.id, tabTitle: tab?.title || 'Gemini', url: tab?.url || '',
              buttonText: msg.buttonText || '', mode: 'CDP-Trusted', snippet: (msg.snippet || '').slice(0, 140)
            });
          }
        } else if (serverRole) {
          ctx.emitDiag('trusted_click_failed', 'error', {
            url: tab?.url || '', title: tab?.title || '', button: msg.buttonText || '',
            reason: String(res?.reason || 'trusted_click_failed'),
            snippet: (msg.snippet || '').slice(0, 160),
            snapshot: pool.buildIncidentSnapshot()
          });
        } else {
          await appendDesktopDiag('trusted_click_failed', 'error', {
            tabId: tab?.id || null, tabTitle: String(tab?.title || '').slice(0, 80),
            url: tab?.url || '', button: msg.buttonText || '',
            reason: String(res?.reason || 'trusted_click_failed'),
            snippet: (msg.snippet || '').slice(0, 120)
          });
        }
        sendResponse(res);
        return;
      }
      if (msg?.type === 'GAUTO_FUSE_TRIPPED') {
        if (serverRole) ctx.emitEvent('loop_fuse_tripped', { url: msg.url || '', title: msg.title || '' });
        else await appendDesktopDiag('loop_fuse_tripped', 'warn', { tabId: tab?.id || null, url: msg.url || '', tabTitle: String(msg.title || '').slice(0, 80) });
        sendResponse({ ok: true });
        return;
      }
      if (msg?.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV' && serverRole) {
        await sidenavBackoff.rehydrate();
        const tid = tab?.id;
        const sKey = pool.normUrl(tab?.url || '') || (tid ? `tab:${tid}` : '');
        const prevBackoff = sidenavBackoff.getState(sKey);
        if (prevBackoff.active) {
          sendResponse({ ok: false, reason: 'backoff_active', ...prevBackoff });
          return;
        }
        const allowed = Boolean(tid && (historyCtl.isHistoryTab(tid) || (passiveGuard && Boolean(pool.getRec(tid)?.hasAppShell))));
        const res = allowed
          ? await ui.performTrustedSidenavExpand(tid, () => serverRole && (serverMode === 'guard' || (serverMode === 'standby' && serverStopReason === 'captcha_challenge')))
          : { ok: false, reason: 'not_hub_or_history_tab' };
        const nextBackoff = sidenavBackoff.recordResult(sKey, res);
        if (self.GautoUI.shouldEmitSidenavExpandDiag(res, nextBackoff)) {
          ctx.emitDiag('sidenav_expand_failed', 'warn', { url: tab?.url || '', reason: res?.reason || 'unknown', fail_count: nextBackoff.failCount });
        }
        sendResponse({ ...res, ...nextBackoff });
        return;
      }
      if (msg?.type === 'GAA_DESKTOP_ACTIVITY') { onDesktopActivity(tab, msg); sendResponse({ ok: true }); return; }
      if (msg?.type === 'GAA_TASK_ALERT') { sendResponse(await raiseTaskAlert(tab, msg)); return; }
      if (msg?.type === 'GAA_CLEAR_ALERT') { if (tab?.id) await clearNotificationsForTab(tab.id); sendResponse({ ok: true }); return; }
      if (msg?.type === 'GAA_SCAN_ALL_NOW') { sendResponse({ ok: true, ...(await broadcastDesktopScan('popup')) }); return; }
      if (msg?.type === 'GAA_GET_OVERVIEW') {
        const all = await chrome.tabs.query({ url: 'https://gemini.google.com/*' });
        const liveTabs = all.map((t) => ({ id: t.id, windowId: t.windowId, title: t.title || t.url, url: t.url, active: t.active }));
        sendResponse({ ok: true, extVersion: EXT_VERSION, ...(await getDesktopState()), liveTabs, suspendedTabs: [] });
        return;
      }
      if (msg?.type === 'GAA_CLEAR_LOGS') {
        await chrome.storage.local.set({ totalApproved: 0, logs: [], desktopDiagLogs: [] });
        await updateBadge();
        sendResponse({ ok: true });
        return;
      }
      sendResponse({ ok: false, reason: 'unknown_message' });
    })();
    return true;
  });

  let serverLoopStarted = false;
  async function syncManagedConfig() {
    let managed = {};
    try { managed = await chrome.storage.managed.get(['role', 'bridgeUrl', 'wsToken']); } catch (_) {}
    if (managed?.role !== 'server') return false;
    serverRole = true;
    const rawUrl = String(managed.bridgeUrl || 'ws://127.0.0.1:9223/ws');
    const tok = String(managed.wsToken || '').trim();
    const nextUrl = (tok && !rawUrl.includes('token=')) ? `${rawUrl}${rawUrl.includes('?') ? '&' : '?'}token=${encodeURIComponent(tok)}` : rawUrl;
    const changed = nextUrl !== bridgeUrl;
    bridgeUrl = nextUrl;
    if (changed && ws) { try { ws.close(); } catch (_) {} ws = null; }
    if (!serverLoopStarted) {
      serverLoopStarted = true;
      await chrome.storage.local.set({ gaaServerState: { active: true, mode: 'standby', stopReason: serverStopReason, appOrigin, passiveGuard } });
      await leaseCtl.rehydrate();
      if (warmCtl) await warmCtl.rehydrate();
      await sidenavBackoff.rehydrate();
      setInterval(() => {
        sendBridgeFrame({ type: 'ping', ts: Date.now() });
        leaseCtl.sweepIdleLeases().catch(() => {});
        pool.reconcile().then(() => (warmCtl ? warmCtl.reconcile() : null)).then(() => (tabTelemetry ? tabTelemetry.maybeSample() : null)).then(() => scheduleStatusPush()).catch(() => {});
      }, 1500);
    }
    connectBridge();
    return true;
  }

  chrome.storage.onChanged.addListener((_changes, area) => {
    if (area === 'managed') syncManagedConfig().catch(() => {});
  });

  const swErrCooldowns = new Map();
  const reportSwError = (ev) => {
    const msg = String(ev?.message || ev?.reason?.message || ev?.reason || 'sw_error').slice(0, 160);
    const now = Date.now();
    if (now - (swErrCooldowns.get(msg) || 0) < 10000) return;
    swErrCooldowns.set(msg, now);
    if (serverRole) ctx.emitDiag('ext_runtime_error', 'error', { source: 'service_worker', message: msg });
    else appendDesktopDiag('ext_runtime_error', 'error', { source: 'service_worker', message: msg });
  };
  if (typeof self.addEventListener === 'function') {
    self.addEventListener('error', reportSwError);
    self.addEventListener('unhandledrejection', reportSwError);
  }

  async function boot() {
    chrome.alarms.create('gaa-heartbeat', { periodInMinutes: 0.5 });
    const isSrv = await syncManagedConfig();
    if (!isSrv) {
      await chrome.storage.local.set({ gaaServerState: { active: false, mode: 'guard' } });
      await hydrateDesktopTabs();
    }
    await updateBadge();
  }

  boot();
})();
