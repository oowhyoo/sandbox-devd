(() => {
  'use strict';

  const core = window.__GeminiReflexCore;
  if (!core) return;

  const MY_GEN = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  if (document.documentElement) {
    document.documentElement.dataset.gaaNotifierGen = MY_GEN;
  }

  const DEFAULT_NOTIFY = { notifyOnComplete: true, notifyMinSec: 5 };
  const FALLBACK_FAVICON = 'https://www.gstatic.com/lamda/images/gemini_sparkle_4g_512_lt_f94943af3be039176192d.png';
  const FRAME_MS = 480;
  const TOAST_ID = 'gaa-task-alert-toast';
  const TITLE_FRAMES = {
    completed: ['▶▶ 任务完成 ◀◀', '▷▶ 任务完成 ◀◁', '▷▷ 任务完成 ◁◁', '▶▷ 任务完成 ◁◀'],
    attention: ['▶▶ 需手动确认 ◀◀', '▷▶ 需手动确认 ◀◁', '▷▷ 需手动确认 ◁◁', '▶▷ 需手动确认 ◁◀']
  };

  function makePulseSvg(color, ringR, ringOpacity) {
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="${ringR}" fill="none" stroke="${color}" stroke-width="3" opacity="${ringOpacity}"/><circle cx="16" cy="16" r="8" fill="${color}"/></svg>`;
    return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  }

  const FAVICON_FRAMES = {
    completed: [
      makePulseSvg('#10b981', 10, 0.9), makePulseSvg('#10b981', 13, 0.55),
      makePulseSvg('#10b981', 15, 0.2), makePulseSvg('#34d399', 11, 0.75)
    ],
    attention: [
      makePulseSvg('#f59e0b', 10, 0.95), makePulseSvg('#f59e0b', 13, 0.55),
      makePulseSvg('#f59e0b', 15, 0.2), makePulseSvg('#fbbf24', 11, 0.8)
    ]
  };

  let settings = { ...DEFAULT_NOTIFY };
  let serverMode = false;
  let lastHref = location.href;
  let activeAlert = null;
  let animTimer = null;
  let pollTimer = null;
  let animFrame = 0;
  let savedTitle = null;
  let lastCleanTitle = document.documentElement?.dataset.gaaOrigTitle || 'Google Gemini';
  let injectedFavicon = null;
  let obs = null;

  function isAnimatedTitle(t) {
    return TITLE_FRAMES.completed.includes(t) || TITLE_FRAMES.attention.includes(t);
  }

  function rememberCleanTitle() {
    const cur = (document.title || '').trim();
    if (cur && !isAnimatedTitle(cur)) {
      lastCleanTitle = cur;
      if (document.documentElement) document.documentElement.dataset.gaaOrigTitle = cur;
    }
  }

  function rememberOrigFavicon() {
    if (document.documentElement?.dataset.gaaOrigFavicon) return;
    for (const el of document.querySelectorAll('link[rel*="icon"]')) {
      const href = el.getAttribute('href') || '';
      if (href && !href.startsWith('data:image/svg+xml')) {
        if (document.documentElement) document.documentElement.dataset.gaaOrigFavicon = href;
        return;
      }
    }
  }

  function isStaleInstance() {
    if (!chrome.runtime?.id) return true;
    return document.documentElement?.dataset.gaaNotifierGen !== MY_GEN;
  }

  function teardownStale() {
    clearAlert(false);
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (obs) { obs.disconnect(); obs = null; }
  }

  function applyFaviconFrame(href) {
    rememberOrigFavicon();
    const links = [...document.querySelectorAll('link[rel*="icon"]')];
    if (links.length === 0 && document.head) {
      injectedFavicon = document.createElement('link');
      injectedFavicon.rel = 'icon';
      injectedFavicon.href = href;
      document.head.appendChild(injectedFavicon);
      return;
    }
    for (const el of links) el.setAttribute('href', href);
  }

  function restoreFavicon() {
    if (injectedFavicon) { injectedFavicon.remove(); injectedFavicon = null; }
    const orig = document.documentElement?.dataset.gaaOrigFavicon || FALLBACK_FAVICON;
    for (const el of document.querySelectorAll('link[rel*="icon"]')) {
      if ((el.getAttribute('href') || '').startsWith('data:image/svg+xml')) {
        el.setAttribute('href', orig);
      }
    }
  }

  function removeToast() {
    const old = document.getElementById(TOAST_ID);
    if (old) old.remove();
  }

  function showToast(kind, subtitle) {
    removeToast();
    if (!document.body) return;
    const isWarn = kind === 'attention';
    const accent = isWarn ? '#f59e0b' : '#10b981';
    const box = document.createElement('div');
    box.id = TOAST_ID;
    box.style.cssText = [
      'position:fixed', 'top:16px', 'right:16px', 'z-index:2147483647',
      'display:flex', 'align-items:center', 'gap:10px', 'padding:10px 14px', 'border-radius:10px',
      'background:rgba(15,23,42,0.95)', `border:1.5px solid ${accent}`,
      `box-shadow:0 8px 24px rgba(0,0,0,0.35), 0 0 12px ${accent}55`,
      'color:#f8fafc', 'font:600 13px/1.35 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif',
      'cursor:pointer', 'user-select:none'
    ].join(';');
    const dot = document.createElement('span');
    dot.style.cssText = `width:10px;height:10px;border-radius:50%;background:${accent};flex-shrink:0;box-shadow:0 0 8px ${accent};`;
    const textWrap = document.createElement('div');
    const titleEl = document.createElement('div');
    titleEl.textContent = isWarn ? '▶▶ 需要手动确认 ◀◀' : '▶▶ Gemini 任务已完成 ◀◀';
    const subEl = document.createElement('div');
    subEl.style.cssText = 'font-size:11px;font-weight:400;color:#cbd5e1;margin-top:2px;';
    subEl.textContent = subtitle || '点击任意处关闭提醒';
    textWrap.appendChild(titleEl);
    textWrap.appendChild(subEl);
    box.appendChild(dot);
    box.appendChild(textWrap);
    box.addEventListener('click', () => clearAlert(true));
    document.body.appendChild(box);
  }

  function startAnimation(kind) {
    rememberCleanTitle();
    savedTitle = lastCleanTitle;
    if (animTimer) clearInterval(animTimer);
    animFrame = 0;
    const tick = () => {
      if (isStaleInstance()) { teardownStale(); return; }
      if (!activeAlert) return;
      const tFrames = TITLE_FRAMES[kind] || TITLE_FRAMES.completed;
      const fFrames = FAVICON_FRAMES[kind] || FAVICON_FRAMES.completed;
      document.title = tFrames[animFrame % tFrames.length];
      applyFaviconFrame(fFrames[animFrame % fFrames.length]);
      animFrame++;
    };
    tick();
    animTimer = setInterval(tick, FRAME_MS);
  }

  function clearAlert(notifyBg = true) {
    const hadAlert = !!(activeAlert || animTimer || isAnimatedTitle(document.title));
    activeAlert = null;
    if (animTimer) { clearInterval(animTimer); animTimer = null; }
    if (isAnimatedTitle(document.title)) {
      document.title = savedTitle || lastCleanTitle || 'Google Gemini';
    }
    savedTitle = null;
    restoreFavicon();
    removeToast();
    if (notifyBg && hadAlert && chrome.runtime?.id) {
      chrome.runtime.sendMessage({ type: 'GAA_CLEAR_ALERT' }).catch(() => {});
    }
  }

  function triggerAlert(kind, meta = {}) {
    rememberCleanTitle();
    const startedUnfocused = document.hidden || !document.hasFocus();
    activeAlert = { kind, startedAt: Date.now(), startedUnfocused };
    startAnimation(kind);
    const subtitle = kind === 'attention'
      ? (meta.reason || '自动审批需要人工处理')
      : (meta.durationSec ? `耗时约 ${meta.durationSec} 秒 · 点击关闭` : '点击关闭提醒');
    showToast(kind, subtitle);
    if (chrome.runtime?.id) {
      chrome.runtime.sendMessage({
        type: 'GAA_TASK_ALERT',
        kind,
        pageTitle: lastCleanTitle,
        durationSec: meta.durationSec || 0,
        reason: meta.reason || '',
        snippet: meta.snippet || ''
      }).catch(() => {});
    }
  }

  const tracker = core.createPhaseTracker({
    settleMs: 4000,
    approveCooldownMs: 10000,
    responseQuietMs: 3500,
    onRunStart: () => clearAlert(true),
    onComplete: ({ durationSec }) => {
      const minSec = Math.max(0, Number(settings.notifyMinSec ?? 5));
      if (settings.notifyOnComplete && durationSec >= minSec) {
        triggerAlert('completed', { durationSec });
      }
    }
  });

  function checkRouteReset() {
    if (location.href === lastHref) return;
    if ((window.__gaaSoftSyncUntil || 0) > Date.now()) {
      lastHref = location.href;
      return;
    }
    lastHref = location.href;
    tracker.reset();
    clearAlert(true);
  }

  function tickStateMachine() {
    if (serverMode) return;
    if (isStaleInstance()) { teardownStale(); return; }
    rememberCleanTitle();
    checkRouteReset();
    tracker.tick(Date.now());
  }

  let checkScheduled = false;
  function scheduleCheck() {
    if (checkScheduled) return;
    checkScheduled = true;
    setTimeout(() => { checkScheduled = false; tickStateMachine(); }, 150);
  }

  rememberCleanTitle();
  rememberOrigFavicon();
  restoreFavicon();
  chrome.storage.local.get({ settings: DEFAULT_NOTIFY }, (res) => {
    settings = { ...DEFAULT_NOTIFY, ...(res?.settings || {}) };
    tickStateMachine();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.gaaServerState) { serverMode = Boolean(changes.gaaServerState.newValue?.active); if (serverMode) clearAlert(false); }
    if (area === 'local' && changes.settings) {
      settings = { ...DEFAULT_NOTIFY, ...(changes.settings.newValue || {}) };
      if (!settings.notifyOnComplete) clearAlert(true);
    }
  });

  obs = new MutationObserver(scheduleCheck);
  obs.observe(document.documentElement, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['class', 'hidden', 'aria-busy', 'data-is-loading', 'disabled', 'aria-disabled']
  });
  pollTimer = setInterval(tickStateMachine, 1000);

  window.addEventListener('gaa:approved', () => tracker.noteApproved(Date.now()));
  window.addEventListener('gaa:attention', (ev) => {
    if (!serverMode && settings.notifyOnComplete) triggerAlert('attention', ev?.detail || {});
  });

  const onReturnToTab = () => {
    if (!activeAlert) {
      if (isAnimatedTitle(document.title)) clearAlert(true);
      return;
    }
    if (activeAlert.startedUnfocused && !document.hidden) clearAlert(true);
  };
  document.addEventListener('visibilitychange', onReturnToTab);
  window.addEventListener('focus', onReturnToTab);

  const onUserInteract = () => {
    if (!activeAlert && !isAnimatedTitle(document.title)) return;
    if (activeAlert && Date.now() - activeAlert.startedAt < 600) return;
    clearAlert(true);
  };
  window.addEventListener('pointerdown', onUserInteract, true);
  window.addEventListener('keydown', onUserInteract, true);
  window.addEventListener('wheel', onUserInteract, { capture: true, passive: true });

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === 'GAA_DISMISS_ALERT') {
      clearAlert(false);
      sendResponse({ ok: true });
      return false;
    }
    if (msg?.type === 'GAA_TEST_ALERT') {
      triggerAlert(msg.kind || 'completed', { durationSec: 12, reason: '手动测试提醒效果' });
      sendResponse({ ok: true });
      return false;
    }
    return false;
  });

  window.__GAA_NOTIFIER__ = {
    getStatus: () => ({
      phase: tracker.getPhase(),
      domState: core.classifyDomActivity().domState,
      activeReasons: tracker.getActiveReasons(Date.now()),
      alertActive: !!activeAlert,
      notifyOnComplete: !!settings.notifyOnComplete
    }),
    testAlert: (kind = 'completed') => triggerAlert(kind, { durationSec: 12, reason: '测试提醒' }),
    clearAlert
  };
})();
