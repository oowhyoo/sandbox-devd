'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { runHarnessTests } = require('./sw_vm_common');

function makeCard({ hasPrimary = true, disabled = false, approved = false, text = 'Confirm command' } = {}) {
  const attrs = new Map();
  if (approved) attrs.set('data-gaa-approved', '1');
  let btn = null;
  if (hasPrimary) {
    const bAttrs = new Map();
    if (disabled) bAttrs.set('aria-disabled', 'true');
    btn = {
      disabled,
      isConnected: true,
      innerText: '允许',
      textContent: '允许',
      getAttribute: (k) => (bAttrs.has(k) ? bAttrs.get(k) : null),
      setAttribute: (k, v) => bAttrs.set(k, String(v)),
      closest: (sel) => (sel.includes('remy-confirmation-card-v2') ? card : null),
      getBoundingClientRect: () => ({ width: 80, height: 32, left: 10, top: 10, right: 90, bottom: 42 })
    };
  }
  const card = {
    innerText: text,
    textContent: text,
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    setAttribute: (k, v) => attrs.set(k, String(v)),
    closest: (sel) => (sel.includes('remy-confirmation-card-v2') ? card : null),
    querySelector: (sel) => (btn && sel.includes('button') ? btn : null),
    querySelectorAll: (sel) => (btn && sel.includes('button') ? [btn] : [])
  };
  return { card, btn };
}

function loadReflexWithCards(cards) {
  const doc = {
    readyState: 'complete',
    querySelectorAll: (sel) => {
      if (sel.includes('remy-confirmation-card-v2') && sel.includes('button')) {
        return cards.map((c) => c.btn).filter((b) => b && !b.disabled && b.getAttribute('aria-disabled') !== 'true');
      }
      if (sel.includes('remy-confirmation-card-v2')) return cards.map((c) => c.card);
      return [];
    },
    querySelector: () => null
  };
  const win = {
    document: doc,
    getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    location: { href: 'https://gemini.google.com/app/test1234', pathname: '/app/test1234' }
  };
  const ctx = vm.createContext({
    window: win,
    document: doc,
    getComputedStyle: win.getComputedStyle,
    Date,
    Math,
    Set,
    Map,
    Array,
    Number,
    String,
    Boolean,
    RegExp,
    console
  });
  const src = fs.readFileSync(path.join(__dirname, '..', 'extension', 'reflex_core.js'), 'utf8');
  vm.runInContext(src, ctx, { filename: 'extension/reflex_core.js' });
  return win.__GeminiReflexCore;
}

async function testApprovedCardSuppressedFromSkips() {
  const c = makeCard({ hasPrimary: true, disabled: true, approved: true, text: 'Run bash ls' });
  const core = loadReflexWithCards([c]);
  const res = core.findConfirmCandidates({ attrPrefix: 'gaa', includeSkips: true });
  assert.strictEqual(res.targets.length, 0);
  assert.strictEqual(res.skips.length, 0, 'Already-approved card must not emit card_skipped');
}

async function testCompletedCardWithoutPrimaryButtonSuppressed() {
  const c = makeCard({ hasPrimary: false, text: 'Completed historical card' });
  const core = loadReflexWithCards([c]);
  const res = core.findConfirmCandidates({ attrPrefix: 'gaa', includeSkips: true });
  assert.strictEqual(res.targets.length, 0);
  assert.strictEqual(res.skips.length, 0, 'Historical card without primary button must not emit card_skipped');
}

async function testUnapprovedDisabledButtonStillEmitsCardSkipped() {
  const c = makeCard({ hasPrimary: true, disabled: true, approved: false, text: 'Flagged unsafe action' });
  const core = loadReflexWithCards([c]);
  const res = core.findConfirmCandidates({ attrPrefix: 'gaa', includeSkips: true });
  assert.strictEqual(res.targets.length, 0);
  assert.strictEqual(res.skips.length, 1);
  assert.strictEqual(res.skips[0].reason, 'button_disabled');
}

async function testInFlightApprovingAndRecentlyClickedSuppressed() {
  const c1 = makeCard({ hasPrimary: true, disabled: true, approved: false, text: 'In-flight approving card' });
  c1.card.setAttribute('data-gaa-approving', '1');
  const c2 = makeCard({ hasPrimary: true, disabled: true, approved: false, text: 'Recently clicked card' });
  c2.btn.setAttribute('data-gaa-clicked-ts', String(Date.now()));
  const core = loadReflexWithCards([c1, c2]);
  const res = core.findConfirmCandidates({ attrPrefix: 'gaa', includeSkips: true, cooldownMs: 5000 });
  assert.strictEqual(res.targets.length, 0);
  assert.strictEqual(res.skips.length, 0, 'In-flight approving or just-clicked disabled buttons must not emit card_skipped');
}

function makeEl({ opacity = '1', display = 'block', visibility = 'visible', pointerEvents = 'none', width = 16, height = 16, text = '', closestMap = {} } = {}) {
  const el = {
    nodeType: 1,
    isConnected: true,
    disabled: false,
    textContent: text,
    classList: { contains: () => false },
    parentElement: null,
    _style: { display, visibility, opacity, pointerEvents },
    closest: (sel) => {
      for (const [k, v] of Object.entries(closestMap)) {
        if (sel.includes(k)) return v;
      }
      return null;
    },
    getBoundingClientRect: () => ({ width, height, left: 0, top: 0, right: width, bottom: height })
  };
  return el;
}

