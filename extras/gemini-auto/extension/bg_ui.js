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

    async function trustedClickRaw(tabId, pid, activateFirst, canExecute) {
      if (!tabId || !pid || debuggerBusy.has(tabId)) return { ok: false, reason: 'busy_or_no_tab' };
      if (canExecute && !canExecute()) return { ok: false, reason: 'mode_or_doc_changed' };
      debuggerBusy.add(tabId);
      const target = { tabId };
      let attached = false;
      try {
        if (activateFirst) {
          await chrome.tabs.update(tabId, { active: true }).catch(() => {});
          await sleep(45);
        }
        await chrome.debugger.attach(target, '1.3');
        attached = true;
        const sel = JSON.stringify(`[data-gaa-pid="${pid}"]`);
        const prepExpr = `(() => {
          const el = document.querySelector(${sel});
          if (!el || !el.isConnected || el.disabled || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') return { state: 'cleared' };
          const host = el.closest('gem-button');
          if (host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true')) return { state: 'cleared' };
          el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return { state: 'hidden' };
          return { state: 'ready', x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)) };
        })()`;
        const evalRes = await chrome.debugger.sendCommand(target, 'Runtime.evaluate', { expression: prepExpr, returnByValue: true });
        const prep = evalRes?.result?.value;
        if (!prep || prep.state === 'cleared') return { ok: true, reason: 'already_cleared' };
        if (prep.state !== 'ready') return { ok: false, reason: 'button_hidden' };
        for (const pkt of [
          { type: 'mouseMoved', x: prep.x, y: prep.y, button: 'none' },
          { type: 'mousePressed', x: prep.x, y: prep.y, button: 'left', buttons: 1, clickCount: 1 },
          { type: 'mouseReleased', x: prep.x, y: prep.y, button: 'left', buttons: 0, clickCount: 1 }
        ]) {
          await chrome.debugger.sendCommand(target, 'Input.dispatchMouseEvent', pkt);
        }
        await sleep(220);
        const verifyExpr = `(() => {
          const el = document.querySelector(${sel});
          if (!el || !el.isConnected || el.disabled || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') return true;
          const host = el.closest('gem-button');
          return Boolean(host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true'));
        })()`;
        const verRes = await chrome.debugger.sendCommand(target, 'Runtime.evaluate', { expression: verifyExpr, returnByValue: true });
        return verRes?.result?.value ? { ok: true, point: prep } : { ok: false, reason: 'click_unverified' };
      } catch (err) {
        return { ok: false, reason: String(err?.message || err) };
      } finally {
        if (attached) await chrome.debugger.detach(target).catch(() => {});
        debuggerBusy.delete(tabId);
      }
    }

    function performTrustedClick(tabId, pid, serverMode, canExecute) {
      if (!serverMode) return trustedClickRaw(tabId, pid, false, canExecute);
      return enqueue(0, () => trustedClickRaw(tabId, pid, true, canExecute));
    }

    return { enqueue, performTrustedClick };
  }

  self.GautoUI = { createForegroundUI };
})();
