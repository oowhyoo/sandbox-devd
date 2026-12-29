(() => {
  'use strict';
  if (window.top !== window) return;

  const core = window.__GeminiReflexCore;
  if (!core) return;

  if (window.__GAA_INSTANCE__ && typeof window.__GAA_INSTANCE__.destroy === 'function') {
    try { window.__GAA_INSTANCE__.destroy(); } catch (_) {}
  }

  const LAYOUT_CSS = 'chat-window, conversation-container, remy-confirmation-card-v2, model-response:has(remy-confirmation-card-v2), model-response:nth-last-of-type(-n+3), user-query:nth-last-of-type(-n+3) { content-visibility: visible !important; }';
  const SERVER_PERF_STYLE_ID = 'gaa-server-perf-css';
  const SERVER_PERF_CSS = [
    '*, *::before, *::after { animation-duration: 0.001s !important; animation-delay: 0s !important; animation-iteration-count: 1 !important; transition-duration: 0.001s !important; transition-delay: 0s !important; scroll-behavior: auto !important; }',
    'model-response:not(:has(remy-confirmation-card-v2)):not(:nth-last-of-type(-n+2)), user-query:not(:nth-last-of-type(-n+2)) { content-visibility: auto !important; contain-intrinsic-size: auto 120px !important; }'
  ].join('\n');
  const STATE_SEL = 'bard-sidenav, side-navigation-content, mat-sidenav, conversations-list, gem-icon-button.send-button, input-container, .response-container-header-processing-state, a[href*="/app/"]';
  const TASK_DOM_SEL = 'remy-plan-pill, remy-confirmation-card-v2, remy-goal-status-footer, spark-thinking-steps, spark-waiting-for-user-banner';
  const SOFT_SYNC_COOLDOWN_MS = 35000;
  const SIDENAV_INIT_GRACE_MS = 12000;
  const DEFAULT_SETTINGS = {
    enabled: true, delayMs: 200, onlyCommandCards: false, useTrustedFallback: true,
    preventDiscard: true, notifyOnComplete: true, notifyMinSec: 3
  };

  let settings = { ...DEFAULT_SETTINGS };
  let serverState = { active: false, mode: 'guard', stopReason: null, passiveGuard: false };
  const scriptInitTs = Date.now();
  let lastApprovedTs = 0, lastSoftSyncTs = 0, lastSidenavFixTs = 0, sidenavFailCount = 0, sidenavBackoffUntilTs = 0;
  let sidenavGraceTimer = null;
  let lastChatMutTs = Date.now(), lastStatePushTs = 0;
  let stateTimer = null, phaseTickTimer = null, desktopReportTimer = null;
  let lastDesktopSig = '';
  let instanceDestroyed = false;
  const timers = new Set();
  const diagCooldowns = new Map();
  const APPROVED_SIGS_KEY = 'gaa_approved_card_sigs';
  const approvedCardSigs = new Set();
  try {
    const raw = JSON.parse(sessionStorage.getItem(APPROVED_SIGS_KEY) || '[]');
    if (Array.isArray(raw)) raw.slice(-200).forEach((s) => { if (typeof s === 'string' && s) approvedCardSigs.add(s); });
  } catch (_) {}

  function cardSigKey(snippet) {
    const norm = String(snippet || '').replace(/\s+/g, ' ').trim().slice(0, 48).toLowerCase();
    return norm ? `${location.pathname}:${norm}` : '';
  }

  function rememberApprovedCard(snippet) {
    const key = cardSigKey(snippet);
    if (!key) return;
    approvedCardSigs.add(key);
    while (approvedCardSigs.size > 200) approvedCardSigs.delete(approvedCardSigs.values().next().value);
    try { sessionStorage.setItem(APPROVED_SIGS_KEY, JSON.stringify([...approvedCardSigs])); } catch (_) {}
  }

  function sendServerDiag(kind, severity, fields, cooldownKey = '', cooldownMs = 0) {
    if (!serverState.active || !chrome.runtime?.id) return;
    if (cooldownKey && cooldownMs > 0) {
      const now = Date.now();
      const prev = diagCooldowns.get(cooldownKey) || 0;
      if (now - prev < cooldownMs) return;
      diagCooldowns.set(cooldownKey, now);
    }
    chrome.runtime.sendMessage({ type: 'GAUTO_DIAG', kind, severity, fields }).catch(() => {});
  }

  function addTimer(fn, ms) {
    if (instanceDestroyed) return null;
    const id = setTimeout(() => { timers.delete(id); if (!instanceDestroyed) fn(); }, ms);
    timers.add(id);
    return id;
  }

  function isTabCaptchaChallenged() {
    return /\/sorry\b|recaptcha/i.test(location.href || '');
  }

  function isGuardEnabled() {
    if (isTabCaptchaChallenged()) return false;
    if (!serverState.active) return Boolean(settings.enabled);
    if (serverState.mode === 'guard') return true;
    return serverState.mode === 'standby' && serverState.stopReason === 'captcha_challenge';
  }

  function isPassiveGuardActive() {
    return !serverState.active || Boolean(serverState.passiveGuard);
  }

  function emitAttention(reason, snippet) {
    if (serverState.active) return;
    window.dispatchEvent(new CustomEvent('gaa:attention', { detail: { reason, snippet: (snippet || '').slice(0, 120) } }));
  }

  function emitApproved() {
    lastApprovedTs = Date.now();
    phaseTracker.noteApproved();
    if (!serverState.active) {
      window.dispatchEvent(new CustomEvent('gaa:approved', { detail: { ts: lastApprovedTs } }));
    }
    scheduleStateSync(50);
  }

  function hasAuthenticatedShell() {
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const hasAuthedUi = Boolean(document.querySelector('a[href*="SignOutOptions"], conversations-list a[href*="/app/"]'));
    return Boolean(document.querySelector('chat-app, bard-sidenav-container, bard-sidenav, conversations-list, rich-textarea')) && (!signInLink || hasAuthedUi);
  }

  const HUB_PATH_RE = /^\/app$/;
  const CHAT_PATH_RE = /^\/app\/([a-zA-Z0-9_-]{4,})$/;

  function extractSignedInAccount() {
    const el = document.querySelector('a[href*="SignOutOptions"][aria-label]')
      || document.querySelector('button[aria-label][data-test-id*="account"]')
      || document.querySelector('bard-sidenav [data-test-id*="account"]')
      || document.querySelector('side-navigation-content [data-test-id*="profile"]');
    if (!el) return null;
    const raw = (el.getAttribute('aria-label') || el.textContent || '').replace(/\s+/g, ' ').trim();
    if (!raw) return null;
    const noEmail = raw
      .replace(/\s*\([^)]*@[^)]*\)\s*/g, ' ')
      .replace(/\S+@\S+\.\S+/g, ' ')
      .trim();
    const sep = noEmail.match(/[:：]/);
    const after = sep ? noEmail.slice(sep.index + 1).trim() : noEmail;
    const label = (after || noEmail).replace(/\s+/g, ' ').trim().slice(0, 60);
    return label || null;
  }

  function syncSidenavBackoff(st) {
    if (!st || typeof st !== 'object') return;
    const fc = Number(st.failCount || 0);
    const until = Number(st.backoffUntilTs || 0);
    if (fc === 0 && until === 0) {
      sidenavFailCount = 0;
      sidenavBackoffUntilTs = 0;
      return;
    }
    if (fc > sidenavFailCount) sidenavFailCount = fc;
    if (until > sidenavBackoffUntilTs) sidenavBackoffUntilTs = until;
  }

  function noteSidenavExpandResult(res) {
    if (res?.ok) { sidenavFailCount = 0; sidenavBackoffUntilTs = 0; return; }
    if (res && typeof res.backoffUntilTs === 'number' && res.backoffUntilTs > 0) {
      syncSidenavBackoff(res);
      return;
    }
    sidenavFailCount += 1;
    const waitMs = res?.reason === 'not_hub_or_history_tab'
      ? 600000
      : Math.min(480000, 30000 * (2 ** Math.min(sidenavFailCount - 1, 4)));
    sidenavBackoffUntilTs = Date.now() + waitMs;
  }

  function healSidenavIfNeeded() {
    if (serverState.active && !serverState.passiveGuard) return;
    const now = Date.now();
    if (core.isSidenavOpen()) { sidenavFailCount = 0; sidenavBackoffUntilTs = 0; }
    if (!isGuardEnabled() || now < sidenavBackoffUntilTs || (now - lastSidenavFixTs <= 30000)) return;
    const normPath = (location.pathname || '').replace(/\/+$/, '');
    const isAppRoute = HUB_PATH_RE.test(normPath) || CHAT_PATH_RE.test(normPath);
    if (isAppRoute && hasAuthenticatedShell() && !core.isSidenavOpen()) {
      const graceLeft = SIDENAV_INIT_GRACE_MS - (now - scriptInitTs);
      if (graceLeft > 0) {
        if (!sidenavGraceTimer) {
          sidenavGraceTimer = addTimer(() => { sidenavGraceTimer = null; pushStateNow(); }, graceLeft + 250);
        }
        return;
      }
      const header = core.findSidenavAnchor();
      core.dispatchHoverReveal(header);
      const btn = core.findSidenavMenuBtn();
      if (btn) {
        lastSidenavFixTs = now;
        try { btn.click(); } catch (_) {}
        addTimer(() => {
          if (serverState.active && !core.isSidenavOpen()) {
            chrome.runtime.sendMessage({ type: 'GAUTO_TRUSTED_EXPAND_SIDENAV' })
              .then((res) => { noteSidenavExpandResult(res); if (!instanceDestroyed) addTimer(pushStateNow, 220); })
              .catch(() => noteSidenavExpandResult(null));
          } else {
            sidenavFailCount = 0; sidenavBackoffUntilTs = 0;
            pushStateNow();
          }
        }, 240);
      } else if (serverState.active && header) {
        lastSidenavFixTs = now;
        chrome.runtime.sendMessage({ type: 'GAUTO_TRUSTED_EXPAND_SIDENAV' })
          .then((res) => { noteSidenavExpandResult(res); if (!instanceDestroyed) addTimer(pushStateNow, 220); })
          .catch(() => noteSidenavExpandResult(null));
      }
    }
    const errLink = document.querySelector('[data-test-id="sidenav-error-action-link"]');
    if (errLink && !/(accounts\.google\.com|\/signin)/i.test(errLink.getAttribute('href') || '')) {
      lastSidenavFixTs = now;
      try { errLink.click(); } catch (_) {}
      addTimer(pushStateNow, 300);
    }
  }

  function collectSidebarLinks() {
    const links = [], seen = new Set();
    document.querySelectorAll('a[href*="/app/"]').forEach((a) => {
      if (a.closest('conversation-action-menu, top-bar-actions, message-actions, model-response, user-query')) return;
      try {
        const u = new URL(a.href, location.origin);
        if (u.origin !== location.origin || !CHAT_PATH_RE.test(u.pathname) || seen.has(u.href)) return;
        seen.add(u.href);
        const label = (a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
        const low = label.toLowerCase();
        if (low.startsWith('[sub:') || low.startsWith('[sub ') || low.startsWith('[swarm]')) return;
        const row = a.closest('gem-nav-list-item') || a.parentElement;
        const rawIcons = row ? Array.from(row.querySelectorAll('mat-icon')).map((i) => (
          i.getAttribute('fonticon') || i.getAttribute('data-mat-icon-name') || i.textContent || ''
        ).trim()).filter(Boolean) : [];
        const icons = Array.from(new Set(rawIcons));
        const priority = icons.includes('flag') ? 2 : (icons.includes('progress_activity') ? 1 : 0);
        links.push({ url: u.href, path: u.pathname, label, rank: links.length + 1, icons, priority });
      } catch (_) {}
    });
    return links.sort((x, y) => y.priority - x.priority).slice(0, 20);
  }

  function softSyncChat(expectedPath, force = false) {
    const now = Date.now(), curPath = location.pathname || '';
    if (!isGuardEnabled() || (!force && !document.hidden)) return { ok: false, reason: 'foreground_or_disabled' };
    if (!CHAT_PATH_RE.test(curPath)) return { ok: false, reason: 'not_chat_route' };
    if (expectedPath && expectedPath !== curPath) return { ok: false, reason: 'path_mismatch' };
    if (!force && (core.hasPendingElement() || core.hasThinkingIndicator())) return { ok: false, reason: 'already_active' };
    if (!force && (now - lastApprovedTs < SOFT_SYNC_COOLDOWN_MS || now - lastSoftSyncTs < SOFT_SYNC_COOLDOWN_MS)) {
      return { ok: false, reason: 'cooldown' };
    }
    healSidenavIfNeeded();
    const home = document.querySelector('a[href="/app"]')
      || document.querySelector('[data-test-id="new-chat-button"] a')
      || document.querySelector('[data-test-id="new-chat-button"]');
    const target = document.querySelector(`a[href="${curPath}"], a[href$="${curPath}"]`);
    if (!home || !target) return { ok: false, reason: 'nav_anchors_missing' };
    lastSoftSyncTs = now;
    core.dispatchSyntheticClick(home);
    addTimer(() => {
      const link = document.querySelector(`a[href="${curPath}"], a[href$="${curPath}"]`) || target;
      core.dispatchSyntheticClick(link);
      addTimer(() => { reflex.scanNow(); pushStateNow(); }, 500);
    }, 280);
    return { ok: true, path: curPath };
  }

  const phaseTracker = core.createPhaseTracker({
    settleMs: 4000, approveCooldownMs: 10000, responseQuietMs: 3500,
    onPhaseChange: () => scheduleStateSync(40),
    onComplete: () => scheduleStateSync(20)
  });

  function armPhaseTick(phase) {
    if (phase === 'RUNNING' || phase === 'SETTLING') {
      if (!phaseTickTimer) phaseTickTimer = setTimeout(() => { phaseTickTimer = null; pushStateNow(); }, 900);
    } else if (phaseTickTimer) {
      clearTimeout(phaseTickTimer); phaseTickTimer = null;
    }
  }

  function buildSnapshot() {
    const curHref = location.href || '', title = document.title || '';
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const hasAuthedUi = Boolean(document.querySelector('a[href*="SignOutOptions"], conversations-list a[href*="/app/"]'));
    const hasAppShell = Boolean(document.querySelector('chat-app, bard-sidenav-container, conversations-list, rich-textarea')) && (!signInLink || hasAuthedUi);
    const authRequired = Boolean(signInLink && !hasAuthedUi);
    const captchaChallenge = /\/sorry\b|recaptcha/i.test(curHref);
    const responses = document.querySelectorAll('model-response');
    const lastResp = responses.length ? responses[responses.length - 1] : null;
    const { anyPending } = core.findConfirmCandidates({ attrPrefix: 'gaa', cooldownMs: serverState.active ? 5000 : 15000, includeSkips: false });
    const act = core.classifyDomActivity(anyPending);
    const pt = phaseTracker.tick();
    armPhaseTick(pt.phase);
    const leaseCtl = window.__gautoLeaseCtl;
    const ts = leaseCtl ? leaseCtl.getTurnState() : { turnSeq: 0, baselineRespCount: 0 };
    return {
      url: curHref, title, authRequired, hasAppShell, captchaChallenge,
      signedInAccount: authRequired ? null : extractSignedInAccount(),
      isTaskChat: Boolean(document.querySelector(TASK_DOM_SEL)),
      enabled: reflex.getState().enabled, loopPaused: reflex.getState().loopPaused,
      domState: act.domState, isGenerating: act.hasStopButton || act.hasThinking,
      anyPendingCard: act.hasPendingCard, phase: pt.phase,
      turnSeq: ts.turnSeq, baselineRespCount: ts.baselineRespCount,
      respCount: responses.length, respLen: lastResp ? (lastResp.textContent || '').length : 0,
      latestResponse: leaseCtl ? leaseCtl.extractLatestResponse(65536) : '',
      lastMutTs: lastChatMutTs, sidenavOpen: core.isSidenavOpen(),
      sidebarLinks: isPassiveGuardActive() ? collectSidebarLinks() : []
    };
  }

  function maybeDismissBenignModal() {
    if (!isGuardEnabled() || isTabCaptchaChallenged() || typeof core.dismissBenignInfoModal !== 'function') return;
    const signInLink = document.querySelector('a[href*="accounts.google.com/ServiceLogin"]');
    const hasAuthedUi = Boolean(document.querySelector('a[href*="SignOutOptions"], conversations-list a[href*="/app/"]'));
    if (signInLink && !hasAuthedUi) return;
    const res = core.dismissBenignInfoModal({ cooldownMs: 10000 });
    if (res?.dismissed) {
      sendServerDiag('modal_dismissed', 'info', {
        url: location.href, title: document.title, button: res.label || '', snippet: (res.snippet || '').slice(0, 120)
      }, `modal:${location.pathname}`, 10000);
    }
  }

  function pushStateNow() {
    stateTimer = null;
    if (!chrome.runtime?.id || document.readyState === 'loading') return;
    lastStatePushTs = Date.now();
    maybeDismissBenignModal();
    healSidenavIfNeeded();
    const snap = buildSnapshot();
    if (serverState.active) {
      chrome.runtime.sendMessage({ type: 'GAUTO_STATE_REPORT', report: snap })
        .then((res) => { if (!instanceDestroyed && res?.sidenavBackoff) syncSidenavBackoff(res.sidenavBackoff); })
        .catch(() => {});
    }
  }

  function pushDesktopActivityNow() {
    desktopReportTimer = null;
    if (serverState.active || !chrome.runtime?.id || document.readyState === 'loading') return;
    const generating = core.hasComposerStopButton();
    const pending = core.hasPendingElement();
    const url = location.href || '';
    const sig = `${generating ? 1 : 0}:${pending ? 1 : 0}:${url}`;
    if (sig === lastDesktopSig) return;
    lastDesktopSig = sig;
    chrome.runtime.sendMessage({ type: 'GAA_DESKTOP_ACTIVITY', generating, pending, url }).catch(() => {});
  }

  function scheduleDesktopActivity(delayMs = 80) {
    if (serverState.active || desktopReportTimer || document.readyState === 'loading') return;
    desktopReportTimer = setTimeout(pushDesktopActivityNow, delayMs);
  }

  function scheduleStateSync(delayMs = 220) {
    if (!serverState.active || stateTimer || document.readyState === 'loading') return;
    stateTimer = setTimeout(pushStateNow, delayMs);
  }

  const reflex = core.mount({
    namespace: 'gaa', styleId: 'gaa-pending-reveal-css', extraCss: LAYOUT_CSS,
    enabled: true, onlyCommandCards: false, delayMs: 0, verifyDelayMs: 180,
    cooldownMs: 5000, scanDebounceMs: 12, clickAll: true, stateSelector: STATE_SEL,
    isHostStale: () => !chrome.runtime?.id,
    onApproved(ev) {
      rememberApprovedCard(ev.snippet);
      emitApproved();
      chrome.runtime.sendMessage({
        type: 'GAA_RECORD_CLICK', mode: serverState.active ? 'DOM-Instant' : 'DOM',
        buttonText: ev.label, snippet: ev.snippet, latencyMs: ev.latencyMs,
        pageTitle: document.title, url: location.href
      }).catch(() => {});
    },
    onNeedTrustedClick(ev) {
      const clearApproving = () => {
        ev.el.removeAttribute('data-gaa-approving');
        const c = ev.el.closest && ev.el.closest('remy-confirmation-card-v2');
        if (c) c.removeAttribute('data-gaa-approving');
      };
      if (reflex.isButtonCleared(ev.pid)) { clearApproving(); rememberApprovedCard(ev.snippet); reflex.markApproved(ev.el); emitApproved(); return; }
      if (!serverState.active && !settings.useTrustedFallback) {
        clearApproving(); ev.el.setAttribute('data-gaa-exhausted', '1');
        emitAttention('自动点击未生效，需要人工确认', ev.snippet);
        return;
      }
      const pt = reflex.prepareTrustedClick(ev.pid, 2);
      if (!pt) { if (reflex.isButtonCleared(ev.pid)) { clearApproving(); rememberApprovedCard(ev.snippet); reflex.markApproved(ev.el); emitApproved(); } return; }
      chrome.runtime.sendMessage(
        { type: 'GAA_TRUSTED_CLICK', pid: ev.pid, buttonText: ev.label, snippet: ev.snippet, detectedEpochMs: ev.detectedEpochMs },
        (res) => {
          void chrome.runtime.lastError;
          if (res?.ok || reflex.isButtonCleared(ev.pid)) { clearApproving(); rememberApprovedCard(ev.snippet); reflex.markApproved(ev.el); emitApproved(); }
          else if (pt.tries >= 2) {
            clearApproving(); ev.el.setAttribute('data-gaa-exhausted', '1');
            if (serverState.active) {
              sendServerDiag('card_click_exhausted', 'error', {
                url: location.href, title: document.title, button: ev.label || '',
                reason: String(res?.reason || 'cdp_failed'), snippet: (ev.snippet || '').slice(0, 160),
                attachSnapshot: true
              });
            } else {
              emitAttention('CDP 兜底点击失败，需要人工确认', ev.snippet);
            }
          }
        }
      );
    },
    onCardSkipped(ev) {
      if (ev.reason === 'button_not_visible' && ev.rescanPending) return;
      const sigKey = cardSigKey(ev.snippet);
      if (ev.reason === 'button_disabled' && sigKey && approvedCardSigs.has(sigKey)) return;
      const cardSig = (ev.snippet || '').slice(0, 48);
      sendServerDiag('card_skipped', 'warn', {
        url: location.href, title: document.title, reason: ev.reason || 'unknown',
        button: ev.label || '', snippet: (ev.snippet || '').slice(0, 160)
      }, `skip:${location.pathname}:${ev.reason}:${cardSig}`, 30000);
    },
    onFuseTripped(ev) {
      if (serverState.active) chrome.runtime.sendMessage({ type: 'GAUTO_FUSE_TRIPPED', url: location.href, title: document.title }).catch(() => {});
      else emitAttention('自动审批触发 1 分钟熔断保护', ev.snippet);
    },
    onRouteChange() { lastChatMutTs = Date.now(); scheduleStateSync(60); pushDesktopActivityNow(); },
    onDomActivity({ cardHit, stateHit, respMutated }) {
      if (!serverState.active && (cardHit || stateHit || respMutated)) scheduleDesktopActivity(60);
      if (respMutated) { lastChatMutTs = Date.now(); scheduleStateSync(140); }
      else if (stateHit || (Date.now() - lastStatePushTs > 5000)) scheduleStateSync(220);
    }
  });

  function syncServerPerfMode() {
    const root = document.documentElement;
    if (!root) return;
    const enable = Boolean(serverState.active) && !isTabCaptchaChallenged();
    if (enable) {
      root.dataset.gautoLowPower = '1';
      if (!document.getElementById(SERVER_PERF_STYLE_ID)) {
        const st = document.createElement('style');
        st.id = SERVER_PERF_STYLE_ID;
        st.textContent = SERVER_PERF_CSS;
        (document.head || root).appendChild(st);
      }
    } else {
      delete root.dataset.gautoLowPower;
      document.getElementById(SERVER_PERF_STYLE_ID)?.remove();
    }
  }

  function syncReflexConfig() {
    const en = isGuardEnabled();
    reflex.setConfig({
      enabled: en,
      onlyCommandCards: serverState.active ? false : Boolean(settings.onlyCommandCards),
      delayMs: serverState.active ? 0 : settings.delayMs
    });
    syncServerPerfMode();
    if (serverState.active) pushStateNow();
    else pushDesktopActivityNow();
  }

  chrome.storage.local.get({ settings: DEFAULT_SETTINGS, gaaServerState: { active: false, mode: 'guard', stopReason: null, passiveGuard: false } }, (res) => {
    settings = { ...DEFAULT_SETTINGS, ...(res?.settings || {}) };
    serverState = { active: false, mode: 'guard', stopReason: null, passiveGuard: false, ...(res?.gaaServerState || {}) };
    syncReflexConfig();
  });

  const onStorage = (changes, area) => {
    if (area !== 'local') return;
    if (changes.settings) settings = { ...DEFAULT_SETTINGS, ...(changes.settings.newValue || {}) };
    if (changes.gaaServerState) serverState = { active: false, mode: 'guard', stopReason: null, passiveGuard: false, ...(changes.gaaServerState.newValue || {}) };
    if (changes.settings || changes.gaaServerState) syncReflexConfig();
  };
  chrome.storage.onChanged.addListener(onStorage);

  function scanNow() {
    maybeDismissBenignModal();
    const res = reflex.scanNow();
    const flaggedPaths = isPassiveGuardActive() ? collectSidebarLinks().filter((l) => l.priority >= 2).map((l) => l.path) : [];
    if (!res.anyPending && document.hidden && flaggedPaths.includes(location.pathname)) softSyncChat(location.pathname);
    if (serverState.active) pushStateNow();
    return { scannedCards: res.anyPending ? Math.max(1, res.triggered) : 0, triggered: res.triggered, flaggedPaths };
  }

  function parseUsageCard(li) {
    if (!li) return null;
    const strongs = Array.from(li.querySelectorAll('strong')).map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
    const pctRaw = strongs.find((s) => /\d{1,3}\s*%/.test(s)) || (li.innerText || '');
    const pctM = /(\d{1,3})\s*%/.exec(pctRaw);
    if (!pctM) return null;
    const pct = Math.max(0, Math.min(100, Number(pctM[1])));
    const label = strongs.find((s) => !/\d{1,3}\s*%/.test(s)) || '';
    const resetSpan = Array.from(li.querySelectorAll('span')).find((sp) => {
      if (sp.children.length > 0 || sp.closest('button')) return false;
      const t = (sp.textContent || '').replace(/\s+/g, ' ').trim();
      return t.length >= 4 && !/\d{1,3}\s*%/.test(t) && t !== label;
    });
    const resetText = resetSpan ? (resetSpan.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80) : '';
    return { label: label.slice(0, 60), pct, reset_text: resetText };
  }

  function extractUsagePage() {
    const path = (location.pathname || '').replace(/\/+$/, '');
    if (path !== '/usage') return { ok: false, ready: false, reason: 'not_usage_page' };
    const root = document.querySelector('declared-route-island-page');
    if (!root) return { ok: true, ready: false, usage: null };
    const planEl = root.querySelector('header span > span');
    const plan = planEl ? (planEl.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 32) : '';
    const cards = Array.from(root.querySelectorAll('section ul > li')).map(parseUsageCard).filter(Boolean);
    if (cards.length === 0) return { ok: true, ready: false, usage: null };
    const cur = cards[0];
    const wk = cards[1] || null;
    return {
      ok: true,
      ready: true,
      usage: {
        plan,
        current_pct: cur.pct,
        current_reset: cur.reset_text,
        current_label: cur.label,
        weekly_pct: wk ? wk.pct : null,
        weekly_reset: wk ? wk.reset_text : '',
        weekly_label: wk ? wk.label : ''
      }
    };
  }

  const onMessage = (msg, _sender, sendResponse) => {
    if (msg?.type === 'GAUTO_EXTRACT_USAGE') {
      sendResponse(extractUsagePage());
      return false;
    }
    const ctl = window.__gautoLeaseCtl;
    if (msg?.type === 'GAUTO_LOCATE_SIDENAV_TARGET') {
      sendResponse(core.locateSidenavTarget(msg.phase || 'hover'));
      return false;
    }
    if (msg?.type === 'GAA_TRUSTED_BTN_PROBE') {
      sendResponse(core.probeTrustedButton(msg.pid || '', msg.phase || 'prep', 'gaa'));
      return false;
    }
    if (msg?.type === 'GAA_SCAN' || msg?.type === 'GAUTO_PUSH_NOW') {
      sendResponse({ ok: true, ...scanNow(), report: buildSnapshot() });
      return false;
    }
    if (msg?.type === 'GAA_SOFT_SYNC_IF_NEEDED') {
      sendResponse(softSyncChat(msg.path || '', Boolean(msg.force)));
      return false;
    }
    if (msg?.type === 'GAA_CHECK_ACTIVE') {
      const act = core.classifyDomActivity();
      sendResponse({ ok: true, generating: act.hasStopButton, pending: act.hasPendingCard, thinking: act.hasThinking, url: location.href });
      return false;
    }
    if (msg?.type === 'GAA_INSPECT_DOM' || msg?.type === 'LEASE_GET_SNAPSHOT') {
      sendResponse({ ok: true, report: buildSnapshot() });
      return false;
    }
    if (!ctl) return false;
    const asyncMap = {
      LEASE_WAIT_COMPOSER: () => ctl.waitComposer(Boolean(msg.requireTaskToggle), msg.timeoutMs || 12000),
      LEASE_PREPARE_UPLOAD: () => ctl.prepareUpload(),
      LEASE_WAIT_ATTACHMENTS: () => ctl.waitAttachmentsReady(msg.expectedCount || 0, msg.baselineCount || 0, msg.timeoutMs || 30000),
      LEASE_READ_BASELINE_MODE: () => ctl.readBaselineMode(),
      LEASE_RESTORE_MODE: () => ctl.selectModeId(msg.modeId, true),
      LEASE_ACTUATE_TURN: () => ctl.actuateTurn(msg.spec || {}, { resetPhase: () => phaseTracker.reset(), scheduleSync: scheduleStateSync }),
      LEASE_STOP: async () => ctl.stopGeneration(),
      LEASE_SYNC_TURN: async () => ctl.syncTurnSeq(msg.turnSeq, msg.baselineRespCount),
      LEASE_RENAME_CHAT: () => ctl.renameChat(msg.chatPath, msg.newTitle)
    };
    const fn = asyncMap[msg?.type];
    if (!fn) return false;
    fn().then(sendResponse).catch((err) => sendResponse({ ok: false, code: String(err?.message || err) }));
    return true;
  };
  chrome.runtime.onMessage.addListener(onMessage);

  const onWindowError = (ev) => {
    const msg = String(ev?.message || ev?.reason?.message || ev?.reason || 'unknown_error').slice(0, 160);
    sendServerDiag('ext_runtime_error', 'error', { source: 'content', url: location.href, message: msg }, `err:${msg}`, 10000);
  };
  window.addEventListener('error', onWindowError);
  window.addEventListener('unhandledrejection', onWindowError);

  window.__GAA_INSTANCE__ = {
    scan: scanNow, inspect: buildSnapshot, softSyncIfNeeded: softSyncChat,
    destroy() {
      instanceDestroyed = true;
      reflex.destroy();
      try { delete document.documentElement?.dataset?.gautoLowPower; document.getElementById(SERVER_PERF_STYLE_ID)?.remove(); } catch (_) {}
      if (stateTimer) clearTimeout(stateTimer);
      if (phaseTickTimer) clearTimeout(phaseTickTimer);
      if (desktopReportTimer) clearTimeout(desktopReportTimer);
      timers.forEach((id) => clearTimeout(id)); timers.clear();
      try { window.removeEventListener('error', onWindowError); } catch (_) {}
      try { window.removeEventListener('unhandledrejection', onWindowError); } catch (_) {}
      try { chrome.storage.onChanged.removeListener(onStorage); } catch (_) {}
      try { chrome.runtime.onMessage.removeListener(onMessage); } catch (_) {}
    }
  };
})();
