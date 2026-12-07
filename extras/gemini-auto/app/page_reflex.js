((APP_ORIGIN, INITIAL_ENABLED, SCRIPT_VER) => {
  'use strict';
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
  const CARD_SEL = 'remy-confirmation-card-v2';
  const CARD_ATTR_SEL = 'remy-confirmation-card-v2, gem-button, gem-button button, response-element, .attachment-container';
  const STATE_SEL = 'bard-sidenav, side-navigation-content, mat-sidenav, conversations-list, gem-icon-button.send-button, input-container, a[href*="/app/"]';
  const RESP_SEL = 'model-response';
  const ctl = {
    enabled: INITIAL_ENABLED,
    loopPaused: false,
    fuseUntilTs: 0,
    lastHref: location.href,
    observer: null,
    cardTimer: null,
    stateTimer: null,
    timers: new Set(),
    lastStatePushTs: 0,
    lastSidenavFixTs: 0,
    lastChatMutTs: Date.now(),
    localClicks: []
  };
  function addTimer(fn, ms) {
    const id = setTimeout(() => { ctl.timers.delete(id); fn(); }, ms);
    ctl.timers.add(id);
    return id;
  }
  function syncCalmStyles() {
    const legacy = document.getElementById('gauto-calm-test');
    if (legacy) legacy.remove();
    const id = 'gauto-calm-css';
    let st = document.getElementById(id);
    if (ctl.enabled) {
      if (!st && (document.head || document.documentElement)) {
        st = document.createElement('style');
        st.id = id;
        (document.head || document.documentElement).appendChild(st);
      }
      if (st) {
        const cssText =
          '*, *::before, *::after { animation-duration: 0.001s !important; animation-iteration-count: 1 !important; transition-duration: 0.001s !important; scroll-behavior: auto !important; caret-color: transparent !important; } ' +
          'thinking-dots-animation, .thinking-dots-animation, mat-progress-spinner, mat-spinner, lottie-player, .lm-glow { display: none !important; } ' +
          'chat-window, conversation-container, model-response, user-query, remy-confirmation-card-v2 { content-visibility: visible !important; } ' +
          'response-element.pending:has(remy-confirmation-card-v2), .attachment-container.pending:has(remy-confirmation-card-v2) { display: block !important; }';
        if (st.textContent !== cssText) st.textContent = cssText;
      }
    } else if (st) {
      st.remove();
    }
  }
  function isShown(el) {
    if (!el || !el.isConnected) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const cs = getComputedStyle(cur);
      if (cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (!cur.classList.contains('ng-animating') && parseFloat(cs.opacity) <= 0.02) return false;
      if (cur === el && cs.pointerEvents === 'none') return false;
      if (cur === document.body) break;
      cur = cur.parentElement;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }
  function isBtnReady(b) {
    if (!b || !isShown(b) || b.disabled || b.hasAttribute('disabled') || b.getAttribute('aria-disabled') === 'true') return false;
    const host = b.closest('gem-button');
    if (host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true')) return false;
    return true;
  }
  function findConfirmCandidate() {
    const cards = document.querySelectorAll(CARD_SEL);
    const now = Date.now();
    let anyPending = false;
    for (let i = cards.length - 1; i >= 0; i--) {
      const card = cards[i];
      let btn = card.querySelector('gem-button.primary-button button:not([disabled]):not([aria-disabled="true"])');
      if (!btn) {
        const rest = card.querySelectorAll('gem-button:not(.secondary-button) button:not([disabled]):not([aria-disabled="true"])');
        if (rest.length) btn = rest[rest.length - 1];
      }
      if (!btn || btn.getAttribute('data-gauto-exhausted') === '1') continue;
      if (!isBtnReady(btn)) {
        try { card.scrollIntoView({ block: 'nearest', behavior: 'instant' }); } catch (_) {}
      }
      if (!isBtnReady(btn)) continue;
      anyPending = true;
      if (now - Number(btn.getAttribute('data-gauto-clicked-ts') || '0') <= 5000) continue;
      const label = (btn.textContent || btn.getAttribute('aria-label') || 'Confirm').replace(/\s+/g, ' ').trim();
      const snippet = (card.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 140);
      return { anyPending: true, target: { el: btn, label, snippet } };
    }
    return { anyPending, target: null };
  }
  function triggerReflexClick(cand) {
    const el = cand.el;
    const now = Date.now();
    ctl.localClicks = ctl.localClicks.filter(ts => now - ts < 60000);
    if (ctl.localClicks.length >= 6) {
      ctl.loopPaused = true;
      ctl.fuseUntilTs = now + 60000;
      pushMsg({ type: 'fuse_tripped', url: location.href, title: document.title || '' });
      addTimer(scanCardsNow, 60500);
      return;
    }
    let pid = el.getAttribute('data-gauto-pid');
    if (!pid) {
      pid = 'p-' + now + '-' + Math.random().toString(36).slice(2, 7);
      el.setAttribute('data-gauto-pid', pid);
    }
    el.setAttribute('data-gauto-clicked-ts', String(now));
    ctl.localClicks.push(now);
    const t0 = performance.now();
    const opts = { bubbles: true, cancelable: true, composed: true, view: window, button: 0, buttons: 1 };
    try {
      el.dispatchEvent(new PointerEvent('pointerdown', opts));
      el.dispatchEvent(new MouseEvent('mousedown', opts));
      el.dispatchEvent(new PointerEvent('pointerup', { ...opts, buttons: 0 }));
      el.dispatchEvent(new MouseEvent('mouseup', { ...opts, buttons: 0 }));
    } catch (_) {}
    el.click();
    const domElapsedMs = Math.max(1, Math.round(performance.now() - t0));
    addTimer(() => {
      const checkEl = document.querySelector('[data-gauto-pid="' + pid + '"]');
      if (!checkEl || !checkEl.isConnected || !isBtnReady(checkEl)) {
        pushMsg({
          type: 'approved', mode: 'DOM-Instant', pid,
          label: cand.label, snippet: cand.snippet,
          latencyMs: domElapsedMs, url: location.href, title: document.title || ''
        });
      } else {
        pushMsg({
          type: 'need_trusted_click', pid,
          label: cand.label, snippet: cand.snippet,
          detectedEpochMs: now, url: location.href, title: document.title || ''
        });
      }
    }, 200);
  }
  function scanCardsNow() {
    ctl.cardTimer = null;
    if (document.readyState === 'loading') return;
    const now = Date.now();
    const { anyPending, target } = findConfirmCandidate();
    if (ctl.loopPaused && (!anyPending || now >= ctl.fuseUntilTs)) {
      ctl.loopPaused = false;
      ctl.fuseUntilTs = 0;
      ctl.localClicks = ctl.localClicks.filter(ts => now - ts < 60000);
    }
    if (target && ctl.enabled && !ctl.loopPaused) {
      triggerReflexClick(target);
    }
  }
  function scheduleCardScan() {
    if (ctl.cardTimer || document.readyState === 'loading') return;
    ctl.cardTimer = setTimeout(scanCardsNow, 12);
  }
  function checkRouteChange() {
    if (location.href === ctl.lastHref) return;
    ctl.lastHref = location.href;
    ctl.lastChatMutTs = Date.now();
    ctl.localClicks = [];
    ctl.loopPaused = false;
    ctl.fuseUntilTs = 0;
    scheduleCardScan();
    scheduleStateSync(80);
  }
  function healSidenavIfNeeded() {
    const now = Date.now();
    if (!ctl.enabled || (now - ctl.lastSidenavFixTs <= 40000)) return;
    const sidenav = document.querySelector('bard-sidenav, side-navigation-content, mat-sidenav');
    if (sidenav) {
      const sr = sidenav.getBoundingClientRect();
      const scs = getComputedStyle(sidenav);
      if (scs.display === 'none' || scs.visibility === 'hidden' || sr.width < 60) {
        const menuBtn = document.querySelector('button[data-test-id="side-nav-menu-button"]');
        if (menuBtn) {
          ctl.lastSidenavFixTs = now;
          menuBtn.click();
          addTimer(pushStateNow, 220);
        }
      }
    }
    const errLink = document.querySelector('[data-test-id="sidenav-error-action-link"]');
    if (errLink) {
      ctl.lastSidenavFixTs = now;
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
  function isComposerGenerating() {
    const stops = document.querySelectorAll('gem-icon-button.send-button.stop button, button.stop-button');
    for (const sb of stops) {
      if (sb.disabled || !sb.isConnected || sb.closest('model-response, message-actions, user-query, conversations-list')) continue;
      const cs = getComputedStyle(sb);
      const r = sb.getBoundingClientRect();
      if (cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0) return true;
    }
    return false;
  }
  function pushStateNow() {
    ctl.stateTimer = null;
    if (document.readyState === 'loading') return;
    ctl.lastStatePushTs = Date.now();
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
    healSidenavIfNeeded();
    const responses = document.querySelectorAll(RESP_SEL);
    const lastResp = responses.length ? responses[responses.length - 1] : null;
    const respLen = lastResp ? (lastResp.textContent || '').length : 0;
    const { anyPending } = findConfirmCandidate();
    pushMsg({
      type: 'state',
      authRequired: false,
      offDomain: false,
      hasAppShell,
      enabled: ctl.enabled,
      loopPaused: ctl.loopPaused,
      url: curHref,
      title,
      isGenerating: isComposerGenerating(),
      respLen,
      chatIdleMs: Math.max(0, Date.now() - ctl.lastChatMutTs),
      anyPendingCardVisible: anyPending,
      docHidden: document.hidden || !document.hasFocus(),
      sidebarLinks: collectSidebarLinks()
    });
  }
  function scheduleStateSync(delayMs = 280) {
    if (ctl.stateTimer || document.readyState === 'loading') return;
    ctl.stateTimer = setTimeout(pushStateNow, delayMs);
  }
  function matchesSelfOrAncestor(node, sel) {
    if (!node || node.nodeType !== 1) return false;
    try { return node.matches(sel) || !!node.closest(sel); } catch (_) { return false; }
  }
  function matchesAddedSubtree(node, sel) {
    if (!node || node.nodeType !== 1) return false;
    try { return node.matches(sel) || !!node.querySelector(sel) || !!node.closest(sel); } catch (_) { return false; }
  }
  function installObserver() {
    const root = document.documentElement || document.body;
    if (!root) return;
    const obs = new MutationObserver((records) => {
      checkRouteChange();
      let cardHit = false;
      let stateHit = false;
      for (let i = 0; i < records.length; i++) {
        const r = records[i];
        if (r.type === 'attributes') {
          if (!cardHit && matchesSelfOrAncestor(r.target, CARD_ATTR_SEL)) cardHit = true;
          if (!stateHit && matchesSelfOrAncestor(r.target, STATE_SEL)) stateHit = true;
        } else if (r.addedNodes && r.addedNodes.length) {
          if (matchesSelfOrAncestor(r.target, RESP_SEL)) ctl.lastChatMutTs = Date.now();
          for (let j = 0; j < r.addedNodes.length; j++) {
            const n = r.addedNodes[j];
            if (n.nodeType === 1) {
              if (!cardHit && matchesAddedSubtree(n, CARD_ATTR_SEL)) cardHit = true;
              if (!stateHit && matchesAddedSubtree(n, STATE_SEL)) stateHit = true;
            }
          }
        } else if (r.removedNodes && r.removedNodes.length) {
          if (!stateHit && matchesSelfOrAncestor(r.target, STATE_SEL)) stateHit = true;
        }
        if (cardHit && stateHit) break;
      }
      if (cardHit) scheduleCardScan();
      if (stateHit || (Date.now() - ctl.lastStatePushTs > 5000)) scheduleStateSync(250);
    });
    obs.observe(root, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['disabled', 'aria-disabled', 'class', 'style']
    });
    ctl.observer = obs;
  }
  const onReady = () => {
    syncCalmStyles();
    installObserver();
    scanCardsNow();
    pushStateNow();
  };
  const onLoad = () => { scanCardsNow(); scheduleStateSync(100); };
  window.__gautoCtl = {
    version: SCRIPT_VER,
    destroy() {
      window.removeEventListener('DOMContentLoaded', onReady);
      window.removeEventListener('load', onLoad);
      window.removeEventListener('popstate', checkRouteChange);
      if (ctl.observer) { ctl.observer.disconnect(); ctl.observer = null; }
      if (ctl.cardTimer) { clearTimeout(ctl.cardTimer); ctl.cardTimer = null; }
      if (ctl.stateTimer) { clearTimeout(ctl.stateTimer); ctl.stateTimer = null; }
      ctl.timers.forEach(id => clearTimeout(id));
      ctl.timers.clear();
    },
    setConfig(cfg) {
      if (typeof cfg.enabled === 'boolean') ctl.enabled = cfg.enabled;
      if (cfg.loopPaused === false) { ctl.loopPaused = false; ctl.fuseUntilTs = 0; ctl.localClicks = []; }
      syncCalmStyles();
      if (ctl.enabled && !ctl.loopPaused) {
        scanCardsNow();
        scheduleStateSync(80);
      }
    },
    scanNow() {
      syncCalmStyles();
      scanCardsNow();
      pushStateNow();
    },
    prepareTrustedClick(pid) {
      const el = document.querySelector('[data-gauto-pid="' + pid + '"]');
      if (!el || !el.isConnected || el.disabled || el.getAttribute('aria-disabled') === 'true') return null;
      const tries = Number(el.getAttribute('data-gauto-trusted-tries') || '0') + 1;
      el.setAttribute('data-gauto-trusted-tries', String(tries));
      if (tries >= 2) el.setAttribute('data-gauto-exhausted', '1');
      el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0
        ? { x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)) }
        : null;
    },
    isButtonCleared(pid) {
      const el = document.querySelector('[data-gauto-pid="' + pid + '"]');
      return !el || !el.isConnected || !isBtnReady(el);
    }
  };
  window.addEventListener('popstate', checkRouteChange);
  if (document.readyState === 'loading') {
    window.addEventListener('DOMContentLoaded', onReady, { once: true });
    window.addEventListener('load', onLoad, { once: true });
  } else {
    onReady();
  }
})
