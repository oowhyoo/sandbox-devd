(() => {
  'use strict';

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code);
    err.httpStatus = httpStatus;
    err.code = code;
    return err;
  }

  function createUsageController(ctx) {
    let busy = false;
    let usageTabId = 0;
    let cachedUsage = null;

    function ensureEnvReady() {
      if (ctx.isCaptchaHalt()) throw makeRpcError(429, 'ERR_CAPTCHA_CHALLENGE', 'captcha challenge active');
      if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(401, 'ERR_AUTH_REQUIRED', 'Google session signed out');
    }

    async function waitTabComplete(tabId, timeoutMs = 15000) {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        ensureEnvReady();
        const t = await chrome.tabs.get(tabId).catch(() => null);
        if (!t) throw makeRpcError(502, 'ERR_USAGE_TAB_CLOSED', 'usage tab closed');
        const u = String(t.url || '');
        if (/\/sorry\b|recaptcha/i.test(u)) throw makeRpcError(429, 'ERR_CAPTCHA_CHALLENGE', 'usage probe hit captcha');
        if (u.includes('accounts.google.com')) throw makeRpcError(401, 'ERR_AUTH_REQUIRED', 'usage probe redirected to login');
        if (t.status === 'complete') return t;
        await sleep(150);
      }
      throw makeRpcError(504, 'ERR_TAB_LOAD_TIMEOUT', 'usage tab load timeout');
    }

    async function pollUsageSnapshot(tabId, timeoutMs = 12000) {
      const deadline = Date.now() + timeoutMs;
      let lastRes = null;
      let lastFailureReason = '';
      while (Date.now() < deadline) {
        ensureEnvReady();
        try {
          const res = await chrome.tabs.sendMessage(tabId, { type: 'GAUTO_EXTRACT_USAGE' });
          if (res && res.ok) {
            lastRes = res;
            if (res.ready) return res;
          } else if (res && res.reason) {
            lastFailureReason = String(res.reason);
          }
        } catch (_) {
          await ctx.ensureTabInjected(tabId);
        }
        await sleep(250);
      }
      if (lastRes && lastRes.ready === false) {
        return { ok: false, ready: false, reason: String(lastRes.reason || 'usage_not_ready_timeout') };
      }
      if (lastFailureReason) {
        return { ok: false, ready: false, reason: lastFailureReason };
      }
      return { ok: false, ready: false, reason: 'usage_extract_timeout' };
    }

    function hasValidUsageSnapshot(res) {
      return Boolean(res && res.ok && res.ready === true && res.usage && typeof res.usage === 'object');
    }

    async function fetchUsage(payload = {}) {
      ensureEnvReady();
      const maxAgeSec = Math.max(0, Number(payload.max_age_sec ?? 60));
      const nowSec = Math.floor(Date.now() / 1000);
      if (!payload.force && cachedUsage && maxAgeSec > 0 && (nowSec - (cachedUsage.fetched_at || 0)) < maxAgeSec) {
        return { httpStatus: 200, data: { ok: true, cached: true, usage: cachedUsage } };
      }
      if (busy) throw makeRpcError(409, 'ERR_USAGE_BUSY', 'usage fetch already in progress');
      busy = true;
      let tabId = 0;
      try {
        const origin = ctx.getAppOrigin();
        const usageUrl = `${origin}/usage`;
        const tab = await chrome.tabs.create({ url: usageUrl, active: false });
        tabId = tab.id;
        usageTabId = tabId;
        if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tabId, { eventKind: 'usage_tab_created', role: 'USAGE', origin: 'usage_probe', url: usageUrl, extraFields: { url: usageUrl } });
        else if (ctx.emitEvent) ctx.emitEvent('usage_tab_created', { tab_id: tabId, role: 'USAGE', origin: 'usage_probe', url_kind: 'other', url: usageUrl });
        await waitTabComplete(tabId, 18000);
        await ctx.ensureTabInjected(tabId);
        const res = await pollUsageSnapshot(tabId, 12000);
        if (!hasValidUsageSnapshot(res)) {
          const reason = String(res?.reason || (res?.ready === false ? 'usage_not_ready_timeout' : 'usage extract failed'));
          if (cachedUsage && res?.ready === false && reason.includes('timeout')) {
            return {
              httpStatus: 200,
              data: { ok: true, cached: true, stale: true, reason, usage: cachedUsage }
            };
          }
          throw makeRpcError(502, 'ERR_USAGE_EXTRACT_FAILED', reason);
        }
        cachedUsage = {
          fetched_at: Math.floor(Date.now() / 1000),
          url: `${origin}/usage`,
          ...(res.usage || {})
        };
        ctx.markDirty();
        return { httpStatus: 200, data: { ok: true, cached: false, usage: cachedUsage } };
      } finally {
        if (tabId) {
          const uUrl = `${ctx.getAppOrigin()}/usage`;
          if (ctx.tabTelemetry) ctx.tabTelemetry.noteClosed(tabId, { eventKind: 'usage_tab_closed', closeReason: 'usage_done', role: 'USAGE', origin: 'usage_probe', url: uUrl, extraFields: { url: uUrl } });
          else if (ctx.emitEvent) ctx.emitEvent('usage_tab_closed', { tab_id: tabId, role: 'USAGE', origin: 'usage_probe', age_s: 0, idle_s: 0, had_chat: false, close_reason: 'usage_done', url: uUrl });
          await chrome.tabs.remove(tabId).catch(() => {});
        }
        usageTabId = 0;
        busy = false;
      }
    }

    async function handleRpc(action, payload) {
      if (action === 'get_usage') return fetchUsage(payload || {});
      throw makeRpcError(404, 'ERR_UNKNOWN_USAGE_ACTION', `unknown usage action: ${action}`);
    }

    return {
      isUsageTab: (tabId) => Boolean(tabId && tabId === usageTabId),
      getCachedUsage: () => cachedUsage,
      handleRpc
    };
  }

  self.GautoUsage = { createUsageController };
})();
