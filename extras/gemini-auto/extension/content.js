(() => {
  'use strict';

  const core = window.__GeminiReflexCore;
  if (!core) return;

  if (window.__GAA_INSTANCE__ && typeof window.__GAA_INSTANCE__.destroy === 'function') {
    try { window.__GAA_INSTANCE__.destroy(); } catch (_) {}
  }

  const LAYOUT_CSS = 'chat-window, conversation-container, model-response, user-query, remy-confirmation-card-v2 { content-visibility: visible !important; }';
  const SOFT_SYNC_COOLDOWN_MS = 35000;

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
  let lastApprovedTs = 0;
  let lastSoftSyncTs = 0;
  const timers = new Set();

  function addTimer(fn, ms) {
    const id = setTimeout(() => { timers.delete(id); fn(); }, ms);
    timers.add(id);
    return id;
  }

  function emitAttention(reason, snippet) {
    window.dispatchEvent(new CustomEvent('gaa:attention', {
      detail: { reason, snippet: (snippet || '').slice(0, 120) }
    }));
  }

  function emitApproved() {
    lastApprovedTs = Date.now();
    window.dispatchEvent(new CustomEvent('gaa:approved', { detail: { ts: lastApprovedTs } }));
  }

  function collectFlaggedPaths() {
    const out = [];
    const seen = new Set();
    document.querySelectorAll('a[href*="/app/"]').forEach((a) => {
      if (a.closest('conversation-action-menu, top-bar-actions, message-actions, model-response, user-query')) return;
      try {
        const u = new URL(a.href, location.origin);
        if (!/^\/app\/[a-zA-Z0-9_-]{4,}$/.test(u.pathname) || seen.has(u.pathname)) return;
        const row = a.closest('gem-nav-list-item') || a.parentElement;
        if (!row) return;
        const icons = Array.from(row.querySelectorAll('mat-icon')).map((i) => (
          i.getAttribute('fonticon') || i.getAttribute('data-mat-icon-name') || i.textContent || ''
        ).trim());
        if (icons.includes('flag')) {
          seen.add(u.pathname);
          out.push(u.pathname);
        }
      } catch (_) {}
    });
    return out;
  }

  function ensureSidenavLinksVisible() {
    const sidenav = document.querySelector('bard-sidenav, side-navigation-content, mat-sidenav');
    if (!sidenav) return;
    const cs = getComputedStyle(sidenav);
    if (cs.display === 'none' || cs.visibility === 'hidden' || sidenav.getBoundingClientRect().width < 60) {
      const btn = document.querySelector('button[data-test-id="side-nav-menu-button"]');
      if (btn) try { btn.click(); } catch (_) {}
    }
  }

  function softSyncIfNeeded(expectedPath) {
    const now = Date.now();
    const curPath = location.pathname || '';
    if (!settings.enabled || !document.hidden) return { ok: false, reason: 'foreground_or_disabled' };
    if (!/^\/app\/[a-zA-Z0-9_-]{4,}$/.test(curPath)) return { ok: false, reason: 'not_chat_route' };
    if (expectedPath && expectedPath !== curPath) return { ok: false, reason: 'path_mismatch' };
    if (core.hasPendingElement() || core.hasThinkingIndicator()) return { ok: false, reason: 'already_active_or_card_present' };
    if (now - lastApprovedTs < SOFT_SYNC_COOLDOWN_MS || now - lastSoftSyncTs < SOFT_SYNC_COOLDOWN_MS) {
      return { ok: false, reason: 'cooldown' };
    }
    ensureSidenavLinksVisible();
    const home = document.querySelector('a[href="/app"], [data-test-id="new-chat-button"] a, [data-test-id="new-chat-button"]');
    const target = document.querySelector(`a[href="${curPath}"], a[href$="${curPath}"]`);
    if (!home || !target) return { ok: false, reason: 'nav_anchors_missing' };
    lastSoftSyncTs = now;
    window.__gaaSoftSyncUntil = now + 2500;
    core.dispatchSyntheticClick(home);
    addTimer(() => {
      const link = document.querySelector(`a[href="${curPath}"], a[href$="${curPath}"]`) || target;
      core.dispatchSyntheticClick(link);
      addTimer(() => { reflex.scanNow(); }, 450);
    }, 120);
    return { ok: true, path: curPath };
  }

  const reflex = core.mount({
    namespace: 'gaa',
    styleId: 'gaa-pending-reveal-css',
    extraCss: LAYOUT_CSS,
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
      if (reflex.isButtonCleared(ev.pid)) {
        emitApproved();
        return;
      }
      if (!settings.useTrustedFallback) {
        ev.el.setAttribute('data-gaa-exhausted', '1');
        emitAttention('自动点击未生效，需要人工确认', ev.snippet);
        return;
      }
      const pt = reflex.prepareTrustedClick(ev.pid, 2);
      if (!pt) {
        if (reflex.isButtonCleared(ev.pid)) {
          emitApproved();
        } else if (ev.el.getAttribute('data-gaa-exhausted') === '1') {
          emitAttention('确认按钮被折叠或不可见，需要人工确认', ev.snippet);
        }
        return;
      }
      chrome.runtime.sendMessage(
        { type: 'GAA_TRUSTED_CLICK', pid: ev.pid, buttonText: ev.label, snippet: ev.snippet },
        (res) => {
          void chrome.runtime.lastError;
          if (res?.ok || reflex.isButtonCleared(ev.pid)) {
            emitApproved();
          } else if (pt.tries >= 2) {
            ev.el.setAttribute('data-gaa-exhausted', '1');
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
    const flaggedPaths = collectFlaggedPaths();
    if (!res.anyPending && document.hidden && flaggedPaths.includes(location.pathname)) {
      softSyncIfNeeded(location.pathname);
    }
    return {
      scannedCards: res.anyPending ? Math.max(1, res.triggered) : 0,
      triggered: res.triggered,
      flaggedPaths
    };
  }

  function inspectDomForDiagnostics() {
    const cards = [...document.querySelectorAll(core.CARD_SEL)];
    const st = reflex.getState();
    const act = core.classifyDomActivity();
    return {
      url: location.href,
      title: document.title,
      visibility: document.visibilityState,
      enabled: st.enabled,
      fusePaused: Date.now() < st.fuseUntilTs,
      domState: act.domState,
      hasPendingCard: act.hasPendingCard,
      hasThinking: act.hasThinking,
      hasStopButton: act.hasStopButton,
      flaggedSidebarPaths: collectFlaggedPaths(),
      notifier: window.__GAA_NOTIFIER__ ? window.__GAA_NOTIFIER__.getStatus() : null,
      cardsFound: cards.length,
      cards: cards.slice(-5).map((c) => {
        const hit = core.findRawPrimaryButton(c, 'gaa');
        const btns = [...c.querySelectorAll('button')].map((b) => ({
          text: core.extractText(b, 40),
          enabled: core.isButtonEnabled(b),
          ready: core.isButtonReady(b),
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
    if (msg?.type === 'GAA_SOFT_SYNC_IF_NEEDED') {
      sendResponse(softSyncIfNeeded(msg.path || ''));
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
    softSyncIfNeeded,
    destroy() {
      reflex.destroy();
      timers.forEach((id) => clearTimeout(id));
      timers.clear();
      document.removeEventListener('visibilitychange', onVisChange);
      try { chrome.storage.onChanged.removeListener(onStorageChanged); } catch (_) {}
      try { chrome.runtime.onMessage.removeListener(onMessage); } catch (_) {}
    }
  };
})();
