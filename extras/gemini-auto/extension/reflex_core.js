(() => {
  'use strict';

  const CARD_SEL = 'remy-confirmation-card-v2';
  const CARD_ATTR_SEL = 'remy-confirmation-card-v2, gem-button, gem-button button, response-element, .attachment-container';
  const STOP_BTN_SEL = 'gem-icon-button.send-button.stop button, button.stop-button';
  const STOP_EXCLUDE_SEL = 'model-response, message-actions, user-query, conversations-list';
  const GLOBAL_THINKING_SEL = 'thinking-dots-animation, .thinking-dots-animation';
  const LATEST_RESP_THINKING_SEL = 'thinking-dots-animation, .thinking-dots-animation, mat-progress-spinner, mat-spinner, mat-progress-bar, bard-avatar[data-is-loading="true"], bard-avatar[data-is-loading="true"] .avatar_spinner_animation, bard-avatar[data-is-loading="true"] lottie-player, [aria-busy="true"]';
  const THINKING_EXCLUDE_SEL = 'conversations-list, side-navigation-content, remy-confirmation-card-v2';
  const PROC_HEADER_SEL = '.response-container-header-processing-state';
  const RESPONSE_ACTIONS_SEL = 'message-actions button:not([disabled]):not([aria-disabled="true"]), message-actions [role="button"]:not([aria-disabled="true"])';
  const CMD_NODE_SEL = 'pre, code, code-block, .code-block, .command, [data-test-id*="command"], [data-test-id*="code"]';
  const PENDING_CARD_SEL = 'remy-confirmation-card-v2 gem-button:not(.secondary-button) button:not([disabled]):not([aria-disabled="true"])';
  const PENDING_REVEAL_CSS = 'response-element.pending:has(remy-confirmation-card-v2), .attachment-container.pending:has(remy-confirmation-card-v2) { display: block !important; }';
  const SIDENAV_MENU_BTN_SEL = 'button[data-test-id="side-nav-menu-button"]';
  const MODAL_DIALOG_SEL = 'mat-dialog-container, [role="dialog"]';
  const MODAL_DISALLOW_SEL = 'input, textarea, select, remy-confirmation-card-v2';
  const MODAL_ACTION_BTN_SEL = 'button, [role="button"]';
  const MODAL_DISMISS_COOLDOWN_MS = 10000;
  const MAX_TAIL_SKIP_SCAN = 4;
  const POST_EXPAND_RESCAN_DELAYS = [150, 600];
  const POST_EXPAND_COOLDOWN_MS = 5000;
  let lastModalDismissTs = 0;

  function checkVisible(el, mode) {
    if (!el || !el.isConnected) return false;
    const checkOpacity = mode === true || mode === 'visual';
    const checkPointer = mode === true;
    for (let cur = el; cur && cur.nodeType === 1; cur = cur.parentElement) {
      const cs = window.getComputedStyle(cur);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (checkOpacity && !cur.classList.contains('ng-animating') && parseFloat(cs.opacity) <= 0.02) return false;
      if (checkPointer && cur === el && cs.pointerEvents === 'none') return false;
      if (cur === document.body) break;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  const isLayoutVisible = (el) => checkVisible(el, false);
  const isVisualVisible = (el) => checkVisible(el, 'visual');
  const isShown = (el) => checkVisible(el, true);
  const extractText = (el, limit = 160) => (el?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, limit);
  const isCommandCard = (card) => !!(card && card.querySelector(CMD_NODE_SEL));

  function isButtonEnabled(btn) {
    if (!btn || !btn.isConnected || btn.disabled || btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true') return false;
    const host = btn.closest('gem-button');
    return !(host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true'));
  }

  const isButtonReady = (btn) => isButtonEnabled(btn) && isShown(btn);

  function findRawPrimaryButton(card, attrPrefix = 'gauto') {
    if (!card) return null;
    let btn = card.querySelector('gem-button.primary-button button:not([disabled]):not([aria-disabled="true"])');
    if (!btn) {
      const rest = card.querySelectorAll('gem-button:not(.secondary-button) button:not([disabled]):not([aria-disabled="true"])');
      if (rest.length) btn = rest[rest.length - 1];
    }
    return (btn && isButtonEnabled(btn) && btn.getAttribute(`data-${attrPrefix}-exhausted`) !== '1') ? btn : null;
  }

  function expandCollapsedCard(card) {
    const scope = card.closest('model-response') || card.parentElement || card;
    for (const tog of scope.querySelectorAll('button[aria-expanded="false"], [role="button"][aria-expanded="false"]')) {
      if (!tog.closest('gem-button') && (card.contains(tog) || tog.contains(card) || tog.closest('model-thoughts, .thoughts-container'))) {
        try { tog.click(); } catch (_) {}
      }
    }
    try { card.scrollIntoView({ block: 'nearest', behavior: 'instant' }); } catch (_) {}
  }

  function findPrimaryButton(card, attrPrefix = 'gauto') {
    const btn = findRawPrimaryButton(card, attrPrefix);
    if (!btn) return null;
    if (!isButtonReady(btn)) expandCollapsedCard(card);
    return isButtonReady(btn) ? btn : null;
  }

  function collectCandidateCards(includeSkips) {
    const seen = new Set();
    const out = [];
    const activeBtns = document.querySelectorAll(PENDING_CARD_SEL);
    for (let i = activeBtns.length - 1; i >= 0; i--) {
      const card = activeBtns[i].closest(CARD_SEL);
      if (card && !seen.has(card)) { seen.add(card); out.push(card); }
    }
    if (includeSkips) {
      const allCards = document.querySelectorAll(CARD_SEL);
      const stopAt = Math.max(0, allCards.length - MAX_TAIL_SKIP_SCAN);
      for (let i = allCards.length - 1; i >= stopAt; i--) {
        const card = allCards[i];
        if (!seen.has(card)) { seen.add(card); out.push(card); }
      }
    }
    return out;
  }

  function findConfirmCandidates(opts = {}) {
    const attrPrefix = opts.attrPrefix || 'gauto', cooldownMs = Number(opts.cooldownMs ?? 5000);
    const onlyCommandCards = !!opts.onlyCommandCards, includeSkips = opts.includeSkips !== false;
    const cards = collectCandidateCards(includeSkips), now = Date.now();
    let anyPending = false;
    const targets = [], skips = [];
    for (let i = 0; i < cards.length; i++) {
      const card = cards[i];
      if (card.getAttribute(`data-${attrPrefix}-approved`) === '1' || card.getAttribute(`data-${attrPrefix}-approving`) === '1') continue;
      if (onlyCommandCards && !isCommandCard(card)) continue;
      const anyBtn = card.querySelector('gem-button.primary-button button') || card.querySelector('gem-button:not(.secondary-button) button');
      if (anyBtn && (anyBtn.getAttribute(`data-${attrPrefix}-approved`) === '1' || anyBtn.getAttribute(`data-${attrPrefix}-approving`) === '1')) continue;
      const rawBtn = findRawPrimaryButton(card, attrPrefix);
      if (!rawBtn) {
        if (includeSkips && anyBtn) {
          const clickedTs = Number(anyBtn.getAttribute(`data-${attrPrefix}-clicked-ts`) || '0');
          if (clickedTs > 0 && (now - clickedTs) <= cooldownMs) continue;
          const reason = anyBtn.getAttribute(`data-${attrPrefix}-exhausted`) === '1' ? 'already_exhausted' : 'button_disabled';
          skips.push({ card, el: anyBtn, reason, label: extractText(anyBtn, 40), snippet: extractText(card, 160) });
        }
        continue;
      }
      anyPending = true;
      const btn = isButtonReady(rawBtn) ? rawBtn : findPrimaryButton(card, attrPrefix);
      if (!btn) {
        skips.push({ card, el: rawBtn, reason: 'button_not_visible', label: extractText(rawBtn, 40), snippet: extractText(card, 160) });
        continue;
      }
      if (now - Number(btn.getAttribute(`data-${attrPrefix}-clicked-ts`) || '0') <= cooldownMs) {
        skips.push({ card, el: btn, reason: 'cooldown_active', label: extractText(btn, 40), snippet: extractText(card, 160) });
        continue;
      }
      const label = extractText(btn, 40) || (btn.getAttribute('aria-label') || 'Confirm').trim();
      targets.push({ card, el: btn, label, snippet: extractText(card, 160) });
    }
    return { anyPending, targets, skips };
  }

  function dispatchSyntheticClick(btn) {
    const opts = { bubbles: true, cancelable: true, composed: true, view: window, button: 0, buttons: 1 };
    try {
      btn.dispatchEvent(new PointerEvent('pointerdown', opts));
      btn.dispatchEvent(new MouseEvent('mousedown', opts));
      btn.dispatchEvent(new PointerEvent('pointerup', { ...opts, buttons: 0 }));
      btn.dispatchEvent(new MouseEvent('mouseup', { ...opts, buttons: 0 }));
    } catch (_) {}
    btn.click();
  }

  function hasComposerStopButton() {
    for (const b of document.querySelectorAll(STOP_BTN_SEL)) {
      if (!b.disabled && !b.closest(STOP_EXCLUDE_SEL) && isLayoutVisible(b)) return true;
    }
    return false;
  }

  function isResponseCompleted(resp) {
    if (!resp || typeof resp.querySelectorAll !== 'function') return false;
    for (const btn of resp.querySelectorAll(RESPONSE_ACTIONS_SEL)) {
      if (isVisualVisible(btn)) return true;
    }
    return false;
  }

  function hasThinkingIndicator(opts = {}) {
    const resps = document.querySelectorAll('model-response');
    const latestResp = resps.length ? resps[resps.length - 1] : null;
    for (const el of document.querySelectorAll(GLOBAL_THINKING_SEL)) {
      if (el.closest(THINKING_EXCLUDE_SEL) || el.closest('model-response')) continue;
      if (isVisualVisible(el)) return true;
    }
    if (!latestResp) return false;
    const hasStop = typeof opts.hasStopButton === 'boolean' ? opts.hasStopButton : hasComposerStopButton();
    const hasPending = typeof opts.hasPendingCard === 'boolean' ? opts.hasPendingCard : hasPendingElement();
    if (!hasStop && !hasPending && isResponseCompleted(latestResp)) return false;
    for (const el of latestResp.querySelectorAll(LATEST_RESP_THINKING_SEL)) {
      if (!el.closest(THINKING_EXCLUDE_SEL) && isVisualVisible(el)) return true;
    }
    const proc = latestResp.querySelector(PROC_HEADER_SEL);
    return !!(proc && isVisualVisible(proc) && (proc.textContent || '').trim().length > 0);
  }

  function hasPendingElement() {
    for (const b of document.querySelectorAll(PENDING_CARD_SEL)) {
      if (isButtonEnabled(b)) return true;
    }
    return false;
  }

  function dismissBenignInfoModal(opts = {}) {
    const href = String(location.href || '');
    if (/accounts\.google\.com|\/sorry\b|recaptcha/i.test(href)) return { dismissed: false, reason: 'unsafe_url' };
    const normPath = String(location.pathname || '').replace(/\/+$/, '');
    if (!/^\/app(\/[a-zA-Z0-9_-]{4,})?$/.test(normPath)) return { dismissed: false, reason: 'not_app_route' };
    const cooldownMs = Number(opts.cooldownMs ?? MODAL_DISMISS_COOLDOWN_MS);
    const now = Date.now();
    if (lastModalDismissTs > 0 && (now - lastModalDismissTs) < cooldownMs) return { dismissed: false, reason: 'cooldown' };
    const dialogs = document.querySelectorAll(MODAL_DIALOG_SEL);
    for (let i = 0; i < dialogs.length; i++) {
      const dlg = dialogs[i];
      if (!isShown(dlg) || dlg.querySelector(MODAL_DISALLOW_SEL)) continue;
      const btns = [];
      const rawBtns = dlg.querySelectorAll(MODAL_ACTION_BTN_SEL);
      for (let j = 0; j < rawBtns.length; j++) {
        if (isButtonEnabled(rawBtns[j]) && isShown(rawBtns[j])) btns.push(rawBtns[j]);
      }
      if (btns.length !== 1) continue;
      lastModalDismissTs = now;
      dispatchSyntheticClick(btns[0]);
      return { dismissed: true, label: extractText(btns[0], 40), snippet: extractText(dlg, 120) };
    }
    return { dismissed: false, reason: 'no_match' };
  }

  function classifyDomActivity(anyPendingOverride) {
    const hasPendingCard = typeof anyPendingOverride === 'boolean' ? anyPendingOverride : hasPendingElement();
    const rawStopButton = hasComposerStopButton();
    const hasThinking = hasThinkingIndicator({ hasStopButton: rawStopButton, hasPendingCard });
    let hasStopButton = rawStopButton;
    if (!hasPendingCard && !hasThinking && rawStopButton) {
      const resps = document.querySelectorAll('model-response');
      const latestResp = resps.length ? resps[resps.length - 1] : null;
      if (latestResp && isResponseCompleted(latestResp)) hasStopButton = false;
    }
    const domState = hasPendingCard ? 'WAITING_APPROVAL' : (hasThinking ? 'THINKING' : (hasStopButton ? 'TOOL_RUNNING' : 'IDLE'));
    return { domState, hasPendingCard, hasThinking, hasStopButton };
  }

  function findSidenavMenuBtn() {
    return (
      document.querySelector('button[data-test-id="side-nav-menu-button"]') ||
      document.querySelector('button[data-test-id="side-nav-sparkle-button"]') ||
      document.querySelector('button[data-test-id="bard-sidenav-menu-button"]') ||
      document.querySelector('[data-test-id="bard-sidenav-menu-button"] button') ||
      document.querySelector('[data-test-id="side-nav-menu-button"]') ||
      document.querySelector('[data-test-id="side-nav-sparkle-button"]') ||
      document.querySelector('[data-test-id="bard-sidenav-menu-button"]')
    );
  }

  function findSidenavAnchor() {
    return (
      document.querySelector('bard-sidenav-header') ||
      document.querySelector('side-navigation-content') ||
      document.querySelector('mat-sidenav') ||
      document.querySelector('bard-sidenav')
    );
  }

  function dispatchHoverReveal(target) {
    if (!target) return;
    for (const type of ['pointerover', 'mouseover', 'mouseenter']) {
      try {
        const Ev = type.startsWith('pointer') && typeof PointerEvent === 'function' ? PointerEvent : MouseEvent;
        target.dispatchEvent(new Ev(type, { bubbles: true, cancelable: true }));
      } catch (_) {}
    }
  }

  function isSidenavOpen() {
    const menuBtn = findSidenavMenuBtn();
    if (menuBtn && menuBtn.getAttribute('aria-expanded') === 'false') return false;
    const sidenav = document.querySelector('side-navigation-content') || document.querySelector('mat-sidenav') || document.querySelector('bard-sidenav');
    if (sidenav) {
      if (sidenav.getAttribute('aria-hidden') === 'true' || sidenav.hasAttribute('collapsed') || sidenav.classList.contains('collapsed') || sidenav.closest('[aria-hidden="true"], [hidden]')) return false;
      const scs = getComputedStyle(sidenav), sr = sidenav.getBoundingClientRect();
      if (scs.display === 'none' || scs.visibility === 'hidden' || sr.width <= 0 || sr.height <= 0) return false;
    }
    const list = document.querySelector('conversations-list');
    if (!list || list.getAttribute('aria-hidden') === 'true' || list.closest('[aria-hidden="true"], [hidden]')) return false;
    const lcs = getComputedStyle(list), lr = list.getBoundingClientRect();
    return lcs.display !== 'none' && lcs.visibility !== 'hidden' && lr.width > 0 && lr.height > 0;
  }

  function locateSidenavTarget(phase = 'hover') {
    if (isSidenavOpen()) return { state: 'already_open' };
    if (phase === 'verify') return { state: 'closed' };
    const menuBtn = findSidenavMenuBtn();
    if (menuBtn) {
      const r = menuBtn.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) {
        return { state: 'button', x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)) };
      }
    }
    if (phase === 'click') return { state: 'no_button' };
    const anchor = findSidenavAnchor();
    if (!anchor) return { state: 'no_anchor' };
    const r = anchor.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return { state: 'hidden_anchor' };
    const cell = Math.min(r.width, r.height);
    return { state: 'hover', x: Math.max(1, Math.round(r.left + cell / 2)), y: Math.max(1, Math.round(r.top + cell / 2)) };
  }

  function probeTrustedButton(pid, phase = 'prep', ns = 'gaa') {
    if (!pid) return phase === 'verify' ? { cleared: true } : { state: 'cleared' };
    const el = document.querySelector(`[data-${ns}-pid="${pid}"]`);
    if (!isButtonEnabled(el)) {
      return phase === 'verify' ? { cleared: true } : { state: 'cleared' };
    }
    if (phase === 'verify') return { cleared: false };
    try { el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' }); } catch (_) {}
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return { state: 'hidden' };
    return { state: 'ready', x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)) };
  }

  function matchesSelfOrAncestor(node, sel) {
    if (!node || node.nodeType !== 1 || !sel) return false;
    try { return node.matches(sel) || !!node.closest(sel); } catch (_) { return false; }
  }

  function matchesAddedSubtree(node, sel) {
    if (!node || node.nodeType !== 1 || !sel) return false;
    try { return node.matches(sel) || !!node.querySelector(sel) || !!node.closest(sel); } catch (_) { return false; }
  }

  function syncRevealCss(enabled, styleId, extraCss = '') {
    const id = styleId || 'gemini-reflex-reveal-css';
    let st = document.getElementById(id);
    if (!enabled) { if (st) st.remove(); return; }
    if (!st && (document.head || document.documentElement)) {
      st = document.createElement('style'); st.id = id;
      (document.head || document.documentElement).appendChild(st);
    }
    if (st) {
      const cssText = extraCss ? `${extraCss} ${PENDING_REVEAL_CSS}` : PENDING_REVEAL_CSS;
      if (st.textContent !== cssText) st.textContent = cssText;
    }
  }

  function createPhaseTracker(opts = {}) {
    const settleMs = Number(opts.settleMs ?? 4000), approveCooldownMs = Number(opts.approveCooldownMs ?? 10000), responseQuietMs = Number(opts.responseQuietMs ?? 3500);
    let phase = 'IDLE', runStartedAt = 0, settlingAt = 0, lastApproveAt = 0, lastRespSig = '', lastRespChangeAt = 0;

    function sampleLatestResponse(now) {
      const resps = document.querySelectorAll('model-response');
      if (!resps.length) return false;
      const latest = resps[resps.length - 1];
      const sig = `${resps.length}:${(latest.textContent || '').length}:${latest.querySelectorAll('*').length}`;
      if (sig !== lastRespSig) { lastRespSig = sig; lastRespChangeAt = now; return true; }
      return now - lastRespChangeAt < responseQuietMs;
    }

    function getActiveReasons(now = Date.now()) {
      const reasons = [];
      const hasStop = hasComposerStopButton();
      const hasPending = hasPendingElement();
      const hasThink = hasThinkingIndicator({ hasStopButton: hasStop, hasPendingCard: hasPending });
      if (hasStop) reasons.push('stop-btn');
      if (hasThink) reasons.push('thinking-indicator');
      if (hasPending) reasons.push('pending-element');
      if (lastApproveAt && (hasStop || hasThink) && now - lastApproveAt > 250) lastApproveAt = 0;
      if (lastApproveAt && now - lastApproveAt < approveCooldownMs) reasons.push('post-approve-cooldown');
      if ((phase === 'RUNNING' || phase === 'SETTLING') && sampleLatestResponse(now)) reasons.push('response-mutating');
      return reasons;
    }

    function setPhase(next) {
      if (phase === next) return;
      const prev = phase; phase = next;
      if (typeof opts.onPhaseChange === 'function') opts.onPhaseChange(next, prev);
    }

    function reset() { setPhase('IDLE'); runStartedAt = settlingAt = lastApproveAt = lastRespChangeAt = 0; lastRespSig = ''; }
    function noteApproved(now = Date.now()) { lastApproveAt = now; if (phase === 'SETTLING') { setPhase('RUNNING'); settlingAt = 0; } }

    function tick(now = Date.now()) {
      const reasons = getActiveReasons(now), active = reasons.length > 0;
      if (phase === 'IDLE' || phase === 'COMPLETED') {
        if (reasons.includes('stop-btn') || reasons.includes('thinking-indicator')) {
          runStartedAt = now; settlingAt = 0; sampleLatestResponse(now); setPhase('RUNNING');
          if (typeof opts.onRunStart === 'function') opts.onRunStart();
        }
        return { phase, reasons };
      }
      if (phase === 'RUNNING') {
        if (!active) { settlingAt = now; setPhase('SETTLING'); }
        return { phase, reasons };
      }
      if (phase === 'SETTLING') {
        if (active) { settlingAt = 0; setPhase('RUNNING'); return { phase, reasons }; }
        if (now - settlingAt >= settleMs) {
          const durationSec = Math.max(0, Math.round((settlingAt - runStartedAt) / 1000));
          runStartedAt = settlingAt = 0; setPhase('COMPLETED');
          if (typeof opts.onComplete === 'function') opts.onComplete({ durationSec });
        }
      }
      return { phase, reasons };
    }

    return { tick, reset, noteApproved, getActiveReasons, getPhase: () => phase };
  }

  function mount(config = {}) {
    const ns = config.namespace || 'gauto', genKey = `${ns}ReflexGen`, myGen = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    if (document.documentElement) document.documentElement.dataset[genKey] = myGen;

    const state = {
      enabled: config.enabled !== false, onlyCommandCards: !!config.onlyCommandCards,
      delayMs: Math.max(0, Number(config.delayMs ?? 0)), verifyDelayMs: Math.max(50, Number(config.verifyDelayMs ?? 200)),
      cooldownMs: Math.max(500, Number(config.cooldownMs ?? 5000)), scanDebounceMs: Math.max(10, Number(config.scanDebounceMs ?? 12)),
      loopPaused: false, fuseUntilTs: 0, lastHref: location.href,
      localClicks: [], observer: null, cardTimer: null, timers: new Set(),
      postExpandTimers: new Map(), destroyed: false
    };

    const isStale = () => state.destroyed || (typeof config.isHostStale === 'function' && config.isHostStale()) || !!(document.documentElement && document.documentElement.dataset[genKey] !== myGen);
    const syncStyles = () => syncRevealCss(state.enabled, config.styleId || `${ns}-reveal-css`, config.extraCss || '');

    function addTimer(fn, ms) {
      const id = setTimeout(() => { state.timers.delete(id); if (isStale()) { destroy(); return; } fn(); }, ms);
      state.timers.add(id); return id;
    }

    function clearPostExpandTimers() {
      for (const id of state.postExpandTimers.values()) {
        clearTimeout(id);
        state.timers.delete(id);
      }
      state.postExpandTimers.clear();
    }

    function schedulePostExpandRescans() {
      if (!state.enabled || state.loopPaused || document.readyState === 'loading' || isStale()) return;
      for (const delay of POST_EXPAND_RESCAN_DELAYS) {
        if (state.postExpandTimers.has(delay)) continue;
        const id = addTimer(() => {
          state.postExpandTimers.delete(delay);
          if (!state.enabled || state.loopPaused || isStale()) return;
          scanNow();
        }, delay);
        state.postExpandTimers.set(delay, id);
      }
    }

    function checkRouteChange() {
      if (location.href === state.lastHref) return false;
      state.lastHref = location.href; state.localClicks = []; state.loopPaused = false; state.fuseUntilTs = 0;
      clearPostExpandTimers();
      if (typeof config.onRouteChange === 'function') config.onRouteChange({ href: location.href });
      return true;
    }

    function triggerClick(cand) {
      const el = cand.el, now = Date.now();
      state.localClicks = state.localClicks.filter((ts) => now - ts < 60000);
      if (state.localClicks.length >= 6) {
        state.loopPaused = true; state.fuseUntilTs = now + 60000;
        if (typeof config.onFuseTripped === 'function') config.onFuseTripped({ snippet: cand.snippet });
        addTimer(scanNow, 60500); return;
      }
      let pid = el.getAttribute(`data-${ns}-pid`);
      if (!pid) { pid = `${ns}-${now}-${Math.random().toString(36).slice(2, 7)}`; el.setAttribute(`data-${ns}-pid`, pid); }
      el.setAttribute(`data-${ns}-clicked-ts`, String(now));
      const doClick = () => {
        if (!state.enabled || !isButtonReady(el)) return;
        const clickTs = Date.now();
        state.localClicks.push(clickTs); el.setAttribute(`data-${ns}-clicked-ts`, String(clickTs));
        el.setAttribute(`data-${ns}-approving`, '1');
        if (cand.card) cand.card.setAttribute(`data-${ns}-approving`, '1');
        const t0 = performance.now();
        dispatchSyntheticClick(el);
        const latencyMs = Math.max(1, Math.round(performance.now() - t0));
        addTimer(() => {
          const checkEl = document.querySelector(`[data-${ns}-pid="${pid}"]`);
          if (!checkEl || !checkEl.isConnected || !isButtonReady(checkEl)) {
            el.removeAttribute(`data-${ns}-approving`);
            if (cand.card) cand.card.removeAttribute(`data-${ns}-approving`);
            markCardApproved(checkEl || el);
            if (typeof config.onApproved === 'function') config.onApproved({ pid, el, label: cand.label, snippet: cand.snippet, latencyMs });
          } else if (typeof config.onNeedTrustedClick === 'function') {
            config.onNeedTrustedClick({ pid, el: checkEl, label: cand.label, snippet: cand.snippet, detectedEpochMs: clickTs });
          }
        }, state.verifyDelayMs);
      };
      if (state.delayMs > 0) addTimer(doClick, state.delayMs); else doClick();
    }

    function scanNow() {
      state.cardTimer = null;
      if (isStale()) { destroy(); return { anyPending: false, triggered: 0 }; }
      if (document.readyState === 'loading') return { anyPending: false, triggered: 0 };
      checkRouteChange(); syncStyles();
      const now = Date.now();
      const { anyPending, targets, skips } = findConfirmCandidates({ attrPrefix: ns, cooldownMs: state.cooldownMs, onlyCommandCards: state.onlyCommandCards });
      if (state.loopPaused && (!anyPending || now >= state.fuseUntilTs)) {
        state.loopPaused = false; state.fuseUntilTs = 0;
        state.localClicks = state.localClicks.filter((ts) => now - ts < 60000);
      }
      let triggered = 0;
      if (targets.length && state.enabled && !state.loopPaused) {
        const limit = config.clickAll ? targets.length : 1;
        for (let i = 0; i < limit; i++) { triggerClick(targets[i]); triggered++; }
      } else if (targets.length && !state.enabled && typeof config.onCardSkipped === 'function') {
        config.onCardSkipped({ ...targets[0], reason: 'guard_disabled' });
      }
      let scheduledPostExpand = false;
      if (skips.length && state.enabled && !state.loopPaused) {
        for (let i = 0; i < skips.length; i++) {
          const sk = skips[i];
          if (sk.reason !== 'button_not_visible' || !sk.card) continue;
          const prevTs = Number(sk.card.getAttribute(`data-${ns}-expand-ts`) || '0');
          if ((now - prevTs) >= POST_EXPAND_COOLDOWN_MS) {
            sk.card.setAttribute(`data-${ns}-expand-ts`, String(now));
            scheduledPostExpand = true;
          }
        }
        if (scheduledPostExpand) schedulePostExpandRescans();
      }
      const rescanPending = state.postExpandTimers.size > 0;
      if (skips.length && typeof config.onCardSkipped === 'function') {
        for (let i = 0; i < skips.length; i++) {
          const sk = skips[i];
          config.onCardSkipped(sk.reason === 'button_not_visible' ? { ...sk, rescanPending } : sk);
        }
      }
      return { anyPending, triggered, rescanPending };
    }

    function scheduleCardScan() {
      if (!state.cardTimer && document.readyState !== 'loading' && !isStale()) {
        state.cardTimer = setTimeout(scanNow, state.scanDebounceMs);
      }
    }

    function onMutations(records) {
      if (isStale()) { destroy(); return; }
      checkRouteChange();
      let cardHit = false, stateHit = false, respMutated = false;
      const stateSel = config.stateSelector || '', respSel = config.responseSelector || 'model-response';
      for (let i = 0; i < records.length; i++) {
        const r = records[i];
        if (r.type === 'attributes') {
          if (!cardHit && matchesSelfOrAncestor(r.target, CARD_ATTR_SEL)) cardHit = true;
          if (stateSel && !stateHit && matchesSelfOrAncestor(r.target, stateSel)) stateHit = true;
        } else if (r.addedNodes && r.addedNodes.length) {
          if (matchesSelfOrAncestor(r.target, respSel)) respMutated = true;
          for (let j = 0; j < r.addedNodes.length; j++) {
            const n = r.addedNodes[j];
            if (n.nodeType === 1) {
              if (!cardHit && matchesAddedSubtree(n, CARD_ATTR_SEL)) cardHit = true;
              if (stateSel && !stateHit && matchesAddedSubtree(n, stateSel)) stateHit = true;
            }
          }
        } else if (r.removedNodes && r.removedNodes.length && stateSel && !stateHit) {
          if (matchesSelfOrAncestor(r.target, stateSel)) {
            stateHit = true;
          } else {
            for (let j = 0; j < r.removedNodes.length; j++) {
              if (r.removedNodes[j].nodeType === 1 && matchesAddedSubtree(r.removedNodes[j], stateSel)) {
                stateHit = true; break;
              }
            }
          }
        }
        if (cardHit && (!stateSel || stateHit) && respMutated) break;
      }
      if (cardHit && state.enabled) scheduleCardScan();
      if (typeof config.onDomActivity === 'function') config.onDomActivity({ cardHit, stateHit, respMutated });
    }

    const onPopstate = () => { if (isStale()) { destroy(); return; } checkRouteChange(); scheduleCardScan(); };

    function destroy() {
      if (state.destroyed) return;
      state.destroyed = true;
      window.removeEventListener('popstate', onPopstate);
      if (state.observer) { state.observer.disconnect(); state.observer = null; }
      if (state.cardTimer) { clearTimeout(state.cardTimer); state.cardTimer = null; }
      clearPostExpandTimers();
      state.timers.forEach((id) => clearTimeout(id)); state.timers.clear();
    }

    window.addEventListener('popstate', onPopstate);
    syncStyles();
    const root = document.documentElement || document.body;
    if (root) {
      state.observer = new MutationObserver(onMutations);
      state.observer.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ['disabled', 'aria-disabled', 'class', 'style', 'hidden', 'fonticon', 'data-mat-icon-name'] });
    }

    function markCardApproved(targetEl) {
      if (!targetEl || typeof targetEl.setAttribute !== 'function') return;
      targetEl.setAttribute(`data-${ns}-approved`, '1');
      const card = typeof targetEl.closest === 'function' ? targetEl.closest(CARD_SEL) : null;
      if (card && typeof card.setAttribute === 'function') card.setAttribute(`data-${ns}-approved`, '1');
    }

    return {
      scanNow, scheduleCardScan, syncStyles, isStale, destroy, markApproved: markCardApproved,
      setConfig(patch = {}) {
        if (typeof patch.enabled === 'boolean') state.enabled = patch.enabled;
        if (typeof patch.onlyCommandCards === 'boolean') state.onlyCommandCards = patch.onlyCommandCards;
        if (patch.delayMs !== undefined) state.delayMs = Math.max(0, Number(patch.delayMs) || 0);
        if (patch.loopPaused === false) { state.loopPaused = false; state.fuseUntilTs = 0; state.localClicks = []; }
        syncStyles(); if (state.enabled && !state.loopPaused) scanNow();
      },
      prepareTrustedClick(pid, maxTries = 2) {
        const el = document.querySelector(`[data-${ns}-pid="${pid}"]`);
        if (!isButtonEnabled(el)) return null;
        const card = el.closest(CARD_SEL);
        if (card && !isButtonReady(el)) expandCollapsedCard(card);
        const tries = Number(el.getAttribute(`data-${ns}-trusted-tries`) || '0') + 1;
        el.setAttribute(`data-${ns}-trusted-tries`, String(tries));
        if (tries >= maxTries) el.setAttribute(`data-${ns}-exhausted`, '1');
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 ? { x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)), tries } : null;
      },
      isButtonCleared(pid) {
        const el = document.querySelector(`[data-${ns}-pid="${pid}"]`);
        return !el || !el.isConnected || !isButtonEnabled(el);
      },
      getState: () => ({ enabled: state.enabled, loopPaused: state.loopPaused, fuseUntilTs: state.fuseUntilTs })
    };
  }

  window.__GeminiReflexCore = {
    CARD_SEL, CMD_NODE_SEL, PENDING_REVEAL_CSS, SIDENAV_MENU_BTN_SEL, isLayoutVisible, isVisualVisible, isShown, isButtonEnabled, isButtonReady,
    extractText, isCommandCard, findRawPrimaryButton, findPrimaryButton, findConfirmCandidates, dispatchSyntheticClick,
    isResponseCompleted, hasComposerStopButton, hasThinkingIndicator, hasPendingElement, dismissBenignInfoModal, classifyDomActivity,
    findSidenavMenuBtn, findSidenavAnchor, dispatchHoverReveal, isSidenavOpen, locateSidenavTarget,
    probeTrustedButton,
    syncRevealCss, createPhaseTracker, mount
  };
})();
