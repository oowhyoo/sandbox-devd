((APP_ORIGIN, INITIAL_ENABLED, SCRIPT_VER) => {
  'use strict';
  if (window.top !== window) return;

  function pushMsg(payload) {
    if (typeof window.__gautoPush === 'function') {
      try { window.__gautoPush(JSON.stringify(payload)); } catch (_) {}
    }
  }
  if (window.__gautoCtl && window.__gautoCtl.version === SCRIPT_VER) {
    window.__gautoCtl.setConfig({ enabled: INITIAL_ENABLED });
    window.__gautoCtl.scanNow();
    return;
  }
  if (window.__gautoCtl && typeof window.__gautoCtl.destroy === 'function') {
    try { window.__gautoCtl.destroy(); } catch (_) {}
  }

  const href = location.href || '';
  if (href === 'about:blank') return;
  if ((location.hostname || '').includes('accounts.google.com')) {
    const notifyAuth = () => pushMsg({ type: 'state', authRequired: true, offDomain: false, url: location.href, title: document.title || '' });
    if (document.readyState === 'loading') window.addEventListener('DOMContentLoaded', notifyAuth, { once: true });
    else notifyAuth();
    return;
  }
  const isCaptcha = /\/sorry\b|recaptcha/i.test(href);
  if (!href.startsWith(APP_ORIGIN)) {
    const notifyOff = () => pushMsg({ type: 'state', authRequired: false, offDomain: true, captchaChallenge: isCaptcha, url: location.href, title: document.title || '' });
    if (document.readyState === 'loading') window.addEventListener('DOMContentLoaded', notifyOff, { once: true });
    else notifyOff();
    return;
  }

  const core = window.__GeminiReflexCore;
  if (!core) return;

  const STATE_SEL = 'bard-sidenav, side-navigation-content, mat-sidenav, conversations-list, gem-icon-button.send-button, input-container, a[href*="/app/"]';
  const CALM_CSS =
    '*, *::before, *::after { animation-duration: 0.001s !important; animation-iteration-count: 1 !important; transition-duration: 0.001s !important; scroll-behavior: auto !important; caret-color: transparent !important; } ' +
    'thinking-dots-animation, .thinking-dots-animation, mat-progress-spinner, mat-spinner, lottie-player, .lm-glow { display: none !important; } ' +
    'chat-window, conversation-container, model-response, user-query, remy-confirmation-card-v2 { content-visibility: visible !important; }';

  let stateTimer = null;
  let lastStatePushTs = 0;
  let lastSidenavFixTs = 0;
  let lastChatMutTs = Date.now();
  const timers = new Set();

  function addTimer(fn, ms) {
    const id = setTimeout(() => { timers.delete(id); fn(); }, ms);
    timers.add(id);
    return id;
  }

  function healSidenavIfNeeded(enabled) {
    const now = Date.now();
    if (!enabled || (now - lastSidenavFixTs <= 40000)) return;
    const sidenav = document.querySelector('bard-sidenav, side-navigation-content, mat-sidenav');
    if (sidenav) {
      const sr = sidenav.getBoundingClientRect();
      const scs = getComputedStyle(sidenav);
      if (scs.display === 'none' || scs.visibility === 'hidden' || sr.width < 60) {
        const menuBtn = document.querySelector('button[data-test-id="side-nav-menu-button"]');
        if (menuBtn) {
          lastSidenavFixTs = now;
          menuBtn.click();
          addTimer(pushStateNow, 220);
        }
      }
    }
    const errLink = document.querySelector('[data-test-id="sidenav-error-action-link"]');
    if (errLink) {
      lastSidenavFixTs = now;
      errLink.click();
      addTimer(pushStateNow, 300);
    }
  }

  function collectSidebarLinks() {
    const links = [];
    const seen = new Set();
    document.querySelectorAll('a[href*="/app/"]').forEach((a) => {
      if (a.closest('conversation-action-menu, top-bar-actions, message-actions, model-response, user-query')) return;
      try {
        const u = new URL(a.href, location.origin);
        if (u.origin === APP_ORIGIN && /^\/app\/[a-zA-Z0-9_-]{4,}$/.test(u.pathname) && !seen.has(u.href)) {
          seen.add(u.href);
          links.push({ url: u.href, label: (a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60) });
        }
      } catch (_) {}
    });
    return links.slice(0, 12);
  }

  function scheduleStateSync(delayMs = 280) {
    if (stateTimer || document.readyState === 'loading') return;
    stateTimer = setTimeout(pushStateNow, delayMs);
  }

  let reflex = null;

  function pushStateNow() {
    stateTimer = null;
    if (document.readyState === 'loading' || !reflex) return;
    lastStatePushTs = Date.now();
    const curHref = location.href || '';
    const title = document.title || '';
    if (location.hostname.includes('accounts.google.com')) {
      pushMsg({ type: 'state', authRequired: true, offDomain: false, url: curHref, title });
      return;
    }
    if (curHref !== 'about:blank' && !curHref.startsWith(APP_ORIGIN)) {
      pushMsg({ type: 'state', authRequired: false, offDomain: true, captchaChallenge: /\/sorry\b|recaptcha/i.test(curHref), url: curHref, title });
      return;
    }
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const accountBtn = document.querySelector('a[href*="SignOutOptions"]');
    const hasAppShell = !!document.querySelector('chat-app, bard-sidenav-container, conversations-list, rich-textarea') && !signInLink;
    if (signInLink && !accountBtn) {
      pushMsg({ type: 'state', authRequired: true, offDomain: false, url: curHref, title });
      return;
    }
    const st = reflex.getState();
    healSidenavIfNeeded(st.enabled);
    const responses = document.querySelectorAll('model-response');
    const lastResp = responses.length ? responses[responses.length - 1] : null;
    const respLen = lastResp ? (lastResp.textContent || '').length : 0;
    const { anyPending } = core.findConfirmCandidates({ attrPrefix: 'gauto', cooldownMs: 5000 });
    pushMsg({
      type: 'state',
      authRequired: false,
      offDomain: false,
      hasAppShell,
      enabled: st.enabled,
      loopPaused: st.loopPaused,
      url: curHref,
      title,
      isGenerating: core.hasComposerStopButton(),
      respLen,
      chatIdleMs: Math.max(0, Date.now() - lastChatMutTs),
      anyPendingCardVisible: anyPending,
      docHidden: document.hidden || !document.hasFocus(),
      sidebarLinks: collectSidebarLinks()
    });
  }

  function mountReflex() {
    const legacy = document.getElementById('gauto-calm-test');
    if (legacy) legacy.remove();
    reflex = core.mount({
      namespace: 'gauto',
      styleId: 'gauto-calm-css',
      extraCss: CALM_CSS,
      enabled: INITIAL_ENABLED,
      delayMs: 0,
      verifyDelayMs: 200,
      cooldownMs: 5000,
      scanDebounceMs: 12,
      stateSelector: STATE_SEL,
      onApproved(ev) {
        pushMsg({
          type: 'approved', mode: 'DOM-Instant', pid: ev.pid,
          label: ev.label, snippet: ev.snippet, latencyMs: ev.latencyMs,
          url: location.href, title: document.title || ''
        });
      },
      onNeedTrustedClick(ev) {
        pushMsg({
          type: 'need_trusted_click', pid: ev.pid,
          label: ev.label, snippet: ev.snippet, detectedEpochMs: ev.detectedEpochMs,
          url: location.href, title: document.title || ''
        });
      },
      onFuseTripped() {
        pushMsg({ type: 'fuse_tripped', url: location.href, title: document.title || '' });
      },
      onRouteChange() {
        lastChatMutTs = Date.now();
        scheduleStateSync(80);
      },
      onDomActivity({ stateHit, respMutated }) {
        if (respMutated) lastChatMutTs = Date.now();
        if (stateHit || (Date.now() - lastStatePushTs > 5000)) scheduleStateSync(250);
      }
    });
  }

  const onReady = () => {
    mountReflex();
    reflex.scanNow();
    pushStateNow();
  };
  const onLoad = () => {
    if (reflex) reflex.scanNow();
    scheduleStateSync(100);
  };

  window.__gautoCtl = {
    version: SCRIPT_VER,
    destroy() {
      window.removeEventListener('DOMContentLoaded', onReady);
      window.removeEventListener('load', onLoad);
      if (reflex) { reflex.destroy(); reflex = null; }
      if (stateTimer) { clearTimeout(stateTimer); stateTimer = null; }
      timers.forEach((id) => clearTimeout(id));
      timers.clear();
    },
    setConfig(cfg) {
      if (!reflex) return;
      reflex.setConfig(cfg || {});
      const st = reflex.getState();
      if (st.enabled && !st.loopPaused) scheduleStateSync(80);
    },
    scanNow() {
      if (!reflex) return;
      reflex.scanNow();
      pushStateNow();
    },
    prepareTrustedClick(pid) {
      if (!reflex) return null;
      const pt = reflex.prepareTrustedClick(pid, 2);
      return pt ? { x: pt.x, y: pt.y } : null;
    },
    isButtonCleared(pid) {
      return reflex ? reflex.isButtonCleared(pid) : true;
    }
  };

  if (document.readyState === 'loading') {
    window.addEventListener('DOMContentLoaded', onReady, { once: true });
    window.addEventListener('load', onLoad, { once: true });
  } else {
    onReady();
  }
})
