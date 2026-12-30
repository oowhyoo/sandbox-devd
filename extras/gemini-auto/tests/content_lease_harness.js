'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { runHarnessTests } = require('./sw_vm_common');

const EXT_DIR = path.join(__dirname, '..', 'extension');

function createFakeElement(tagName) {
  const el = {
    tagName: String(tagName || 'div').toUpperCase(),
    children: [],
    _text: '',
    focused: false,
    dispatchedEvents: [],
    classList: {
      _set: new Set(['ql-editor', 'ql-blank']),
      remove(cls) { this._set.delete(cls); },
      add(cls) { this._set.add(cls); },
      contains(cls) { return this._set.has(cls); }
    },
    focus() { this.focused = true; },
    appendChild(child) {
      if (child && child.isFragment) {
        this.children.push(...child.children);
      } else if (child) {
        this.children.push(child);
      }
      return child;
    },
    replaceChildren(...nodes) {
      this.children = [];
      this._text = '';
      for (const n of nodes) this.appendChild(n);
    },
    dispatchEvent(ev) {
      this.dispatchedEvents.push(ev);
      return true;
    },
    get textContent() {
      if (this.children.length > 0) {
        return this.children.map((c) => c.textContent).join('');
      }
      return this._text;
    },
    set textContent(val) {
      this.children = [];
      this._text = String(val === null || val === undefined ? '' : val);
    }
  };
  return el;
}

function createContentLeaseEnv({
  hasComposer = true,
  respCount = 2,
  userQueryCount = 0,
  execCommandImpl = null,
  initialUrl = 'https://gemini.google.com/app',
  onSubmitClick = null,
  onComposerKeydown = null,
  hasStopButton = false,
  stopButtonTier1 = null,
  stopButtonTier2 = null,
  latestModelResponse = null
} = {}) {
  const ce = hasComposer ? createFakeElement('div') : null;
  const execCalls = [];
  const querySelectorsSeen = [];
  const state = {
    hasComposer,
    respCount,
    userQueryCount,
    hasStopButton,
    stopButtonTier1,
    stopButtonTier2,
    submitClicks: 0,
    enterKeydowns: 0
  };

  class FakeEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.bubbles = Boolean(init.bubbles);
      this.cancelable = Boolean(init.cancelable);
    }
  }
  class FakeInputEvent extends FakeEvent {
    constructor(type, init = {}) {
      super(type, init);
      this.data = init.data;
      this.inputType = init.inputType;
    }
  }
  class FakeKeyboardEvent extends FakeEvent {
    constructor(type, init = {}) {
      super(type, init);
      this.key = init.key || '';
      this.code = init.code || '';
      this.keyCode = init.keyCode || 0;
      this.which = init.which || 0;
    }
  }

  if (ce) {
    const origDispatch = ce.dispatchEvent.bind(ce);
    ce.dispatchEvent = (ev) => {
      origDispatch(ev);
      if (ev && ev.type === 'keydown' && ev.key === 'Enter') {
        state.enterKeydowns += 1;
        if (onComposerKeydown) onComposerKeydown(ev, { ce, state, location: windowObj.location });
      }
      return true;
    };
  }

  const submitBtn = {
    tagName: 'BUTTON',
    click() {
      state.submitClicks += 1;
      if (onSubmitClick) onSubmitClick(state.submitClicks, { ce, state, location: windowObj.location });
    },
    closest() { return null; }
  };
  const stopBtn = {
    tagName: 'BUTTON',
    closest() { return null; }
  };

  const document = {
    querySelector(sel) {
      querySelectorsSeen.push(sel);
      if (sel === 'rich-textarea [contenteditable="true"]') return state.hasComposer ? ce : null;
      if (sel.includes('send-button.submit')) return submitBtn;
      if (sel === 'gem-icon-button.send-button.stop button:not([disabled])') {
        if (state.stopButtonTier1) return state.stopButtonTier1;
        return state.hasStopButton ? stopBtn : null;
      }
      if (sel === 'button.stop-button:not([disabled])') {
        return state.stopButtonTier2 || null;
      }
      if (sel.includes('send-button.stop')) {
        return state.stopButtonTier1 || state.stopButtonTier2 || (state.hasStopButton ? stopBtn : null);
      }
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'model-response') {
        if (latestModelResponse) return [latestModelResponse];
        return new Array(state.respCount).fill({});
      }
      if (sel === 'user-query') {
        return new Array(state.userQueryCount).fill({});
      }
      return [];
    },
    createDocumentFragment() {
      return {
        isFragment: true,
        children: [],
        appendChild(child) { this.children.push(child); return child; }
      };
    },
    createElement(tag) {
      return createFakeElement(tag);
    },
    execCommand(cmd, showUi, value) {
      execCalls.push({ cmd, showUi, value });
      if (execCommandImpl) return execCommandImpl(cmd, value, ce);
      if (cmd === 'delete' && ce) {
        ce.textContent = '';
        return true;
      }
      if (cmd === 'insertText' && ce) {
        // Default simulates Gemini Web Quill bug: drops everything from first \n onward while returning true.
        const firstLine = String(value || '').split(/\r?\n/)[0];
        ce.textContent = firstLine;
        return true;
      }
      return true;
    }
  };

  const windowObj = {
    location: { href: initialUrl }
  };
  windowObj.top = windowObj;
  windowObj.window = windowObj;

  const sandbox = {
    console,
    window: windowObj,
    document,
    location: windowObj.location,
    Event: FakeEvent,
    InputEvent: FakeInputEvent,
    KeyboardEvent: FakeKeyboardEvent,
    setTimeout,
    clearTimeout,
    Date,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Set,
    Map,
    Promise,
    Error
  };
  sandbox.globalThis = sandbox;

  const src = fs.readFileSync(path.join(EXT_DIR, 'content_lease.js'), 'utf8');
  vm.runInNewContext(src, sandbox, { filename: 'content_lease.js' });

  return {
    ctl: windowObj.__gautoLeaseCtl,
    ce,
    execCalls,
    querySelectorsSeen,
    state,
    location: windowObj.location
  };
}

