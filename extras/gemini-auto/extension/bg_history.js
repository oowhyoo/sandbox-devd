(() => {
  'use strict';

  const CHAT_ID_RE = /^[a-zA-Z0-9_-]{4,128}$/;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code);
    err.httpStatus = httpStatus;
    err.code = code;
    return err;
  }

  function createHistoryController(ctx, ui) {
    let busy = false;
    let historyTabId = 0;

    function ensureEnvReady() {
      if (ctx.isCaptchaHalt()) throw makeRpcError(429, 'ERR_CAPTCHA_CHALLENGE', 'captcha challenge active');
      if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(401, 'ERR_AUTH_REQUIRED', 'Google session signed out');
    }

    async function waitTabComplete(tabId, timeoutMs = 15000) {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        const t = await chrome.tabs.get(tabId).catch(() => null);
        if (!t) throw makeRpcError(502, 'ERR_HISTORY_TAB_CLOSED', 'history worker tab closed');
        if (t.status === 'complete') return t;
        await sleep(150);
      }
      throw makeRpcError(504, 'ERR_TAB_LOAD_TIMEOUT', 'history worker tab load timeout');
    }

    async function ensureHistoryTab(targetUrl) {
      let tab = historyTabId ? await chrome.tabs.get(historyTabId).catch(() => null) : null;
      if (!tab) {
        tab = await chrome.tabs.create({ url: targetUrl, active: false });
        historyTabId = tab.id;
        if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tab.id, { eventKind: 'history_tab_created', role: 'HISTORY', origin: 'history_export', url: targetUrl, extraFields: { url: targetUrl } });
        else if (ctx.emitEvent) ctx.emitEvent('history_tab_created', { tab_id: tab.id, role: 'HISTORY', origin: 'history_export', url_kind: targetUrl.includes('/app/') ? 'chat' : 'hub', url: targetUrl });
        await waitTabComplete(historyTabId, 18000);
      } else if ((tab.url || '').split('?')[0].replace(/\/+$/, '') !== targetUrl.replace(/\/+$/, '')) {
        await chrome.tabs.update(historyTabId, { url: targetUrl });
        await waitTabComplete(historyTabId, 18000);
      }
      await ctx.ensureTabInjected(historyTabId);
      return historyTabId;
    }

    function raceTimeout(promise, ms) {
      let timer = null;
      return Promise.race([
        Promise.resolve(promise),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('HISTORY_MSG_TIMEOUT')), Math.max(1, ms));
        })
      ]).finally(() => { if (timer !== null) clearTimeout(timer); });
    }

    async function sendHistoryMsg(tabId, payload, timeoutMs = 15000) {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        const rem = deadline - Date.now();
        if (rem <= 0) break;
        try {
          const res = await raceTimeout(chrome.tabs.sendMessage(tabId, payload), rem);
          if (res !== undefined) return res;
        } catch (err) {
          if (err && err.message === 'HISTORY_MSG_TIMEOUT') break;
          const remInj = deadline - Date.now();
          if (remInj <= 0) break;
          const inj = await raceTimeout(ctx.ensureTabInjected(tabId), remInj).catch(() => null);
          if (inj && inj.terminal) {
            const code = inj.reason === 'tab_closed' ? 'ERR_HISTORY_TAB_CLOSED' : 'ERR_HISTORY_INJECT_FAILED';
            throw makeRpcError(502, code, `inject aborted (${inj.reason || 'terminal'}) for ${payload.type}`);
          }
        }
        const remSleep = deadline - Date.now();
        if (remSleep <= 0) break;
        await sleep(Math.min(180, remSleep));
      }
      throw makeRpcError(504, 'ERR_HISTORY_MSG_TIMEOUT', `content timeout for ${payload.type}`);
    }

    function unwrapContentResult(res, fallbackCode) {
      if (!res) throw makeRpcError(502, fallbackCode, 'empty response from history content script');
      if (!res.ok) {
        throw makeRpcError(res.httpStatus || 502, res.code || fallbackCode, res.message || fallbackCode);
      }
      return res;
    }

    async function checkActiveSessionGuard(chatId) {
      const origin = ctx.getAppOrigin();
      const targetPath = `/app/${chatId}`;
      const targetNorm = `${origin}${targetPath}`;
      if (ctx.getLeasedNormUrls && ctx.getLeasedNormUrls().includes(targetNorm)) {
        throw makeRpcError(409, 'ERR_PROTECTED_CHAT', `chat is active in WORKER lease: ${chatId}`);
      }
      const tabs = await chrome.tabs.query({}).catch(() => []);
      const hubId = ctx.getHubTabId();
      for (const t of tabs) {
        if (!t.id || t.id === historyTabId) continue;
        const rec = ctx.getPoolRec ? ctx.getPoolRec(t.id) : null;
        const candidateUrls = [t.url || '', rec?.url || '', rec?.intendedUrl || ''];
        const matched = candidateUrls.some((raw) => {
          if (!raw) return false;
          try {
            const u = new URL(raw);
            return u.origin === origin && u.pathname.replace(/\/+$/, '') === targetPath;
          } catch (_) {
            return false;
          }
        });
        if (!matched) continue;
        if (t.id === hubId || t.pinned) {
          throw makeRpcError(409, 'ERR_PROTECTED_CHAT', `chat is active in HUB tab: ${chatId}`);
        }
        if (ctx.isLeased(t.id)) {
          throw makeRpcError(409, 'ERR_PROTECTED_CHAT', `chat is active in WORKER lease: ${chatId}`);
        }
        throw makeRpcError(409, 'ERR_PROTECTED_CHAT', `chat is active in PASSIVE tab: ${chatId}`);
      }
    }

    async function runExclusive(fn) {
      if (busy) throw makeRpcError(409, 'ERR_HISTORY_BUSY', 'another history operation is already in flight');
      busy = true;
      try {
        ensureEnvReady();
        return await fn();
      } finally {
        busy = false;
      }
    }

    async function handleList(payload) {
      const origin = ctx.getAppOrigin();
      const tabId = await ensureHistoryTab(`${origin}/app`);
      const res = unwrapContentResult(
        await sendHistoryMsg(tabId, { type: 'HISTORY_LIST', opts: payload || {} }, 80000),
        'ERR_HISTORY_LIST_FAILED'
      );
      return { httpStatus: 200, data: res };
    }

    async function handleExport(payload) {
      const chatId = String(payload?.chat_id || '').trim();
      if (!CHAT_ID_RE.test(chatId)) throw makeRpcError(400, 'ERR_INVALID_INPUT', `invalid chat_id: ${chatId}`);
      const scrollMs = Math.max(5000, Math.min(1200000, Number(payload?.scroll_timeout_ms) || 360000));
      const origin = ctx.getAppOrigin();
      const tabId = await ensureHistoryTab(`${origin}/app/${chatId}`);
      const res = unwrapContentResult(
        await sendHistoryMsg(tabId, { type: 'HISTORY_EXPORT', opts: { ...payload, chat_id: chatId } }, scrollMs + 30000),
        'ERR_HISTORY_EXPORT_FAILED'
      );
      return { httpStatus: 200, data: res };
    }

    async function handleDelete(payload) {
      const chatId = String(payload?.chat_id || '').trim();
      if (!CHAT_ID_RE.test(chatId)) throw makeRpcError(400, 'ERR_INVALID_INPUT', `invalid chat_id: ${chatId}`);
      await checkActiveSessionGuard(chatId);
      const origin = ctx.getAppOrigin();
      const tabId = await ensureHistoryTab(`${origin}/app`);
      const res = await ui.enqueue(1, async () => {
        ensureEnvReady();
        await checkActiveSessionGuard(chatId);
        return sendHistoryMsg(
          tabId,
          { type: 'HISTORY_DELETE', opts: { chat_id: chatId, allow_pinned: Boolean(payload?.allow_pinned) } },
          25000
        );
      });
      return { httpStatus: 200, data: unwrapContentResult(res, 'ERR_HISTORY_DELETE_FAILED') };
    }

    async function handleRpc(action, payload) {
      if (action === 'history_list') return runExclusive(() => handleList(payload));
      if (action === 'history_export') return runExclusive(() => handleExport(payload));
      if (action === 'history_delete') return runExclusive(() => handleDelete(payload));
      throw makeRpcError(400, 'ERR_UNKNOWN_ACTION', `unknown history action: ${action}`);
    }

    return {
      handleRpc,
      isHistoryTab: (tabId) => Boolean(historyTabId && tabId === historyTabId),
      onTabRemoved: (tabId) => { if (tabId && tabId === historyTabId) historyTabId = 0; }
    };
  }

  self.GautoHistory = { createHistoryController };
})();