function loadReflexWithDom({ responses = [], globalThinking = [], stopButtons = [] } = {}) {
  const doc = {
    readyState: 'complete',
    body: { nodeType: 1 },
    querySelectorAll: (sel) => {
      if (sel === 'model-response') return responses;
      if (sel.includes('send-button.stop')) return stopButtons;
      if (sel.includes('thinking-dots-animation')) return globalThinking;
      return [];
    },
    querySelector: () => null
  };
  const win = {
    document: doc,
    getComputedStyle: (el) => el._style || { display: 'block', visibility: 'visible', opacity: '1', pointerEvents: 'auto' },
    location: { href: 'https://gemini.google.com/app/test1234', pathname: '/app/test1234' }
  };
  const ctx = vm.createContext({
    window: win, document: doc, getComputedStyle: win.getComputedStyle,
    Date, Math, Set, Map, Array, Number, String, Boolean, RegExp, console
  });
  const src = fs.readFileSync(path.join(__dirname, '..', 'extension', 'reflex_core.js'), 'utf8');
  vm.runInContext(src, ctx, { filename: 'extension/reflex_core.js' });
  return win.__GeminiReflexCore;
}

function makeResponse({ thinkingEls = [], procHeader = null, actionBtns = [] } = {}) {
  return {
    nodeType: 1,
    isConnected: true,
    querySelectorAll: (sel) => {
      if (sel.includes('message-actions')) return actionBtns;
      if (sel.includes('bard-avatar[data-is-loading="true"]')) return thinkingEls;
      return [];
    },
    querySelector: (sel) => (sel.includes('processing-state') ? procHeader : null)
  };
}

async function testOpacityZeroSpinnerNotThinking() {
  const faded = makeEl({ opacity: '0', pointerEvents: 'none' });
  const mr = makeResponse({ thinkingEls: [faded] });
  const core = loadReflexWithDom({ responses: [mr] });
  assert.strictEqual(core.hasThinkingIndicator(), false, 'opacity:0 spinner must not report THINKING');
  assert.strictEqual(core.classifyDomActivity(false).domState, 'IDLE');
}

async function testHistoricalResponseSpinnerIgnored() {
  const staleTurn1 = makeEl({ opacity: '1' });
  const mr1 = makeResponse({ thinkingEls: [staleTurn1] });
  const mr2 = makeResponse({ thinkingEls: [], actionBtns: [makeEl({ opacity: '1' })] });
  const core = loadReflexWithDom({ responses: [mr1, mr2] });
  assert.strictEqual(core.hasThinkingIndicator(), false, 'stale spinner in earlier model-response must be ignored');
  assert.strictEqual(core.classifyDomActivity(false).domState, 'IDLE');
}

async function testCompletedLatestResponseSuppressesStaleThinking() {
  const staleAvatar = makeEl({ opacity: '1' });
  const staleProc = makeEl({ opacity: '1', text: 'Thinking...' });
  const copyBtn = makeEl({ opacity: '1', pointerEvents: 'auto' });
  const mr = makeResponse({ thinkingEls: [staleAvatar], procHeader: staleProc, actionBtns: [copyBtn] });

  const idleCore = loadReflexWithDom({ responses: [mr], stopButtons: [] });
  assert.strictEqual(idleCore.isResponseCompleted(mr), true);
  assert.strictEqual(idleCore.classifyDomActivity(false).domState, 'IDLE', 'completed latest response without stop button must be IDLE');

  const activeCore = loadReflexWithDom({ responses: [mr], stopButtons: [makeEl({ opacity: '1' })] });
  assert.strictEqual(activeCore.classifyDomActivity(false).domState, 'THINKING', 'stop button visible must keep THINKING active');

  const inProgressMr = makeResponse({ thinkingEls: [staleAvatar], actionBtns: [] });
  const runningCore = loadReflexWithDom({ responses: [inProgressMr], stopButtons: [] });
  assert.strictEqual(runningCore.classifyDomActivity(false).domState, 'THINKING', 'uncompleted latest response with visible spinner must remain THINKING');
}

async function testGlobalThinkingOutsideResponseStillDetected() {
  const mr1 = makeResponse({ actionBtns: [makeEl({ opacity: '1' })] });
  const outsideDots = makeEl({ opacity: '1' });
  const insideOldMrDots = makeEl({ opacity: '1', closestMap: { 'model-response': mr1 } });

  const activeCore = loadReflexWithDom({ responses: [mr1], globalThinking: [outsideDots] });
  assert.strictEqual(activeCore.classifyDomActivity(false).domState, 'THINKING', 'global thinking-dots outside model-response must report THINKING');

  const staleCore = loadReflexWithDom({ responses: [mr1], globalThinking: [insideOldMrDots] });
  assert.strictEqual(staleCore.classifyDomActivity(false).domState, 'IDLE', 'thinking-dots inside completed model-response must not bypass completion guard');
}

runHarnessTests([
  ['approved_card_suppressed_from_skips', testApprovedCardSuppressedFromSkips],
  ['completed_card_without_primary_button_suppressed', testCompletedCardWithoutPrimaryButtonSuppressed],
  ['unapproved_disabled_button_still_emits_card_skipped', testUnapprovedDisabledButtonStillEmitsCardSkipped],
  ['inflight_approving_and_recent_click_suppressed', testInFlightApprovingAndRecentlyClickedSuppressed],
  ['opacity_zero_spinner_not_thinking', testOpacityZeroSpinnerNotThinking],
  ['historical_response_spinner_ignored', testHistoricalResponseSpinnerIgnored],
  ['completed_latest_response_suppresses_stale_thinking', testCompletedLatestResponseSuppressesStaleThinking],
  ['global_thinking_outside_response_still_detected', testGlobalThinkingOutsideResponseStillDetected]
]);
