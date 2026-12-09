(() => {
  'use strict';

  if (window.__GAA_INSTANCE__) {
    window.__GAA_INSTANCE__.scan('reinject');
    return;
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

  const CARD_SEL = 'remy-confirmation-card-v2';
  const WATCH_SEL = 'remy-confirmation-card-v2, gem-button, gem-button button, response-element, .attachment-container, .cdk-overlay-container';
  const DIALOG_SEL = '.cdk-overlay-container mat-dialog-container, .cdk-overlay-container [role="alertdialog"], .cdk-overlay-container [role="dialog"]';
  const PROMPT_CUE_RE = /potentially unsafe|确定要继续|可能敏感|运行命令|Run command|需要您的确认|requires confirmation|Allow .* to|允许.*执行|确认执行|Confirm execution/i;
  const COMMAND_ONLY_CUE_RE = /运行命令|Run command|potentially unsafe|bash|devctl|python|cmd|命令/i;
  const DANGER_DIALOG_RE = /删除对话|删除聊天|删除此对话|永久删除|清除活动记录|Delete chat|Delete conversation|Delete activity/i;
  const EXACT_CONFIRM_RE = /^(允许|始终允许|仅允许一次|同意|确认|确定|继续|继续执行|运行|运行命令|执行|批准|接受|Allow|Always allow|Allow once|Confirm|Approve|Accept|Continue|Proceed|Run|Run command|Execute)$/i;
  const NEGATIVE_BTN_RE = /(取消|拒绝|不允许|不同意|^否$|停止|终止|关闭|cancel|deny|reject|decline|disallow|dismiss|abort|stop|close|^no$)/i;

  let settings = { ...DEFAULT_SETTINGS };
  let scanScheduled = false;
  let uidSeq = 0;
  let lastHref = location.href;
  let localClicks = [];
  let fuseUntilTs = 0;
  const buttonStates = new WeakMap();

  function emitAttention(reason, snippet) {
    window.dispatchEvent(new CustomEvent('gaa:attention', {
      detail: { reason, snippet: (snippet || '').slice(0, 120) }
    }));
  }

  function emitApproved() {
    window.dispatchEvent(new CustomEvent('gaa:approved', { detail: { ts: Date.now() } }));
  }

  function syncPendingRevealCss() {
    const id = 'gaa-pending-reveal-css';
    let st = document.getElementById(id);
    if (settings.enabled) {
      if (!st && (document.head || document.documentElement)) {
        st = document.createElement('style');
        st.id = id;
        st.textContent =
          'response-element.pending:has(remy-confirmation-card-v2), .attachment-container.pending:has(remy-confirmation-card-v2) { display: block !important; }';
        (document.head || document.documentElement).appendChild(st);
      }
    } else if (st) {
      st.remove();
    }
  }

  function isShown(el) {
    if (!el || !el.isConnected) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const cs = window.getComputedStyle(cur);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (cur === el && cs.pointerEvents === 'none') return false;
      if (!cur.classList.contains('ng-animating') && parseFloat(cs.opacity) <= 0.02) return false;
      if (cur === document.body) break;
      cur = cur.parentElement;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function isButtonEnabled(btn) {
    if (!btn || !isShown(btn)) return false;
    if (btn.disabled || btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true') return false;
    const host = btn.closest('gem-button');
    if (host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true')) return false;
    return true;
  }

  function extractText(el, limit = 160) {
    return (el?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, limit);
  }

  function findButtonInRemyCard(card) {
    let btn = card.querySelector('gem-button.primary-button button:not([disabled]):not([aria-disabled="true"])');
    if (!btn) {
      const rest = card.querySelectorAll('gem-button:not(.secondary-button) button:not([disabled]):not([aria-disabled="true"])');
      if (rest.length) btn = rest[rest.length - 1];
    }
    if (!btn || btn.getAttribute('data-gaa-exhausted') === '1') return null;
    if (!isButtonEnabled(btn)) {
      try { card.scrollIntoView({ block: 'nearest', behavior: 'instant' }); } catch (_) {}
    }
    if (!isButtonEnabled(btn)) return null;
    const label = extractText(btn, 40) || (btn.getAttribute('aria-label') || 'Confirm').trim();
    return NEGATIVE_BTN_RE.test(label) ? null : { button: btn, text: label };
  }

  function findButtonInDialog(dialog) {
    const btns = dialog.querySelectorAll('button:not([disabled]):not([aria-disabled="true"])');
    for (const btn of btns) {
      if (btn.getAttribute('data-gaa-exhausted') === '1' || !isButtonEnabled(btn)) continue;
      const label = extractText(btn, 40) || (btn.getAttribute('aria-label') || '').trim();
      if (label && !NEGATIVE_BTN_RE.test(label) && EXACT_CONFIRM_RE.test(label)) {
        return { button: btn, text: label };
      }
    }
    return null;
  }

  function findMatches() {
    const matches = [];
    const cards = document.querySelectorAll(CARD_SEL);
    for (let i = cards.length - 1; i >= 0; i--) {
      const card = cards[i];
      const txt = extractText(card, 1200);
      if (DANGER_DIALOG_RE.test(txt)) continue;
      if (settings.onlyCommandCards && !COMMAND_ONLY_CUE_RE.test(txt)) continue;
      const hit = findButtonInRemyCard(card);
      if (hit) matches.push({ card, ...hit, snippet: txt.slice(0, 160) });
    }
    const dialogs = document.querySelectorAll(DIALOG_SEL);
    for (const dlg of dialogs) {
      if (!isShown(dlg)) continue;
      const txt = extractText(dlg, 1200);
      if (DANGER_DIALOG_RE.test(txt) || !PROMPT_CUE_RE.test(txt)) continue;
      if (settings.onlyCommandCards && !COMMAND_ONLY_CUE_RE.test(txt)) continue;
      const hit = findButtonInDialog(dlg);
      if (hit) matches.push({ card: dlg, ...hit, snippet: txt.slice(0, 160) });
    }
    return matches;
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

  function triggerApproval(match) {
    const btn = match.button;
    const now = Date.now();
    if (now < fuseUntilTs) return;

    const prev = buttonStates.get(btn);
    if (prev && (prev.pending || (prev.done && now - prev.ts < 15000))) return;

    localClicks = localClicks.filter((ts) => now - ts < 60000);
    if (localClicks.length >= 6) {
      fuseUntilTs = now + 60000;
      emitAttention('自动审批触发 1 分钟熔断保护', match.snippet);
      setTimeout(scanNow, 60500);
      return;
    }

    const state = { pending: true, done: false, ts: now };
    buttonStates.set(btn, state);

    const waitMs = Math.max(0, Number(settings.delayMs) || 0);
    setTimeout(() => {
      if (!settings.enabled || !isButtonEnabled(btn)) {
        state.pending = false;
        return;
      }

      localClicks.push(Date.now());
      state.ts = Date.now();
      dispatchSyntheticClick(btn);

      setTimeout(() => {
        if (!btn.isConnected || !isButtonEnabled(btn)) {
          state.pending = false;
          state.done = true;
          emitApproved();
          chrome.runtime.sendMessage({
            type: 'GAA_RECORD_CLICK',
            mode: 'DOM',
            buttonText: match.text,
            snippet: match.snippet,
            pageTitle: document.title,
            url: location.href
          }).catch(() => {});
          return;
        }

        const tries = Number(btn.getAttribute('data-gaa-trusted-tries') || '0') + 1;
        if (!settings.useTrustedFallback || tries > 2) {
          btn.setAttribute('data-gaa-exhausted', '1');
          state.pending = false;
          state.done = true;
          emitAttention('自动点击未生效，需要人工确认', match.snippet);
          return;
        }

        btn.setAttribute('data-gaa-trusted-tries', String(tries));
        if (tries >= 2) btn.setAttribute('data-gaa-exhausted', '1');
        const uid = `gaa-${Date.now()}-${++uidSeq}`;
        btn.setAttribute('data-gaa-uid', uid);
        chrome.runtime.sendMessage(
          { type: 'GAA_TRUSTED_CLICK', uid, buttonText: match.text, snippet: match.snippet },
          (res) => {
            void chrome.runtime.lastError;
            state.pending = false;
            state.done = true;
            state.ts = Date.now();
            if (res?.ok || res?.reason === 'button_gone_or_hidden') {
              emitApproved();
            } else if (tries >= 2) {
              emitAttention('CDP 兜底点击失败，需要人工确认', match.snippet);
            }
          }
        );
      }, 350);
    }, waitMs);
  }

  function checkRouteChange() {
    if (location.href === lastHref) return;
    lastHref = location.href;
    localClicks = [];
    fuseUntilTs = 0;
  }

  function scanNow() {
    scanScheduled = false;
    checkRouteChange();
    syncPendingRevealCss();
    if (!settings.enabled) return { scannedCards: 0, triggered: 0 };

    const matches = findMatches();
    for (const m of matches) {
      triggerApproval(m);
    }
    return { scannedCards: matches.length, triggered: matches.length };
  }

  function scheduleScan() {
    if (!settings.enabled || scanScheduled) return;
    scanScheduled = true;
    setTimeout(scanNow, 40);
  }

  function isRelevantNode(node) {
    if (!node || node.nodeType !== 1) return false;
    try {
      return node.matches(WATCH_SEL) || !!node.closest(WATCH_SEL) || !!node.querySelector(CARD_SEL);
    } catch (_) {
      return false;
    }
  }

  function inspectDomForDiagnostics() {
    const cards = [...document.querySelectorAll(CARD_SEL)];
    return {
      url: location.href,
      title: document.title,
      visibility: document.visibilityState,
      enabled: settings.enabled,
      fusePaused: Date.now() < fuseUntilTs,
      notifier: window.__GAA_NOTIFIER__ ? window.__GAA_NOTIFIER__.getStatus() : null,
      cardsFound: cards.length,
      cards: cards.slice(-5).map((c) => {
        const hit = findButtonInRemyCard(c);
        const btns = [...c.querySelectorAll('button')].map((b) => ({
          text: extractText(b, 40),
          enabled: isButtonEnabled(b),
          exhausted: b.getAttribute('data-gaa-exhausted') === '1'
        }));
        return { displayed: isShown(c), matched: hit ? hit.text : null, buttons: btns, snippet: extractText(c, 160) };
      })
    };
  }

  chrome.storage.local.get({ settings: DEFAULT_SETTINGS }, (res) => {
    settings = { ...DEFAULT_SETTINGS, ...(res?.settings || {}) };
    scanNow();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.settings) {
      settings = { ...DEFAULT_SETTINGS, ...(changes.settings.newValue || {}) };
      syncPendingRevealCss();
      if (settings.enabled) scanNow();
    }
  });

  const observer = new MutationObserver((mutations) => {
    if (!settings.enabled) return;
    checkRouteChange();
    for (let i = 0; i < mutations.length; i++) {
      const m = mutations[i];
      if (m.type === 'attributes' && isRelevantNode(m.target)) {
        scheduleScan();
        return;
      }
      if (m.type === 'childList' && m.addedNodes.length > 0) {
        if (isRelevantNode(m.target)) {
          scheduleScan();
          return;
        }
        for (let j = 0; j < m.addedNodes.length; j++) {
          if (isRelevantNode(m.addedNodes[j])) {
            scheduleScan();
            return;
          }
        }
      }
    }
  });

  observer.observe(document.documentElement, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['disabled', 'aria-disabled', 'class', 'hidden']
  });

  window.addEventListener('popstate', () => { checkRouteChange(); scheduleScan(); });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && settings.enabled) scanNow();
  });

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === 'GAA_SCAN') {
      sendResponse({ ok: true, ...scanNow() });
      return false;
    }
    if (msg?.type === 'GAA_INSPECT_DOM') {
      sendResponse({ ok: true, report: inspectDomForDiagnostics() });
      return false;
    }
    return false;
  });

  window.__GAA_INSTANCE__ = { scan: scanNow, inspect: inspectDomForDiagnostics };
})();