async function testMultilineParagraphInsertionWithoutTruncation() {
  const env = createContentLeaseEnv({ respCount: 2 });
  const prompt = 'Line 1: header\n\n- Bullet A\n- Bullet B\nFinal line';
  const res = env.ctl.fillComposerText(prompt);

  assert.strictEqual(res.ok, true, 'fillComposerText must succeed for multi-line prompt');
  assert.strictEqual(res.respCount, 2);
  assert.strictEqual(
    env.execCalls.some((c) => c.cmd === 'insertText'),
    false,
    'Multi-line prompt must bypass execCommand(insertText) to prevent truncation/Enter side effects'
  );
  assert.strictEqual(env.ce.children.length, 5, 'Should create one <p> per line without raw textContent clobber');
  assert.deepStrictEqual(
    env.ce.children.map((p) => p.tagName),
    ['P', 'P', 'P', 'P', 'P']
  );
  assert.strictEqual(env.ce.children[0].textContent, 'Line 1: header');
  assert.strictEqual(env.ce.children[1].children.length, 1);
  assert.strictEqual(env.ce.children[1].children[0].tagName, 'BR', 'Blank line must use <p><br></p> for Quill');
  assert.strictEqual(env.ce.children[2].textContent, '- Bullet A');
  assert.strictEqual(env.ce.children[3].textContent, '- Bullet B');
  assert.strictEqual(env.ce.children[4].textContent, 'Final line');
  assert.strictEqual(env.ce.classList.contains('ql-blank'), false, 'ql-blank class must be cleared');
  assert.strictEqual(env.ce.dispatchedEvents.length, 1);
  assert.strictEqual(env.ce.dispatchedEvents[0].type, 'input');
  assert.strictEqual(env.ce.dispatchedEvents[0].inputType, 'insertFromPaste');
  assert.strictEqual(
    env.ce.dispatchedEvents.some((e) => e.type === 'keydown' || e.type === 'keypress'),
    false,
    'Must not dispatch Enter/keyboard events'
  );
}

