(() => {
  'use strict';

  const core = window.__GeminiReflexCore;
  if (!core) return;

  if (window.__GAA_INSTANCE__ && typeof window.__GAA_INSTANCE__.destroy === 'function') {
    try { window.__GAA_INSTANCE__.destroy(); } catch (_) {}
  }

  const DEFAULT_SETTINGS = {
    enabled: true,
    delayMs: 200,
    onlyCommandCards: false,
    useTrustedFallback: true,
    preventDiscard: true,
    notifyOnComplete: true,
    notifyMinSec: 5
  };

  let settings = { ...DEFAULT_SETTINGS };

  function emitAttention(reason, snippet) {
    window.dispatchEvent(new CustomEvent('gaa:attention', {
      detail: { reason, snippet: (snippet || '').slice(0, 120) }
    }));
  }

  function emitApproved() {
    window.dispatchEvent(new CustomEvent('gaa:approved', { detail: { ts: Date.now() } }));
  }

  const reflex = core.mount({
    namespace: 'gaa',
    styleId: 'gaa-pending-reveal-css',
    enabled: settings.enabled,
    onlyCommandCards: settings.onlyCommandCards,
    delayMs: settings.delayMs,
    verifyDelayMs: 350,
    cooldownMs: 15000,
    scanDebounceMs: 40,
    clickAll: true,
    isHostStale: () => !chrome.runtime?.id,
    onApproved(ev) {
      emitApproved();
      chrome.runtime.sendMessage({
        type: 'GAA_RECORD_CLICK',
        mode: 'DOM',
        buttonText: ev.label,
        snippet: ev.snippet,
        pageTitle: document.title,
        url: location.href
      }).catch(() => {});
    },
    onNeedTrustedClick(ev) {
      const btn = ev.el;
      const tries = Number(btn.getAttribute('data-gaa-trusted-tries') || '0') + 1;
      if (!settings.useTrustedFallback || tries > 2) {
        btn.setAttribute('data-gaa-exhausted', '1');
        emitAttention('自动点击未生效，需要人工确认', ev.snippet);
        return;
      }
      btn.setAttribute('data-gaa-trusted-tries', String(tries));
      if (tries >= 2) btn.setAttribute('data-gaa-exhausted', '1');
      btn.setAttribute('data-gaa-uid', ev.pid);
      chrome.runtime.sendMessage(
        { type: 'GAA_TRUSTED_CLICK', uid: ev.pid, buttonText: ev.label, snippet: ev.snippet },
        (res) => {
          void chrome.runtime.lastError;
          if (res?.ok || res?.reason === 'button_gone_or_hidden') {
            emitApproved();
          } else if (tries >= 2) {
            emitAttention('CDP 兜底点击失败，需要人工确认', ev.snippet);
          }
        }
      );
    },
    onFuseTripped(ev) {
      emitAttention('自动审批触发 1 分钟熔断保护', ev.snippet);
    }
  });

  function applySettings(next) {
    settings = { ...DEFAULT_SETTINGS, ...(next || {}) };
    reflex.setConfig({
      enabled: settings.enabled,
      onlyCommandCards: settings.onlyCommandCards,
      delayMs: settings.delayMs
    });
  }

  function scanNow() {
    const res = reflex.scanNow();
    return { scannedCards: res.anyPending ? Math.max(1, res.triggered) : 0, triggered: res.triggered };
  }

  function inspectDomForDiagnostics() {
    const cards = [...document.querySelectorAll(core.CARD_SEL)];
    const st = reflex.getState();
    return {
      url: location.href,
      title: document.title,
      visibility: document.visibilityState,
      enabled: st.enabled,
      fusePaused: Date.now() < st.fuseUntilTs,
      notifier: window.__GAA_NOTIFIER__ ? window.__GAA_NOTIFIER__.getStatus() : null,
      cardsFound: cards.length,
      cards: cards.slice(-5).map((c) => {
        const hit = core.findPrimaryButton(c, 'gaa');
        const btns = [...c.querySelectorAll('button')].map((b) => ({
          text: core.extractText(b, 40),
          enabled: core.isButtonReady(b),
          exhausted: b.getAttribute('data-gaa-exhausted') === '1'
        }));
        return {
          displayed: core.isShown(c),
          isCommandCard: core.isCommandCard(c),
          matched: hit ? (core.extractText(hit, 40) || hit.getAttribute('aria-label') || 'Confirm') : null,
          buttons: btns,
          snippet: core.extractText(c, 160)
        };
      })
    };
  }

  chrome.storage.local.get({ settings: DEFAULT_SETTINGS }, (res) => {
    applySettings(res?.settings);
  });

  const onStorageChanged = (changes, area) => {
    if (area === 'local' && changes.settings) {
      applySettings(changes.settings.newValue);
    }
  };
  chrome.storage.onChanged.addListener(onStorageChanged);

  const onVisChange = () => {
    if (!document.hidden && settings.enabled) scanNow();
  };
  document.addEventListener('visibilitychange', onVisChange);

  const onMessage = (msg, _sender, sendResponse) => {
    if (msg?.type === 'GAA_SCAN') {
      sendResponse({ ok: true, ...scanNow() });
      return false;
    }
    if (msg?.type === 'GAA_INSPECT_DOM') {
      sendResponse({ ok: true, report: inspectDomForDiagnostics() });
      return false;
    }
    return false;
  };
  chrome.runtime.onMessage.addListener(onMessage);

  window.__GAA_INSTANCE__ = {
    scan: scanNow,
    inspect: inspectDomForDiagnostics,
    destroy() {
      reflex.destroy();
      document.removeEventListener('visibilitychange', onVisChange);
      try { chrome.storage.onChanged.removeListener(onStorageChanged); } catch (_) {}
      try { chrome.runtime.onMessage.removeListener(onMessage); } catch (_) {}
    }
  };
})();
