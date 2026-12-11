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

  const STATE_SEL = 'bard-sidenav, side-navigation-content, mat-sidenav, conversations-list, gem-icon-button.send-button, input-container, .response-container-header-processing-state, a[href*="/app/"]';
  const TASK_DOM_SEL = 'remy-plan-pill, remy-confirmation-card-v2, remy-goal-status-footer, spark-thinking-steps, spark-waiting-for-user-banner';
  const LAYOUT_CSS = 'chat-window, conversation-container, model-response, user-query, remy-confirmation-card-v2 { content-visibility: visible !important; }';

  let stateTimer = null;
  let phaseTickTimer = null;
  let lastStatePushTs = 0;
  let lastSidenavFixTs = 0;
  let lastChatMutTs = Date.now();
  const timers = new Set();

  function addTimer(fn, ms) {
    const id = setTimeout(() => { timers.delete(id); fn(); }, ms);
    timers.add(id);
    return id;
  }

  function extractLatestResponse(limit = 8192) {
    const resps = document.querySelectorAll('model-response');
    if (!resps.length) return '';
    const last = resps[resps.length - 1];
    const body = last.querySelector('.markdown, message-content, .model-response-text') || last;
    const clone = body.cloneNode(true);
    clone.querySelectorAll('model-thoughts, .thoughts-container, remy-confirmation-card-v2, message-actions, thinking-dots-animation, .thinking-dots-animation, mat-icon, button, style, script').forEach((n) => n.remove());
    clone.querySelectorAll('p, div, li, pre, h1, h2, h3, h4, tr, br').forEach((n) => n.after('\n'));
    return (clone.textContent || '').replace(/\r/g, '').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim().slice(0, limit);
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
          const label = (a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
          const low = label.toLowerCase();
          if (low.startsWith('[sub:') || low.startsWith('[sub ') || low.startsWith('[swarm]')) return;
          const row = a.closest('gem-nav-list-item') || a.parentElement;
          const icons = row ? Array.from(row.querySelectorAll('mat-icon')).map((i) => (i.getAttribute('fonticon') || i.getAttribute('data-mat-icon-name') || i.textContent || '').trim()) : [];
          const priority = icons.includes('flag') ? 2 : (icons.includes('progress_activity') ? 1 : 0);
          links.push({ url: u.href, label, priority });
        }
      } catch (_) {}
    });
    return links.sort((x, y) => y.priority - x.priority).slice(0, 20);
  }

  function scheduleStateSync(delayMs = 280) {
    if (stateTimer || document.readyState === 'loading') return;
    stateTimer = setTimeout(pushStateNow, delayMs);
  }

  let reflex = null;
  const phaseTracker = core.createPhaseTracker({
    settleMs: 4000,
    approveCooldownMs: 10000,
    responseQuietMs: 3500,
    onPhaseChange: () => scheduleStateSync(40),
    onComplete: () => scheduleStateSync(20)
  });

  function armPhaseTickIfActive(phase) {
    if (phase === 'RUNNING' || phase === 'SETTLING') {
      if (!phaseTickTimer) {
        phaseTickTimer = setTimeout(() => {
          phaseTickTimer = null;
          pushStateNow();
        }, 1000);
      }
    } else if (phaseTickTimer) {
      clearTimeout(phaseTickTimer);
      phaseTickTimer = null;
    }
  }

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
    const hasAuthedUi = !!document.querySelector('a[href*="SignOutOptions"], conversations-list a[href*="/app/"]');
    const hasAppShell = !!document.querySelector('chat-app, bard-sidenav-container, conversations-list, rich-textarea') && (!signInLink || hasAuthedUi);
    if (signInLink && !hasAuthedUi) {
      pushMsg({ type: 'state', authRequired: true, offDomain: false, url: curHref, title });
      return;
    }
    const st = reflex.getState();
    healSidenavIfNeeded(st.enabled);
    const responses = document.querySelectorAll('model-response');
    const lastResp = responses.length ? responses[responses.length - 1] : null;
    const respLen = lastResp ? (lastResp.textContent || '').length : 0;
    const { anyPending } = core.findConfirmCandidates({ attrPrefix: 'gauto', cooldownMs: 5000 });
    const act = core.classifyDomActivity(anyPending);
    const pt = phaseTracker.tick();
    armPhaseTickIfActive(pt.phase);
    pushMsg({
      type: 'state',
      authRequired: false,
      offDomain: false,
      hasAppShell,
      isTaskChat: !!document.querySelector(TASK_DOM_SEL),
      enabled: st.enabled,
      loopPaused: st.loopPaused,
      url: curHref,
      title,
      domState: act.domState,
      hasThinking: act.hasThinking,
      hasStopButton: act.hasStopButton,
      isGenerating: act.hasStopButton || act.hasThinking,
      phase: pt.phase,
      respCount: responses.length,
      respLen,
      latestResponse: extractLatestResponse(8192),
      chatIdleMs: Math.max(0, Date.now() - lastChatMutTs),
      anyPendingCardVisible: act.hasPendingCard,
      docHidden: document.hidden || !document.hasFocus(),
      sidebarLinks: collectSidebarLinks()
    });
  }

  function mountReflex() {
    const legacy = document.getElementById('gauto-calm-test');
    if (legacy) legacy.remove();
    reflex = core.mount({
      namespace: 'gauto',
      styleId: 'gauto-layout-css',
      extraCss: LAYOUT_CSS,
      enabled: INITIAL_ENABLED,
      delayMs: 0,
      verifyDelayMs: 200,
      cooldownMs: 5000,
      scanDebounceMs: 12,
      stateSelector: STATE_SEL,
      onApproved(ev) {
        phaseTracker.noteApproved();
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
        if (respMutated) {
          lastChatMutTs = Date.now();
          scheduleStateSync(160);
        } else if (stateHit || (Date.now() - lastStatePushTs > 5000)) {
          scheduleStateSync(250);
        }
      }
    });
  }

  const onReady = () => { mountReflex(); reflex.scanNow(); pushStateNow(); };
  const onLoad = () => { if (reflex) reflex.scanNow(); scheduleStateSync(100); };

  window.__gautoCtl = {
    version: SCRIPT_VER,
    destroy() {
      window.removeEventListener('DOMContentLoaded', onReady);
      window.removeEventListener('load', onLoad);
      if (reflex) { reflex.destroy(); reflex = null; }
      if (stateTimer) { clearTimeout(stateTimer); stateTimer = null; }
      if (phaseTickTimer) { clearTimeout(phaseTickTimer); phaseTickTimer = null; }
      timers.forEach((id) => clearTimeout(id));
      timers.clear();
    },
    setConfig(cfg) {
      if (!reflex) return;
      reflex.setConfig(cfg || {});
      const st = reflex.getState();
      if (st.enabled && !st.loopPaused) scheduleStateSync(80);
    },
    scanNow() { if (!reflex) return; reflex.scanNow(); pushStateNow(); },
    noteApproved() { phaseTracker.noteApproved(); scheduleStateSync(60); },
    resetTurnPhase() { phaseTracker.reset(); },
    prepareTrustedClick(pid) {
      if (!reflex) return null;
      const pt = reflex.prepareTrustedClick(pid, 2);
      return pt ? { x: pt.x, y: pt.y } : null;
    },
    isButtonCleared(pid) { return reflex ? reflex.isButtonCleared(pid) : true; },
    softSyncChat(chatPath) {
      const want = chatPath || location.pathname;
      if (!want || !want.startsWith('/app/')) return { ok: false };
      const home = document.querySelector('a[href="/app"], [data-test-id="new-chat-button"] a, [data-test-id="new-chat-button"]');
      const target = document.querySelector(`a[href="${want}"], a[href$="${want}"]`);
      if (!home || !target) return { ok: false };
      core.dispatchSyntheticClick(home);
      addTimer(() => {
        const link = document.querySelector(`a[href="${want}"], a[href$="${want}"]`) || target;
        core.dispatchSyntheticClick(link);
        addTimer(() => { if (reflex) reflex.scanNow(); pushStateNow(); }, 600);
      }, 400);
      return { ok: true };
    },
    ensureTaskMode() {
      const seg = document.querySelector('gem-segmented-button[data-value="40"]');
      const btn = seg ? seg.querySelector('button') : null;
      if (!btn) return { ok: true, present: false };
      if (btn.getAttribute('aria-pressed') !== 'true' && !seg.classList.contains('gem-segmented-button-selected')) {
        core.dispatchSyntheticClick(btn);
      }
      return { ok: btn.getAttribute('aria-pressed') === 'true' || seg.classList.contains('gem-segmented-button-selected'), present: true };
    },
    openModeMenu() {
      const trig = document.querySelector('button[data-test-id="bard-mode-menu-button"]');
      if (!trig) return { ok: false, baselineModeId: '' };
      const menu = document.querySelector('[data-test-id="bard-mode-desktop-gem-menu"]');
      if (!menu || menu.getBoundingClientRect().width === 0) core.dispatchSyntheticClick(trig);
      const cur = document.querySelector('[data-test-id="bard-mode-desktop-gem-menu"] gem-menu-item[aria-checked="true"][data-mode-id]');
      return { ok: true, baselineModeId: cur ? (cur.getAttribute('data-mode-id') || '') : '' };
    },
    selectModeId(modeId) {
      const menu = document.querySelector('[data-test-id="bard-mode-desktop-gem-menu"]');
      const cur = menu ? menu.querySelector('gem-menu-item[aria-checked="true"][data-mode-id]') : null;
      const baselineModeId = cur ? (cur.getAttribute('data-mode-id') || '') : '';
      const item = document.querySelector(`[data-test-id="bard-mode-desktop-gem-menu"] gem-menu-item[data-mode-id="${modeId}"], gem-menu-item[data-mode-id="${modeId}"]`);
      if (!item) return { ok: false, baselineModeId };
      if (item.getAttribute('aria-checked') !== 'true') core.dispatchSyntheticClick(item);
      const trig = document.querySelector('button[data-test-id="bard-mode-menu-button"]');
      if (menu && menu.getBoundingClientRect().width > 0 && trig) trig.click();
      return { ok: true, baselineModeId, selectedModeId: modeId };
    },
    fillComposer(text) {
      const ce = document.querySelector('rich-textarea [contenteditable="true"]');
      if (!ce) return { ok: false, respCount: 0 };
      phaseTracker.reset();
      const respCount = document.querySelectorAll('model-response').length;
      ce.focus();
      try { document.execCommand('selectAll', false, null); document.execCommand('delete', false, null); } catch (_) {}
      if ((ce.textContent || '').trim()) ce.textContent = '';
      let ok = false;
      try { ok = document.execCommand('insertText', false, text); } catch (_) {}
      if (!ok || !(ce.textContent || '').trim()) {
        ce.textContent = text;
        ce.dispatchEvent(new InputEvent('input', { bubbles: true, data: text, inputType: 'insertText' }));
      }
      return { ok: !!(ce.textContent || '').trim(), respCount };
    },
    clickSubmit() {
      const btn = document.querySelector('gem-icon-button.send-button.submit:not(.stop) button:not([disabled]):not([aria-disabled="true"]), [data-test-id="send-button-container"] button:not([disabled]):not([aria-disabled="true"])');
      if (!btn) return { ok: false };
      const r = btn.getBoundingClientRect();
      core.dispatchSyntheticClick(btn);
      scheduleStateSync(60);
      return { ok: true, x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)) };
    },
    stopGeneration() {
      const btn = document.querySelector('gem-icon-button.send-button.stop button:not([disabled]), button.stop-button:not([disabled])');
      if (!btn || btn.closest('model-response, message-actions, user-query, conversations-list')) return { ok: true, stopped: false };
      core.dispatchSyntheticClick(btn);
      scheduleStateSync(60);
      return { ok: true, stopped: true };
    },
    openChatRenameMenu(chatPath) {
      const a = document.querySelector(`a[href="${chatPath}"]`);
      if (!a) return { ok: false, reason: "not_in_sidebar" };
      const cur = (a.innerText || "").trim();
      const item = a.closest("gem-nav-list-item") || a.parentElement;
      const btn = item ? item.querySelector("button") : null;
      if (!btn) return { ok: false, reason: "no_menu_btn", currentTitle: cur };
      btn.click();
      return { ok: true, currentTitle: cur };
    },
    clickRenameMenuItem() {
      const r = document.querySelector("button[data-test-id=\"rename-button\"]");
      if (!r) return { ok: false };
      r.click();
      return { ok: true };
    },
    submitRenameDialog(newTitle) {
      const dlgs = Array.from(document.querySelectorAll("mat-dialog-container, [role=\"dialog\"]"));
      const dlg = dlgs.find(d => d.querySelector("input[type=\"text\"]"));
      if (!dlg) return { ok: false, reason: "no_dialog" };
      const inp = dlg.querySelector("input[type=\"text\"]");
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
      setter.call(inp, newTitle);
      inp.dispatchEvent(new Event("input", { bubbles: true }));
      inp.dispatchEvent(new Event("change", { bubbles: true }));
      const btns = Array.from(dlg.querySelectorAll("button"));
      const confirm = btns.find(b => /^(重命名|Rename|保存|Save)$/i.test((b.innerText || "").trim())) || btns[btns.length - 1];
      if (!confirm || confirm.disabled) return { ok: false, reason: "confirm_disabled" };
      confirm.click();
      return { ok: true };
    },
    getTurnSnapshot() {
      const pt = phaseTracker.tick();
      armPhaseTickIfActive(pt.phase);
      const { anyPending } = core.findConfirmCandidates({ attrPrefix: 'gauto', cooldownMs: 5000 });
      const act = core.classifyDomActivity(anyPending);
      return {
        url: location.href || '',
        title: document.title || '',
        phase: pt.phase,
        domState: act.domState,
        isGenerating: act.hasStopButton || act.hasThinking,
        anyPendingCard: act.hasPendingCard,
        respCount: document.querySelectorAll('model-response').length,
        latestResponse: extractLatestResponse(8192)
      };
    }
  };

  if (document.readyState === 'loading') {
    window.addEventListener('DOMContentLoaded', onReady, { once: true });
    window.addEventListener('load', onLoad, { once: true });
  } else {
    onReady();
  }
})
