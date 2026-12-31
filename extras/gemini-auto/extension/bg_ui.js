(() => {
  'use strict';

  const SEND_STAGGER_MS = 2500;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function createForegroundUI() {
    const debuggerBusy = new Set();
    const p0Queue = [];
    const p1Queue = [];
    let uiDraining = false;
    let lastSendTs = 0;

    function enqueue(priority, fn) {
      return new Promise((resolve, reject) => {
        (priority === 0 ? p0Queue : p1Queue).push({ fn, resolve, reject });
        drain();
      });
    }

    async function drain() {
      if (uiDraining) return;
      uiDraining = true;
      try {
        while (p0Queue.length > 0 || p1Queue.length > 0) {
          if (p0Queue.length > 0) {
            const job = p0Queue.shift();
            try { job.resolve(await job.fn()); } catch (e) { job.reject(e); }
            continue;
          }
          const waitLeft = SEND_STAGGER_MS - (Date.now() - lastSendTs);
          if (waitLeft > 0) {
            await sleep(Math.min(100, waitLeft));
            continue;
          }
          const job = p1Queue.shift();
          if (!job) continue;
          try {
            const out = await job.fn();
            lastSendTs = Date.now();
            job.resolve(out);
          } catch (e) {
            job.reject(e);
          }
        }
      } finally {
        uiDraining = false;
      }
    }

    async function dispatchClickPoint(target, pt) {
      for (const pkt of [
        { type: 'mouseMoved', x: pt.x, y: pt.y, button: 'none' },
        { type: 'mousePressed', x: pt.x, y: pt.y, button: 'left', buttons: 1, clickCount: 1 },
        { type: 'mouseReleased', x: pt.x, y: pt.y, button: 'left', buttons: 0, clickCount: 1 }
      ]) {
        await chrome.debugger.sendCommand(target, 'Input.dispatchMouseEvent', pkt);
      }
    }

    async function withDebuggerLock(tabId, canExecute, cancelReason, body) {
      if (!tabId || debuggerBusy.has(tabId)) return { ok: false, reason: 'busy_or_no_tab' };
      if (canExecute && !canExecute()) return { ok: false, reason: cancelReason };
      debuggerBusy.add(tabId);
      const target = { tabId };
      let attached = false;
      const attach = async () => {
        if (!attached) {
          await chrome.debugger.attach(target, '1.3');
          attached = true;
        }
      };
      try {
        return await body(target, attach);
      } catch (err) {
        return { ok: false, reason: String(err?.message || err) };
      } finally {
        if (attached) await chrome.debugger.detach(target).catch(() => {});
        debuggerBusy.delete(tabId);
      }
    }

    async function trustedClickRaw(tabId, pid, activateFirst, canExecute) {
      if (!pid) return { ok: false, reason: 'busy_or_no_tab' };
      return withDebuggerLock(tabId, canExecute, 'mode_or_doc_changed', async (target, attach) => {
        if (activateFirst) {
          await chrome.tabs.update(tabId, { active: true }).catch(() => {});
          await sleep(45);
        }
        const prep = await chrome.tabs.sendMessage(tabId, { type: 'GAA_TRUSTED_BTN_PROBE', pid, phase: 'prep' }).catch(() => null);
        if (!prep) return { ok: false, reason: 'no_content_responder' };
        if (prep.state === 'cleared') return { ok: true, reason: 'already_cleared' };
        if (prep.state !== 'ready') return { ok: false, reason: 'button_hidden' };
        await attach();
        await dispatchClickPoint(target, prep);
        await sleep(220);
        const ver = await chrome.tabs.sendMessage(tabId, { type: 'GAA_TRUSTED_BTN_PROBE', pid, phase: 'verify' }).catch(() => null);
        return ver?.cleared ? { ok: true, point: { x: prep.x, y: prep.y } } : { ok: false, reason: 'click_unverified' };
      });
    }

    function performTrustedClick(tabId, pid, serverMode, canExecute) {
      if (!serverMode) return trustedClickRaw(tabId, pid, false, canExecute);
      return enqueue(0, () => trustedClickRaw(tabId, pid, true, canExecute));
    }

    async function trustedExpandSidenavRaw(tabId, canExecute) {
      return withDebuggerLock(tabId, canExecute, 'mode_changed', async (target, attach) => {
        const probe = await chrome.tabs.sendMessage(tabId, { type: 'GAUTO_LOCATE_SIDENAV_TARGET', phase: 'hover' }).catch(() => null);
        if (!probe) return { ok: false, reason: 'no_content_responder' };
        if (probe.state === 'already_open') return { ok: true, reason: 'already_open' };
        if (probe.state !== 'hover' && probe.state !== 'button') return { ok: false, reason: probe.state || 'no_anchor' };

        await chrome.tabs.update(tabId, { active: true }).catch(() => {});
        await sleep(45);
        await attach();
        let pt = probe.state === 'button' ? { x: probe.x, y: probe.y } : null;
        if (!pt) {
          await chrome.debugger.sendCommand(target, 'Input.dispatchMouseEvent', { type: 'mouseMoved', x: probe.x, y: probe.y, button: 'none' });
          await sleep(150);
          const afterHover = await chrome.tabs.sendMessage(tabId, { type: 'GAUTO_LOCATE_SIDENAV_TARGET', phase: 'click' }).catch(() => null);
          if (afterHover?.state === 'already_open') return { ok: true, reason: 'already_open' };
          if (afterHover?.state !== 'button') return { ok: false, reason: 'no_menu_button' };
          pt = { x: afterHover.x, y: afterHover.y };
        }
        await dispatchClickPoint(target, pt);
        await sleep(220);
        const ver = await chrome.tabs.sendMessage(tabId, { type: 'GAUTO_LOCATE_SIDENAV_TARGET', phase: 'verify' }).catch(() => null);
        return ver?.state === 'already_open' ? { ok: true, point: pt } : { ok: false, reason: 'expand_unverified' };
      });
    }

    function performTrustedSidenavExpand(tabId, canExecute) {
      return enqueue(1, () => trustedExpandSidenavRaw(tabId, canExecute));
    }

    return { enqueue, performTrustedClick, performTrustedSidenavExpand };
  }

  function createSidenavBackoff(storageKey = "gautoSidenavBackoffV1") {
    const state = new Map();
    let hydrated = false;

    async function rehydrate() {
      if (hydrated) return;
      hydrated = true;
      try {
        if (!chrome.storage?.session?.get) return;
        const raw = await chrome.storage.session.get(storageKey);
        const saved = raw?.[storageKey];
        if (!saved || typeof saved !== "object") return;
        const now = Date.now();
        for (const [k, v] of Object.entries(saved)) {
          const fc = Number(v?.failCount || 0);
          const until = Number(v?.backoffUntilTs || 0);
          if (k && (until > now || fc > 0)) state.set(k, { failCount: fc, backoffUntilTs: until });
        }
      } catch (_) {}
    }

    function persist() {
      try {
        if (!chrome.storage?.session?.set) return;
        const out = {};
        for (const [k, v] of state.entries()) out[k] = { failCount: v.failCount, backoffUntilTs: v.backoffUntilTs };
        chrome.storage.session.set({ [storageKey]: out }).catch(() => {});
      } catch (_) {}
    }

    function getState(key, now = Date.now()) {
      const e = key ? state.get(key) : null;
      const failCount = Number(e?.failCount || 0);
      const backoffUntilTs = Number(e?.backoffUntilTs || 0);
      return { failCount, backoffUntilTs, active: now < backoffUntilTs };
    }

    function reset(key) {
      if (!key || !state.has(key)) return false;
      state.delete(key);
      persist();
      return true;
    }

    function recordResult(key, res, now = Date.now()) {
      if (!key) return { failCount: 0, backoffUntilTs: 0, active: false };
      if (res?.ok) {
        reset(key);
        return { failCount: 0, backoffUntilTs: 0, active: false };
      }
      const prev = state.get(key);
      const failCount = Number(prev?.failCount || 0) + 1;
      const waitMs = res?.reason === "not_hub_or_history_tab"
        ? 600000
        : Math.min(480000, 30000 * (2 ** Math.min(failCount - 1, 4)));
      const backoffUntilTs = now + waitMs;
      state.set(key, { failCount, backoffUntilTs });
      persist();
      return { failCount, backoffUntilTs, active: true };
    }

    return { rehydrate, getState, reset, recordResult };
  }

  function shouldEmitSidenavExpandDiag(res, nextBackoff) {
    if (res?.ok || res?.reason === 'not_hub_or_history_tab') return false;
    return res?.reason !== 'no_menu_button' || Number(nextBackoff?.failCount || 0) >= 2;
  }

  function createTabInjector({ getAppOrigin, getFiles, emitDiag, throttleMs = 30000 } = {}) {
    const lastDiagAt = new Map();
    const kindOf = (e) => {
      const m = String(e?.message || e || '');
      if (/no tab with id|tab .* not found/i.test(m)) return 'tab_closed';
      if (/cannot access contents of url|cannot access a chrome/i.test(m)) return 'cannot_access_url';
      return 'inject_failed';
    };
    const fail = (tabId, kind, err, terminal = true) => {
      const now = Date.now();
      const key = `${tabId}:${kind}`;
      if (now - (lastDiagAt.get(key) || 0) >= throttleMs) {
        lastDiagAt.set(key, now);
        if (lastDiagAt.size > 128) lastDiagAt.delete(lastDiagAt.keys().next().value);
        emitDiag?.('ext_inject_failed', 'error', { tab_id: tabId, error_kind: kind, error: String(err?.message || err || kind) });
      }
      return { ok: false, terminal, reason: kind };
    };
    return async function ensureTabInjected(tabId) {
      const appOrigin = String(getAppOrigin?.() || 'https://gemini.google.com');
      if (typeof chrome.tabs?.get === 'function') {
        try {
          const u = String((await chrome.tabs.get(tabId))?.url || '');
          let ok = !u || u === 'about:blank' || u.startsWith(appOrigin);
          if (u && u !== 'about:blank') {
            try { ok = new URL(u).origin === appOrigin; } catch (_) {}
          }
          if (!ok) return fail(tabId, 'non_app_origin', `origin mismatch: ${u.slice(0, 120)}`, true);
        } catch (err) {
          if (kindOf(err) === 'tab_closed') return fail(tabId, 'tab_closed', err, true);
        }
      }
      const raceMs = (promise, ms) => {
        let timer = null;
        return Promise.race([
          Promise.resolve(promise),
          new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('inject_timeout')), ms); })
        ]).finally(() => { if (timer !== null) clearTimeout(timer); });
      };
      try {
        if ((await raceMs(chrome.tabs.sendMessage(tabId, { type: 'LEASE_GET_SNAPSHOT' }), 2000))?.report) return { ok: true, terminal: false, reason: '' };
      } catch (err) {
        if (kindOf(err) === 'tab_closed') return fail(tabId, 'tab_closed', err, true);
      }
      try {
        await raceMs(chrome.scripting.executeScript({ target: { tabId }, files: getFiles() }), 4000);
        return { ok: true, terminal: false, reason: '' };
      } catch (err) {
        const k = kindOf(err);
        return fail(tabId, k, err, k !== 'inject_failed');
      }
    };
  }

  self.GautoUI = { createForegroundUI, createSidenavBackoff, shouldEmitSidenavExpandDiag, createTabInjector };
})();
