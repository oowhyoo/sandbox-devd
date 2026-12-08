(() => {
  'use strict';

  if (window.__GAA_NOTIFIER__) return;

  const DEFAULT_NOTIFY = { notifyOnComplete: true, notifyMinSec: 5 };
  const STOP_BTN_SEL = 'gem-icon-button.send-button.stop button, button.stop-button, button[aria-label*="Stop"], button[aria-label*="停止"]';
  const CARD_BTN_SEL = 'remy-confirmation-card-v2 gem-button:not(.secondary-button) button:not([disabled]):not([aria-disabled="true"])';
  const SETTLE_MS = 2000;
  const FRAME_MS = 480;
  const TOAST_ID = 'gaa-task-alert-toast';

  const TITLE_FRAMES = {
    completed: ['▶▶ 任务完成 ◀◀', '▷▶ 任务完成 ◀◁', '▷▷ 任务完成 ◁◁', '▶▷ 任务完成 ◁◀'],
    attention: ['▶▶ 需手动确认 ◀◀', '▷▶ 需手动确认 ◀◁', '▷▷ 需手动确认 ◁◁', '▶▷ 需手动确认 ◁◀']
  };

  function makePulseSvg(color, ringR, ringOpacity) {
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">` +
      `<circle cx="16" cy="16" r="${ringR}" fill="none" stroke="${color}" stroke-width="3" opacity="${ringOpacity}"/>` +
      `<circle cx="16" cy="16" r="8" fill="${color}"/>` +
      `</svg>`;
    return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  }

  const FAVICON_FRAMES = {
    completed: [
      makePulseSvg('#10b981', 10, 0.9),
      makePulseSvg('#10b981', 13, 0.55),
      makePulseSvg('#10b981', 15, 0.2),
      makePulseSvg('#34d399', 11, 0.75)
    ],
    attention: [
      makePulseSvg('#f59e0b', 10, 0.95),
      makePulseSvg('#f59e0b', 13, 0.55),
      makePulseSvg('#f59e0b', 15, 0.2),
      makePulseSvg('#fbbf24', 11, 0.8)
    ]
  };

  let settings = { ...DEFAULT_NOTIFY };
  let phase = 'IDLE'; // IDLE | RUNNING | SETTLING
  let runStartedAt = 0;
  let settlingAt = 0;
  let lastHref = location.href;

  let activeAlert = null; // { kind, startedAt, startedHidden }
  let animTimer = null;
  let animFrame = 0;
  let savedTitle = null;
  let savedFavicons = null;
  let injectedFavicon = null;

  function isLayoutVisible(el) {
    if (!el || !el.isConnected) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const cs = window.getComputedStyle(cur);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (cur === document.body) break;
      cur = cur.parentElement;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function isGenerating() {
    const btns = document.querySelectorAll(STOP_BTN_SEL);
    for (const b of btns) {
      if (isLayoutVisible(b)) return true;
    }
    return false;
  }

  function hasPendingCard() {
    const btns = document.querySelectorAll(CARD_BTN_SEL);
    for (const b of btns) {
      if (isLayoutVisible(b)) return true;
    }
    return false;
  }

  function isAnimatedTitle(t) {
    return TITLE_FRAMES.completed.includes(t) || TITLE_FRAMES.attention.includes(t);
  }

  function applyFaviconFrame(href) {
    const links = [...document.querySelectorAll('link[rel*="icon"]')];
    if (!savedFavicons) {
      savedFavicons = links.map((el) => ({ el, href: el.getAttribute('href') }));
    }
    if (links.length === 0 && document.head) {
      injectedFavicon = document.createElement('link');
      injectedFavicon.rel = 'icon';
      injectedFavicon.href = href;
      document.head.appendChild(injectedFavicon);
      return;
    }
    for (const el of links) {
      el.setAttribute('href', href);
    }
  }

  function restoreFavicon() {
    if (injectedFavicon) {
      injectedFavicon.remove();
      injectedFavicon = null;
    }
    if (savedFavicons) {
      for (const item of savedFavicons) {
        if (item.el && item.el.isConnected) {
          if (item.href === null) item.el.removeAttribute('href');
          else item.el.setAttribute('href', item.href);
        }
      }
      savedFavicons = null;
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
      'display:flex', 'align-items:center', 'gap:10px',
      'padding:10px 14px', 'border-radius:10px',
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
    if (!isAnimatedTitle(document.title)) {
      savedTitle = document.title;
    }
    if (animTimer) clearInterval(animTimer);
    animFrame = 0;

    const tick = () => {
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
    if (!activeAlert && !animTimer) return;
    activeAlert = null;
    if (animTimer) {
      clearInterval(animTimer);
      animTimer = null;
    }
    if (savedTitle !== null && isAnimatedTitle(document.title)) {
      document.title = savedTitle;
    }
    savedTitle = null;
    restoreFavicon();
    removeToast();
    if (notifyBg) {
      chrome.runtime.sendMessage({ type: 'GAA_CLEAR_ALERT' }).catch(() => {});
    }
  }

  function triggerAlert(kind, meta = {}) {
    const cleanTitle = isAnimatedTitle(document.title) ? (savedTitle || 'Gemini') : document.title;
    activeAlert = { kind, startedAt: Date.now(), startedHidden: document.hidden };
    startAnimation(kind);

    const subtitle = kind === 'attention'
      ? (meta.reason || '自动审批需要人工处理')
      : (meta.durationSec ? `耗时约 ${meta.durationSec} 秒 · 点击关闭` : '点击关闭提醒');
    showToast(kind, subtitle);

    chrome.runtime.sendMessage({
      type: 'GAA_TASK_ALERT',
      kind,
      pageTitle: cleanTitle,
      durationSec: meta.durationSec || 0,
      reason: meta.reason || '',
      snippet: meta.snippet || ''
    }).catch(() => {});
  }

  function checkRouteReset() {
    if (location.href === lastHref) return;
    lastHref = location.href;
    phase = 'IDLE';
    runStartedAt = 0;
    settlingAt = 0;
    clearAlert(true);
  }

  function tickStateMachine() {
    checkRouteReset();
    const generating = isGenerating();
    const now = Date.now();

    if (phase === 'IDLE') {
      if (generating) {
        phase = 'RUNNING';
        runStartedAt = now;
        settlingAt = 0;
        clearAlert(true);
      }
      return;
    }

    if (phase === 'RUNNING') {
      if (!generating) {
        phase = 'SETTLING';
        settlingAt = now;
      }
      return;
    }

    if (phase === 'SETTLING') {
      if (generating) {
        phase = 'RUNNING';
        settlingAt = 0;
        return;
      }
      if (hasPendingCard()) {
        settlingAt = now;
        return;
      }
      if (now - settlingAt >= SETTLE_MS) {
        const durationSec = Math.max(0, Math.round((settlingAt - runStartedAt) / 1000));
        const minSec = Math.max(0, Number(settings.notifyMinSec ?? 5));
        phase = 'IDLE';
        runStartedAt = 0;
        settlingAt = 0;
        if (settings.notifyOnComplete && durationSec >= minSec) {
          triggerAlert('completed', { durationSec });
        }
      }
    }
  }

  let checkScheduled = false;
  function scheduleCheck() {
    if (checkScheduled) return;
    checkScheduled = true;
    setTimeout(() => {
      checkScheduled = false;
      tickStateMachine();
    }, 150);
  }

  chrome.storage.local.get({ settings: DEFAULT_NOTIFY }, (res) => {
    settings = { ...DEFAULT_NOTIFY, ...(res?.settings || {}) };
    tickStateMachine();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.settings) {
      settings = { ...DEFAULT_NOTIFY, ...(changes.settings.newValue || {}) };
      if (!settings.notifyOnComplete) clearAlert(true);
    }
  });

  const obs = new MutationObserver(scheduleCheck);
  obs.observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'hidden', 'aria-label'] });
  setInterval(tickStateMachine, 1000);

  window.addEventListener('gaa:attention', (ev) => {
    if (!settings.notifyOnComplete) return;
    triggerAlert('attention', ev?.detail || {});
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && activeAlert && activeAlert.startedHidden) {
      setTimeout(() => {
        if (!document.hidden && activeAlert) clearAlert(true);
      }, 450);
    }
  });

  const onUserInteract = () => {
    if (!activeAlert) return;
    if (Date.now() - activeAlert.startedAt < 600) return;
    clearAlert(true);
  };
  window.addEventListener('pointerdown', onUserInteract, true);
  window.addEventListener('keydown', onUserInteract, true);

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
    getStatus: () => ({ phase, alertActive: !!activeAlert, notifyOnComplete: !!settings.notifyOnComplete }),
    testAlert: (kind = 'completed') => triggerAlert(kind, { durationSec: 12, reason: '测试提醒' }),
    clearAlert
  };
})();