async function testCrlfMultilinePrompt() {
  const env = createContentLeaseEnv();
  const res = env.ctl.fillComposerText('First line\r\nSecond line\r\nThird line');
  assert.strictEqual(res.ok, true);
  assert.strictEqual(env.ce.children.length, 3);
  assert.deepStrictEqual(
    env.ce.children.map((p) => p.textContent),
    ['First line', 'Second line', 'Third line']
  );
}

async function testSingleLineExecCommandSuccess() {
  const env = createContentLeaseEnv();
  const res = env.ctl.fillComposerText('Single line prompt');
  assert.strictEqual(res.ok, true);
  assert.strictEqual(env.execCalls.some((c) => c.cmd === 'insertText'), true);
  assert.strictEqual(env.ce.textContent, 'Single line prompt');
}

async function testSingleLineSilentTruncationFallsBackToParagraphs() {
  const env = createContentLeaseEnv({
    execCommandImpl(cmd, value, ce) {
      if (cmd === 'delete' && ce) { ce.textContent = ''; return true; }
      if (cmd === 'insertText' && ce) {
        ce.textContent = String(value || '').slice(0, 5);
        return true;
      }
      return true;
    }
  });
  const res = env.ctl.fillComposerText('Single line prompt that gets truncated');
  assert.strictEqual(res.ok, true);
  assert.strictEqual(env.ce.children.length, 1);
  assert.strictEqual(env.ce.children[0].textContent, 'Single line prompt that gets truncated');
}

async function testEmptyAndMissingComposerRejected() {
  const env = createContentLeaseEnv();
  assert.strictEqual(env.ctl.fillComposerText('').ok, false);
  assert.strictEqual(env.ctl.fillComposerText('   \n\t  ').ok, false);

  const missing = createContentLeaseEnv({ hasComposer: false });
  const missingRes = missing.ctl.fillComposerText('Hello');
  assert.strictEqual(missingRes.ok, false);
  assert.strictEqual(missingRes.respCount, 0);
}

async function testComposerClearAloneDoesNotFalseConfirmAndRetryRefills() {
  const envFail = createContentLeaseEnv({
    onSubmitClick: (_n, ctx) => { ctx.ce.textContent = ''; }
  });
  const resFail = await envFail.ctl.actuateTurn({ prompt: 'Hello Gemini', confirmTimeoutMs: 80 });
  assert.strictEqual(resFail.ok, false, 'Bare composer clear without user-query/stop/url must not confirm');
  assert.strictEqual(resFail.code, 'ERR_SUBMIT_NOT_CONFIRMED');
  assert.strictEqual(envFail.state.enterKeydowns >= 1, true, 'Must retry when composer clears without real submit signal');

  let refilledBeforeRetry = '';
  const envRefill = createContentLeaseEnv({
    onSubmitClick: (n, ctx) => {
      if (n === 1) ctx.ce.textContent = '';
    },
    onComposerKeydown: (_ev, ctx) => {
      refilledBeforeRetry = ctx.ce.textContent;
      ctx.state.userQueryCount += 1;
    }
  });
  const resRefill = await envRefill.ctl.actuateTurn({ prompt: 'Refill me', confirmTimeoutMs: 80 });
  assert.strictEqual(resRefill.ok, true, 'Retry after composer wipe must refill and confirm on user-query');
  assert.strictEqual(refilledBeforeRetry, 'Refill me', 'Composer must be refilled before retry Enter');
}

