(() => {
  'use strict';

  const BUSY_TTL_MS = 45000;
  const CHROME_API_TIMEOUT_MS = 8000;
  const TAB_REMOVE_TIMEOUT_MS = 5000;
  const SEND_MSG_TIMEOUT_MS = 5000;
  const INJECT_TIMEOUT_MS = 8000;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code);
    err.httpStatus = httpStatus;
    err.code = code;
    return err;
  }

  function withTimeout(promise, timeoutMs, code, message) {
    let timer = null;
    const timeoutPromise = new Promise((_, reject) => {
      timer = setTimeout(() => {
        reject(makeRpcError(504, code || 'ERR_CHROME_API_TIMEOUT', message || `timeout after ${timeoutMs}ms`));
      }, timeoutMs);
    });
    return Promise.race([Promise.resolve(promise), timeoutPromise]).finally(() => {
      if (timer !== null) clearTimeout(timer);
    });
  }

  function isOrphanUsageUrl(url, origin) {
    const u = String(url || '');
    const base = `${origin}/usage`;
    return u === base || u.startsWith(`${base}/`) || u.startsWith(`${base}?`) || u.startsWith(`${base}#`);
  }

  function createUsageController(ctx) {
    let busy = false;
    let busySince = 0;
    let usageTabId = 0;
    let cachedUsage = null;
    let fetchSeq = 0;

    function ensureEnvReady() {
      if (ctx.isCaptchaHalt()) throw makeRpcError(429, 'ERR_CAPTCHA_CHALLENGE', 'captcha challenge active');
      if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(401, 'ERR_AUTH_REQUIRED', 'Google session signed out');
    }

    async function safeCloseTab(tabId, closeReason) {
      if (!tabId) return;
      const uUrl = `${ctx.getAppOrigin()}/usage`;
      if (ctx.tabTelemetry) ctx.tabTelemetry.noteClosed(tabId, { eventKind: 'usage_tab_closed', closeReason, role: 'USAGE', origin: 'usage_probe', url: uUrl, extraFields: { url: uUrl } });
      else if (ctx.emitEvent) ctx.emitEvent('usage_tab_closed', { tab_id: tabId, role: 'USAGE', origin: 'usage_probe', age_s: 0, idle_s: 0, had_chat: false, close_reason: closeReason, url: uUrl });
      await withTimeout(chrome.tabs.remove(tabId), TAB_REMOVE_TIMEOUT_MS, 'ERR_TAB_REMOVE_TIMEOUT', 'usage tab remove timeout').catch(() => {});
    }

    async function forceRecoverStaleBusy(origin) {
      const staleTabId = usageTabId;
      const closedIds = new Set();
      if (staleTabId) {
        closedIds.add(staleTabId);
        await safeCloseTab(staleTabId, 'usage_busy_ttl_reset');
      }
      if (chrome.tabs && typeof chrome.tabs.query === 'function') {
        const allTabs = await withTimeout(
          chrome.tabs.query({}),
          CHROME_API_TIMEOUT_MS,
          'ERR_TAB_QUERY_TIMEOUT',
          'usage tab query timeout'
        ).catch(() => []);
        if (Array.isArray(allTabs)) {
          for (const t of allTabs) {
            if (t && t.id && !closedIds.has(t.id) && isOrphanUsageUrl(t.url, origin)) {
              closedIds.add(t.id);
              await safeCloseTab(t.id, 'usage_orphan_cleanup');
            }
          }
        }
      }
      if (ctx.emitEvent) {
        ctx.emitEvent('usage_busy_ttl_reset', { stale_tab_id: staleTabId, closed_count: closedIds.size });
      }
      usageTabId = 0;
      busy = false;
      busySince = 0;
    }

    async function waitTabComplete(tabId, timeoutMs = 15000) {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        ensureEnvReady();
        let t;
        try {
          t = await withTimeout(
            chrome.tabs.get(tabId),
            CHROME_API_TIMEOUT_MS,
            'ERR_TAB_GET_TIMEOUT',
            'usage tab get timeout'
          );
        } catch (err) {
          if (err && err.code === 'ERR_TAB_GET_TIMEOUT') throw err;
          t = null;
        }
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
          const res = await withTimeout(
            chrome.tabs.sendMessage(tabId, { type: 'GAUTO_EXTRACT_USAGE' }),
            SEND_MSG_TIMEOUT_MS,
            'ERR_USAGE_MSG_TIMEOUT',
            'usage sendMessage timeout'
          );
          if (res && res.ok) {
            lastRes = res;
            if (res.ready) return res;
          } else if (res && res.reason) {
            lastFailureReason = String(res.reason);
          }
        } catch (_) {
          await withTimeout(
            ctx.ensureTabInjected(tabId),
            INJECT_TIMEOUT_MS,
            'ERR_TAB_INJECT_TIMEOUT',
            'usage tab inject timeout'
          ).catch(() => {});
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
      const origin = ctx.getAppOrigin();
      if (busy) {
        const elapsedMs = busySince > 0 ? (Date.now() - busySince) : BUSY_TTL_MS;
        if (elapsedMs < BUSY_TTL_MS) {
          throw makeRpcError(409, 'ERR_USAGE_BUSY', 'usage fetch already in progress');
        }
        busySince = Date.now();
        await forceRecoverStaleBusy(origin);
      }
      const mySeq = ++fetchSeq;
      busy = true;
      busySince = Date.now();
      let tabId = 0;
      try {
        const usageUrl = `${origin}/usage`;
        const tab = await withTimeout(
          chrome.tabs.create({ url: usageUrl, active: false }),
          CHROME_API_TIMEOUT_MS,
          'ERR_TAB_CREATE_TIMEOUT',
          'usage tab create timeout'
        );
        tabId = tab.id;
        usageTabId = tabId;
        if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tabId, { eventKind: 'usage_tab_created', role: 'USAGE', origin: 'usage_probe', url: usageUrl, extraFields: { url: usageUrl } });
        else if (ctx.emitEvent) ctx.emitEvent('usage_tab_created', { tab_id: tabId, role: 'USAGE', origin: 'usage_probe', url_kind: 'other', url: usageUrl });
        await waitTabComplete(tabId, 18000);
        await withTimeout(
          ctx.ensureTabInjected(tabId),
          INJECT_TIMEOUT_MS,
          'ERR_TAB_INJECT_TIMEOUT',
          'usage tab inject timeout'
        );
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
          await safeCloseTab(tabId, 'usage_done');
        }
        if (fetchSeq === mySeq) {
          usageTabId = 0;
          busy = false;
          busySince = 0;
        }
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
