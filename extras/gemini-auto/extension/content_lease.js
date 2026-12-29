(() => {
  'use strict';
  if (window.top !== window) return;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const ATTACHMENT_PREVIEW_SEL = 'uploader-file-preview, file-preview-container, [data-test-id="file-preview"], .file-preview-wrapper, uploader-file-chip, mat-chip-row';
  const UPLOAD_PROGRESS_SEL = 'input-area-v2 mat-progress-spinner, input-area-v2 mat-progress-bar, input-area-v2 [role="progressbar"], input-container mat-progress-spinner, input-container mat-progress-bar, uploader mat-progress-spinner, uploader mat-progress-bar';
  const UPLOAD_ERROR_SEL = 'input-area-v2 [data-test-id="upload-error"], input-container [data-test-id="upload-error"], uploader [data-test-id="upload-error"], .upload-error';
  const UPLOAD_TRIGGER_SEL = 'uploader button, file-uploader button, button[data-test-id="upload-file-button"], button.upload-card-button, xap-deferred-trigger-button button';

  const prevTurn = window.__gautoLeaseCtl ? window.__gautoLeaseCtl.getTurnState() : null;
  let activeTurnSeq = prevTurn ? prevTurn.turnSeq : 0;
  let baselineRespCount = prevTurn ? prevTurn.baselineRespCount : 0;

  function extractLatestResponse(limit = 65536) {
    const resps = document.querySelectorAll('model-response');
    if (!resps.length) return '';
    const last = resps[resps.length - 1];
    const body = last.querySelector('.markdown, message-content, .model-response-text') || last;
    const clone = body.cloneNode(true);
    clone.querySelectorAll(
      'model-thoughts, .thoughts-container, remy-confirmation-card-v2, message-actions, thinking-dots-animation, .thinking-dots-animation, mat-icon, button, style, script'
    ).forEach((n) => n.remove());
    clone.querySelectorAll('p, div, li, pre, h1, h2, h3, h4, tr, br').forEach((n) => n.after('\n'));
    return (clone.textContent || '').replace(/\r/g, '').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim().slice(0, limit);
  }

  function clickSynthetic(el) {
    const c = window.__GeminiReflexCore;
    if (c && typeof c.dispatchSyntheticClick === 'function') c.dispatchSyntheticClick(el);
    else if (el) el.click();
  }

  function ensureTaskModeOnce() {
    const seg = document.querySelector('gem-segmented-button[data-value="40"]'), btn = seg?.querySelector('button');
    if (!btn) return { ok: true, present: false };
    const isOn = () => btn.getAttribute('aria-pressed') === 'true' || seg.classList.contains('gem-segmented-button-selected');
    if (!isOn()) clickSynthetic(btn);
    return { ok: isOn(), present: true };
  }

  async function ensureTaskModeReady(timeoutMs = 3000) {
    const deadline = Date.now() + timeoutMs;
    let sawPresent = false;
    while (Date.now() < deadline) {
      const res = ensureTaskModeOnce();
      if (res.present) {
        sawPresent = true;
        if (res.ok) return true;
      }
      await sleep(160);
    }
    return false;
  }

  const MODE_TRIGGER_SELS = ['button[data-test-id="bard-mode-menu-button"]', '[data-test-id="bard-mode-menu-button"] button', '[data-test-id*="mode-menu"] button', 'button[data-test-id*="mode-menu"]', 'button[data-test-id*="mode-switcher"]', 'bard-mode-switcher button', 'input-area-v2 button.input-area-switch', 'input-area-v2 button[aria-haspopup="listbox"]', 'input-area-v2 button[aria-haspopup="true"]:not([data-test-id="upload-file-button"]):not(.upload-card-button)', 'input-area-v2 button[aria-haspopup="menu"]:not([data-test-id="upload-file-button"]):not(.upload-card-button)'];

  function findModeTriggers() {
    const seen = new Set();
    const out = [];
    for (const sel of MODE_TRIGGER_SELS) {
      const list = Array.from(document.querySelectorAll(sel));
      if (sel.includes('aria-haspopup=')) list.reverse();
      for (const el of list) {
        if (!el || seen.has(el) || el.closest('uploader, file-uploader, gem-icon-button, conversations-list, model-response')) continue;
        if (el.getBoundingClientRect().width > 0) {
          seen.add(el);
          out.push(el);
        }
      }
    }
    return out;
  }

  function describeComposerButtons() {
    const scope = document.querySelector('input-area-v2, input-container') || document.body;
    if (!scope) return '';
    return Array.from(scope.querySelectorAll('button, [role="button"], [role="combobox"]'))
      .filter((b) => b.getBoundingClientRect().width > 0)
      .slice(0, 15)
      .map((b) => {
        const tid = b.getAttribute('data-test-id') || '';
        const hp = b.getAttribute('aria-haspopup') || '';
        const role = b.getAttribute('role') || '';
        const cls = (typeof b.className === 'string' ? b.className : '').trim().split(/\s+/).slice(0, 2).join('.');
        const parent = b.parentElement ? b.parentElement.tagName.toLowerCase() : '';
        const txt = (b.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 16);
        return `${parent}>${b.tagName.toLowerCase()}[tid=${tid},hp=${hp},r=${role},cls=${cls},t=${txt}]`;
      }).join(';');
  }

  function findModeMenu() {
    return document.querySelector(
      '[data-test-id="bard-mode-desktop-gem-menu"], .mat-mdc-menu-panel, [role="menu"]'
    );
  }

  function queryModeItems() {
    return Array.from(document.querySelectorAll(
      '[data-test-id="bard-mode-desktop-gem-menu"] gem-menu-item[data-mode-id], gem-menu-item[data-mode-id], [role="menuitemradio"][data-mode-id], [data-mode-id]'
    )).filter((n) => n.getAttribute('data-mode-id'));
  }

  async function readBaselineMode() {
    const trigs = findModeTriggers();
    if (!trigs.length) return { ok: false, baselineModeId: '' };
    const trig = trigs[0];
    let menu = findModeMenu();
    const wasClosed = !menu || menu.getBoundingClientRect().width === 0;
    if (wasClosed) {
      clickSynthetic(trig);
      await sleep(160);
      menu = findModeMenu();
    }
    const cur = document.querySelector('gem-menu-item[aria-checked="true"][data-mode-id], [role="menuitemradio"][aria-checked="true"][data-mode-id]');
    const baselineModeId = cur ? (cur.getAttribute('data-mode-id') || '') : '';
    if (wasClosed && menu && menu.getBoundingClientRect().width > 0) trig.click();
    return { ok: true, baselineModeId };
  }

  async function selectModeId(modeId, forceClick = false) {
    let trigs = [];
    for (let i = 0; i < 20 && !trigs.length; i++) {
      trigs = findModeTriggers();
      if (!trigs.length) await sleep(150);
    }
    if (!trigs.length) return { ok: false, baselineModeId: '', reason: `no_trigger:${describeComposerButtons()}` };
    let trig = trigs[0];
    let menu = null;
    let wasClosed = true;
    let items = [];
    for (const cand of trigs) {
      trig = cand;
      menu = findModeMenu();
      wasClosed = !menu || menu.getBoundingClientRect().width === 0;
      if (wasClosed) clickSynthetic(trig);
      items = [];
      for (let i = 0; i < 10; i++) {
        menu = findModeMenu();
        items = queryModeItems();
        if (items.length > 0) break;
        await sleep(100);
      }
      if (items.length > 0) break;
      if (wasClosed && menu && menu.getBoundingClientRect().width > 0) {
        trig.click();
        await sleep(100);
      }
    }
    const cur = items.find((n) => n.getAttribute('aria-checked') === 'true');
    const baselineModeId = cur ? (cur.getAttribute('data-mode-id') || '') : '';
    const item = items.find((n) => n.getAttribute('data-mode-id') === modeId);
    if (!item) {
      const found = Array.from(new Set(items.map((n) => {
        const id = n.getAttribute('data-mode-id') || '';
        const label = (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 32);
        return id ? (label ? `${id}=${label}` : id) : '';
      }).filter(Boolean)));
      const menuSnap = menu ? Array.from(menu.querySelectorAll('button, [role="menuitem"], [role="menuitemradio"], gem-menu-item')).slice(0, 6).map((n) => `${n.tagName.toLowerCase()}[tid=${n.getAttribute('data-test-id') || ''},role=${n.getAttribute('role') || ''}]`).join(',') : '';
      const reason = found.length ? `missing_id:${found.join(',')}` : `${menu ? 'menu_empty' : 'menu_not_open'}:btns=${describeComposerButtons()}|menu=${menuSnap}`;
      if (wasClosed && menu && menu.getBoundingClientRect().width > 0) trig.click();
      return { ok: false, baselineModeId, reason };
    }
    if (forceClick || item.getAttribute('aria-checked') !== 'true') {
      clickSynthetic(item);
      await sleep(120);
    }
    if (menu && menu.getBoundingClientRect().width > 0) trig.click();
    return { ok: true, baselineModeId, selectedModeId: modeId };
  }

  async function waitComposer(requireTaskToggle = false, timeoutMs = 12000) {
    const deadline = Date.now() + timeoutMs;
    let sawComposer = false;
    while (Date.now() < deadline) {
      const ce = document.querySelector('rich-textarea [contenteditable="true"]');
      if (ce && window.__GeminiReflexCore) {
        sawComposer = true;
        if (!requireTaskToggle || document.querySelector('gem-segmented-button[data-value="40"] button')) return { ok: true };
      }
      await sleep(180);
    }
    return { ok: false, code: (requireTaskToggle && sawComposer) ? 'ERR_TASK_TOGGLE_MISSING' : 'ERR_COMPOSER_NOT_READY' };
  }

  function _compactText(s) {
    return String(s || '').replace(/\s+/g, '');
  }

  function _dispatchComposerInput(ce, text, inputType) {
    const Ev = typeof InputEvent === 'function' ? InputEvent : Event;
    const init = Ev === InputEvent
      ? { bubbles: true, data: text, inputType }
      : { bubbles: true };
    ce.dispatchEvent(new Ev('input', init));
  }

  function _setParagraphLines(ce, text) {
    const lines = String(text || '').split(/\r?\n/);
    const frag = document.createDocumentFragment();
    for (const line of lines) {
      const p = document.createElement('p');
      if (line.length === 0) {
        p.appendChild(document.createElement('br'));
      } else {
        p.textContent = line;
      }
      frag.appendChild(p);
    }
    ce.replaceChildren(frag);
    if (ce.classList) ce.classList.remove('ql-blank');
    _dispatchComposerInput(ce, text, 'insertFromPaste');
  }

  function fillComposerText(text) {
    const ce = document.querySelector('rich-textarea [contenteditable="true"]');
    if (!ce) return { ok: false, respCount: 0 };
    const respCount = document.querySelectorAll('model-response').length;
    const raw = String(text || '');
    const expected = _compactText(raw);
    if (!expected) return { ok: false, respCount };
    const hasNewline = /[\r\n]/.test(raw);
    ce.focus();
    try {
      document.execCommand('selectAll', false, null);
      document.execCommand('delete', false, null);
    } catch (_) {}
    if ((ce.textContent || '').trim()) ce.textContent = '';
    if (hasNewline) {
      _setParagraphLines(ce, raw);
    } else {
      let inserted = false;
      try { inserted = document.execCommand('insertText', false, raw); } catch (_) {}
      if (!inserted || _compactText(ce.textContent) !== expected) {
        _setParagraphLines(ce, raw);
      }
    }
    if (_compactText(ce.textContent) !== expected) {
      ce.textContent = raw;
      _dispatchComposerInput(ce, raw, 'insertText');
    }
    return { ok: _compactText(ce.textContent) === expected, respCount };
  }

  const STOP_BUTTON_SELS = [
    'gem-icon-button.send-button.stop button:not([disabled])',
    'button.stop-button:not([disabled])'
  ];
  const EXCLUDED_STOP_ANCESTORS = 'model-response, message-actions, user-query, conversations-list';

  function findVisibleStopButton() {
    for (const sel of STOP_BUTTON_SELS) {
      const btn = document.querySelector(sel);
      if (btn && !btn.closest(EXCLUDED_STOP_ANCESTORS)) return btn;
    }
    return null;
  }

  function stopGeneration() {
    const btn = findVisibleStopButton();
    if (!btn) {
      return { ok: true, stopped: false };
    }
    clickSynthetic(btn);
    return { ok: true, stopped: true };
  }

  async function prepareUpload() {
    const baselineCount = document.querySelectorAll(ATTACHMENT_PREVIEW_SEL).length;
    if (!document.querySelector('input[type="file"]')) {
      const trig = document.querySelector(UPLOAD_TRIGGER_SEL);
      if (trig) {
        clickSynthetic(trig);
        await sleep(180);
      }
    }
    return {
      ok: true,
      baselineCount,
      hasInput: Boolean(document.querySelector('input[type="file"]'))
    };
  }

  async function waitAttachmentsReady(expectedCount, baselineCount = 0, timeoutMs = 30000) {
    const targetCount = (Number(baselineCount) || 0) + (Number(expectedCount) || 0);
    if (targetCount <= (Number(baselineCount) || 0)) return { ok: true, count: Number(baselineCount) || 0 };
    const deadline = Date.now() + (Number(timeoutMs) || 30000);
    while (Date.now() < deadline) {
      if (document.querySelector(UPLOAD_ERROR_SEL)) {
        return { ok: false, code: 'ERR_FILE_UPLOAD_FAILED' };
      }
      const uploading = Boolean(document.querySelector(UPLOAD_PROGRESS_SEL));
      const count = document.querySelectorAll(ATTACHMENT_PREVIEW_SEL).length;
      if (!uploading && count >= targetCount) {
        return { ok: true, count };
      }
      await sleep(180);
    }
    return { ok: false, code: 'ERR_FILE_UPLOAD_TIMEOUT' };
  }

  async function waitSubmitButton(timeoutMs = 1500) {
    const sel = 'gem-icon-button.send-button.submit:not(.stop) button:not([disabled]):not([aria-disabled="true"]), [data-test-id="send-button-container"] button:not([disabled]):not([aria-disabled="true"])';
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const btn = document.querySelector(sel);
      if (btn) return btn;
      await sleep(100);
    }
    return document.querySelector(sel);
  }

  function extractChatId(rawUrl) {
    const m = /\/app\/([A-Za-z0-9_-]+)(?:\/?$|\?|#)/.exec(String(rawUrl || ''));
    return m ? m[1] : '';
  }
  function isCanonicalChatUrl(rawUrl) { return Boolean(extractChatId(rawUrl)); }

  function hasVisibleStopButton() {
    return Boolean(findVisibleStopButton());
  }

  function isSubmitConfirmed(baseline) {
    const ce = document.querySelector('rich-textarea [contenteditable="true"]');
    if (ce && _compactText(ce.textContent) === '') return true;
    if (hasVisibleStopButton()) return true;
    if (baseline.startedBare && isCanonicalChatUrl(location.href || '')) return true;
    if (document.querySelectorAll('model-response').length > baseline.respCount) return true;
    return false;
  }

  async function waitSubmitConfirmed(baseline, timeoutMs = 2500, rpcDeadlineMs = 0) {
    let end = Date.now() + (Number(timeoutMs) || 2500);
    if (rpcDeadlineMs > 0) end = Math.min(end, Number(rpcDeadlineMs));
    while (Date.now() < end) {
      if (isSubmitConfirmed(baseline)) return true;
      await sleep(Math.min(100, Math.max(20, end - Date.now())));
    }
    return isSubmitConfirmed(baseline);
  }

  function dispatchComposerEnter() {
    const ce = document.querySelector('rich-textarea [contenteditable="true"]');
    if (!ce) return;
    ce.focus();
    const Kev = typeof KeyboardEvent === 'function' ? KeyboardEvent : Event;
    const init = { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true };
    for (const t of ['keydown', 'keypress', 'keyup']) ce.dispatchEvent(new Kev(t, init));
  }

  async function retrySubmitAction(initialBtn, baseline, confirmMs, rpcDeadlineMs) {
    dispatchComposerEnter();
    await sleep(60);
    if (!isSubmitConfirmed(baseline)) {
      const retryBtn = (await waitSubmitButton(200)) || initialBtn;
      if (retryBtn) clickSynthetic(retryBtn);
    }
    return waitSubmitConfirmed(baseline, confirmMs, rpcDeadlineMs);
  }

  async function actuateTurn(spec, hooks) {
    if (spec.interrupt) {
      stopGeneration();
      await sleep(240);
    }
    if (spec.ensureTask) {
      const taskOk = await ensureTaskModeReady(3000);
      if (!taskOk) return { ok: false, code: 'ERR_TASK_TOGGLE_FAILED' };
      await sleep(140);
    }
    let baselineModeId = '';
    if (spec.modeId) {
      const picked = await selectModeId(spec.modeId);
      if (!picked.ok) return { ok: false, code: `ERR_MODE_SELECT_FAILED: ${spec.modeId} (${picked.reason || 'unknown'})` };
      baselineModeId = picked.baselineModeId || '';
      await sleep(100);
    }
    const curId = extractChatId(location.href || '');
    if (spec.requireBareApp && curId) return { ok: false, code: 'ERR_LEASE_URL_MISMATCH', reason: `bare:${curId}` };
    if (spec.expectedChatId && curId !== spec.expectedChatId) return { ok: false, code: 'ERR_LEASE_URL_MISMATCH', reason: `${spec.expectedChatId}!=${curId}` };
    const filled = fillComposerText(spec.prompt || '');
    if (!filled.ok) return { ok: false, code: 'ERR_COMPOSER_FILL_FAILED' };
    await sleep(110);
    const btn = await waitSubmitButton(1500);
    if (!btn) return { ok: false, code: 'ERR_SUBMIT_BUTTON_NOT_READY' };
    const rpcDeadlineMs = Number(spec.deadlineMs) || 0;
    if (rpcDeadlineMs && Date.now() >= rpcDeadlineMs) return { ok: false, code: 'ERR_RPC_DEADLINE_EXCEEDED' };
    const baseline = { respCount: filled.respCount, startedBare: !isCanonicalChatUrl(location.href || '') };
    const confirmMs = Number(spec.confirmTimeoutMs) || 2500;
    clickSynthetic(btn);
    let confirmed = await waitSubmitConfirmed(baseline, confirmMs, rpcDeadlineMs);
    if (!confirmed) confirmed = await retrySubmitAction(btn, baseline, confirmMs, rpcDeadlineMs);
    if (!confirmed) return { ok: false, code: 'ERR_SUBMIT_NOT_CONFIRMED' };
    activeTurnSeq = Number(spec.turnSeq) || (activeTurnSeq + 1);
    baselineRespCount = filled.respCount;
    if (hooks && typeof hooks.resetPhase === 'function') hooks.resetPhase();
    if (hooks && typeof hooks.scheduleSync === 'function') hooks.scheduleSync(40);
    return { ok: true, turnSeq: activeTurnSeq, respCountBefore: baselineRespCount, baselineModeId, url: location.href || '' };
  }

  async function renameChat(chatPath, newTitle) {
    const a = document.querySelector(`a[href="${chatPath}"], a[href$="${chatPath}"]`);
    if (!a) return { ok: false, reason: 'not_in_sidebar' };
    const cur = (a.innerText || '').trim();
    if (cur === newTitle) return { ok: true, alreadyNamed: true };
    const row = a.closest('gem-nav-list-item') || a.parentElement;
    const menuBtn = row ? row.querySelector('button') : null;
    if (!menuBtn) return { ok: false, reason: 'no_menu_btn' };
    menuBtn.click();
    await sleep(220);
    const renBtn = document.querySelector('button[data-test-id="rename-button"]');
    if (!renBtn) return { ok: false, reason: 'no_rename_item' };
    renBtn.click();
    await sleep(240);
    const dlg = Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]')).find((d) => d.querySelector('input[type="text"]'));
    if (!dlg) return { ok: false, reason: 'no_dialog' };
    const inp = dlg.querySelector('input[type="text"]');
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    setter.call(inp, newTitle);
    inp.dispatchEvent(new Event('input', { bubbles: true }));
    inp.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(100);
    const btns = Array.from(dlg.querySelectorAll('button'));
    const confirm = btns[btns.length - 1];
    if (!confirm || confirm.disabled) return { ok: false, reason: 'confirm_disabled' };
    confirm.click();
    return { ok: true };
  }

  window.__gautoLeaseCtl = {
    getTurnState: () => ({ turnSeq: activeTurnSeq, baselineRespCount }),
    syncTurnSeq: (seq, baseResp) => { if (Number(seq) > activeTurnSeq) { activeTurnSeq = Number(seq); if (baseResp !== undefined) baselineRespCount = Number(baseResp) || 0; } return { ok: true, turnSeq: activeTurnSeq }; },
    extractLatestResponse,
    waitComposer,
    prepareUpload,
    waitAttachmentsReady,
    readBaselineMode,
    selectModeId,
    fillComposerText,
    actuateTurn,
    stopGeneration,
    renameChat
  };
})();