async function testActuateTurnConfirmsOnUrlOrStopOrRespCount() {
  // 1. Bare /app?google_abuse=... -> /app/<sid> confirms
  const envUrl = createContentLeaseEnv({
    initialUrl: 'https://gemini.google.com/app?google_abuse=GOOGLE_ABUSE_EXEMPTION',
    onSubmitClick: (_n, ctx) => { ctx.location.href = 'https://gemini.google.com/app/0123456789abcdef'; }
  });
  assert.strictEqual((await envUrl.ctl.actuateTurn({ prompt: 'Nav test', confirmTimeoutMs: 120 })).ok, true);

  // 2. Stop button visible confirms
  const envStop = createContentLeaseEnv({
    onSubmitClick: (_n, ctx) => { ctx.state.hasStopButton = true; }
  });
  assert.strictEqual((await envStop.ctl.actuateTurn({ prompt: 'Stop test', confirmTimeoutMs: 120 })).ok, true);

  // 3. respCount increase confirms
  const envResp = createContentLeaseEnv({
    respCount: 1,
    onSubmitClick: (_n, ctx) => { ctx.state.respCount = 2; }
  });
  assert.strictEqual((await envResp.ctl.actuateTurn({ prompt: 'Resp test', confirmTimeoutMs: 120 })).ok, true);
}

async function testActuateTurnRetriesOnceAndSucceedsOnRetry() {
  const env = createContentLeaseEnv({
    onComposerKeydown: (_ev, ctx) => { ctx.state.userQueryCount += 1; }
  });
  const res = await env.ctl.actuateTurn({ prompt: 'Retry me', confirmTimeoutMs: 80 });
  assert.strictEqual(res.ok, true, 'Retry via Enter/secondary click should confirm submission');
  assert.strictEqual(env.state.enterKeydowns >= 1, true, 'Should dispatch Enter key retry');
}

async function testActuateTurnFailsWithErrSubmitNotConfirmedWhenSilentNoop() {
  const env = createContentLeaseEnv({
    initialUrl: 'https://gemini.google.com/app?google_abuse=ABC'
  });
  const res = await env.ctl.actuateTurn({ prompt: 'Stuck prompt', confirmTimeoutMs: 80 });
  assert.strictEqual(res.ok, false, 'Unconfirmed submit must fail');
  assert.strictEqual(res.code, 'ERR_SUBMIT_NOT_CONFIRMED');
  assert.strictEqual(env.state.submitClicks >= 2, true, 'Should retry click once before failing');
  assert.strictEqual(env.state.enterKeydowns >= 1, true, 'Should try Enter key before failing');
}

async function testStopButtonPriorityFallbackAndExcludedAncestor() {
  const excludedTier1 = {
    tagName: 'BUTTON',
    closest(sel) { return sel.includes('model-response') ? { tagName: 'MODEL-RESPONSE' } : null; }
  };
  const validTier2 = {
    tagName: 'BUTTON',
    closest() { return null; }
  };

  // Tier 1 inside excluded ancestor must fall through to Tier 2 without comma-merging selectors.
  const envFallback = createContentLeaseEnv({
    onSubmitClick: (_n, ctx) => {
      ctx.state.stopButtonTier1 = excludedTier1;
      ctx.state.stopButtonTier2 = validTier2;
    }
  });
  const resFallback = await envFallback.ctl.actuateTurn({ prompt: 'Stop fallback test', confirmTimeoutMs: 120 });
  assert.strictEqual(resFallback.ok, true, 'Valid tier-2 stop button must confirm when tier-1 is inside excluded ancestor');
  assert.strictEqual(
    envFallback.querySelectorsSeen.some((s) => s.includes('send-button.stop') && s.includes('stop-button')),
    false,
    'Stop button fallback selectors must not be comma-merged in a single querySelector call'
  );

  // Excluded tier-1 without valid tier-2 must not confirm.
  const envExcludedOnly = createContentLeaseEnv({
    onSubmitClick: (_n, ctx) => {
      ctx.state.stopButtonTier1 = excludedTier1;
      ctx.state.stopButtonTier2 = null;
    }
  });
  const resExcluded = await envExcludedOnly.ctl.actuateTurn({ prompt: 'Excluded stop only', confirmTimeoutMs: 80 });
  assert.strictEqual(resExcluded.ok, false);
  assert.strictEqual(resExcluded.code, 'ERR_SUBMIT_NOT_CONFIRMED');
}

async function testMissingComposerDoesNotFalseConfirmSubmit() {
  const env = createContentLeaseEnv({
    onSubmitClick: (_n, ctx) => { ctx.state.hasComposer = false; }
  });
  const res = await env.ctl.actuateTurn({ prompt: 'Unmount test', confirmTimeoutMs: 80 });
  assert.strictEqual(res.ok, false, 'Missing/unmounted composer must not false-confirm submit');
  assert.strictEqual(res.code, 'ERR_SUBMIT_NOT_CONFIRMED');
}

runHarnessTests([
  ['multiline_paragraph_insertion_without_truncation', testMultilineParagraphInsertionWithoutTruncation],
  ['crlf_multiline_prompt', testCrlfMultilinePrompt],
  ['single_line_exec_command_success', testSingleLineExecCommandSuccess],
  ['single_line_silent_truncation_fallback', testSingleLineSilentTruncationFallsBackToParagraphs],
  ['empty_and_missing_composer_rejected', testEmptyAndMissingComposerRejected],
  ['composer_clear_alone_does_not_false_confirm_and_retry_refills', testComposerClearAloneDoesNotFalseConfirmAndRetryRefills],
  ['actuate_turn_confirms_on_url_or_stop_or_resp_count', testActuateTurnConfirmsOnUrlOrStopOrRespCount],
  ['actuate_turn_retries_once_and_succeeds', testActuateTurnRetriesOnceAndSucceedsOnRetry],
  ['actuate_turn_fails_err_submit_not_confirmed', testActuateTurnFailsWithErrSubmitNotConfirmedWhenSilentNoop],
  ['stop_button_priority_fallback_and_excluded_ancestor', testStopButtonPriorityFallbackAndExcludedAncestor],
  ['missing_composer_does_not_false_confirm_submit', testMissingComposerDoesNotFalseConfirmSubmit],
  ['actuate_turn_blocks_mismatched_expected_chat_id', async function testActuateBlocksMismatchedExpectedChatId() {
    const env = createContentLeaseEnv({ initialUrl: 'https://gemini.google.com/app/a642c47b6c156782' });
    const res = await env.ctl.actuateTurn({ prompt: 'Do not inject', expectedChatId: '64c8a9d01bac9c2f', confirmTimeoutMs: 80 });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.code, 'ERR_LEASE_URL_MISMATCH');
    assert.strictEqual(env.state.submitClicks, 0, 'Must never click submit on wrong chat_id');
    assert.strictEqual(env.ce.textContent, '', 'Must never fill composer on wrong chat_id');
  }],
  ['actuate_turn_blocks_require_bare_app_on_existing_chat', async function testActuateBlocksRequireBareAppOnExistingChat() {
    const env = createContentLeaseEnv({ initialUrl: 'https://gemini.google.com/app/a642c47b6c156782' });
    const res = await env.ctl.actuateTurn({ prompt: 'Do not inject', requireBareApp: true, confirmTimeoutMs: 80 });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.code, 'ERR_LEASE_URL_MISMATCH');
    assert.strictEqual(env.state.submitClicks, 0, 'Must never click submit when bare /app is required');
    assert.strictEqual(env.ce.textContent, '', 'Must never fill composer when bare /app is required');
  }],
  ['extract_latest_response_supports_64k_limit', async function testExtractLatestResponse64kLimit() {
    const longText = 'x'.repeat(20000);
    const body = { cloneNode: () => ({ querySelectorAll: () => [], textContent: longText }) };
    const latestModelResponse = { querySelector: () => body };
    const env = createContentLeaseEnv({ latestModelResponse });
    const out = env.ctl.extractLatestResponse();
    assert.strictEqual(out.length, 20000, 'extractLatestResponse default limit must not truncate 20000 chars at 8192');
  }]
]);
