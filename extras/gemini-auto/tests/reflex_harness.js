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
    hasAttribute: (k) => attrs.has(k),
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    setAttribute: (k, v) => attrs.set(k, String(v)),
    removeAttribute: (k) => attrs.delete(k),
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
    querySelector: () => null,
    addEventListener() {},
    removeEventListener() {}
  };
  const win = {
    document: doc,
    addEventListener() {},
    removeEventListener() {},
    getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    location: { href: 'https://gemini.google.com/app/test1234', pathname: '/app/test1234' }
  };
  const ctx = vm.createContext({
    window: win,
    document: doc,
    location: win.location,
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

function loadReflexMountHarness({ card, btn, clock }) {
  const timers = [];
  let nextId = 1;
  const doc = {
    readyState: 'complete',
    body: { nodeType: 1 },
    documentElement: { nodeType: 1, dataset: {} },
    querySelectorAll: (sel) => {
      if (sel.includes('remy-confirmation-card-v2') && sel.includes('button')) return [btn];
      if (sel.includes('remy-confirmation-card-v2')) return [card];
      return [];
    },
    querySelector: () => null
  };
  doc.body.appendChild = () => {};
  doc.documentElement.appendChild = () => {};
  doc.getElementById = () => null;
  doc.createElement = () => ({ id: '', style: {}, textContent: '', remove() {}, appendChild() {}, setAttribute() {} });
  doc.addEventListener = () => {};
  doc.removeEventListener = () => {};
  const win = {
    document: doc,
    addEventListener() {},
    removeEventListener() {},
    getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1', pointerEvents: 'auto' }),
    location: { href: 'https://gemini.google.com/app/test1234', pathname: '/app/test1234' },
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.push({ id, fn, delay: Number(ms || 0), runAt: clock.now() + Number(ms || 0), cleared: false });
      return id;
    },
    clearTimeout(id) {
      const t = timers.find((x) => x.id === id);
      if (t) t.cleared = true;
    },
    setInterval: () => 999,
    clearInterval: () => {},
    MutationObserver: class { observe() {} disconnect() {} }
  };
  const ctx = vm.createContext({
    window: win,
    document: doc,
    location: win.location,
    getComputedStyle: win.getComputedStyle,
    setTimeout: win.setTimeout,
    clearTimeout: win.clearTimeout,
    setInterval: win.setInterval,
    clearInterval: win.clearInterval,
    MutationObserver: win.MutationObserver,
    Date: clock.FakeDate,
    performance: { now: () => clock.now() },
    Math, Set, Map, Array, Number, String, Boolean, RegExp, console
  });
  const src = fs.readFileSync(path.join(__dirname, '..', 'extension', 'reflex_core.js'), 'utf8');
  vm.runInContext(src, ctx, { filename: 'extension/reflex_core.js' });
  return {
    core: win.__GeminiReflexCore,
    timers,
    flushDue() {
      while (true) {
        const due = timers.filter((t) => !t.cleared && t.runAt <= clock.now()).sort((a, b) => a.runAt - b.runAt);
        if (due.length === 0) break;
        const next = due[0];
        next.cleared = true;
        next.fn();
      }
    }
  };
}

function makeCollapsedCard({ revealAfterExpand = true } = {}) {
  const attrs = new Map();
  const bAttrs = new Map();
  let visible = false;
  let toggleClicks = 0;
  let allowClicks = 0;
  const toggleBtn = {
    isConnected: true,
    closest: () => null,
    contains: () => false,
    getAttribute: (k) => (k === 'aria-expanded' ? (visible ? 'true' : 'false') : null),
    click: () => { toggleClicks += 1; }
  };
  const btn = {
    disabled: false,
    parentElement: null,
    hasAttribute: (k) => bAttrs.has(k),
    removeAttribute: (k) => bAttrs.delete(k),
    dispatchEvent: () => true,
    isConnected: true,
    innerText: 'Allow',
    textContent: 'Allow',
    hasAttribute: (k) => bAttrs.has(k),
    getAttribute: (k) => (bAttrs.has(k) ? bAttrs.get(k) : null),
    setAttribute: (k, v) => bAttrs.set(k, String(v)),
    removeAttribute: (k) => bAttrs.delete(k),
    dispatchEvent: () => true,
    closest: (sel) => (sel.includes('remy-confirmation-card-v2') ? card : null),
    getBoundingClientRect: () => (visible ? { width: 80, height: 32, left: 10, top: 10, right: 90, bottom: 42 } : { width: 0, height: 0, left: 0, top: 0, right: 0, bottom: 0 }),
    click: () => { allowClicks += 1; }
  };
  const card = {
    isConnected: true,
    parentElement: null,
    hasAttribute: (k) => attrs.has(k),
    removeAttribute: (k) => attrs.delete(k),
    contains: (el) => el === card || el === btn || el === toggleBtn,
    innerText: 'Run command',
    textContent: 'Run command',
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    setAttribute: (k, v) => attrs.set(k, String(v)),
    closest: (sel) => (sel.includes('remy-confirmation-card-v2') ? card : null),
    querySelector: (sel) => {
      if (sel.includes('aria-expanded="false"')) return toggleBtn;
      if (sel.includes('button')) return btn;
      return null;
    },
    querySelectorAll: (sel) => (sel.includes('aria-expanded="false"') ? (visible ? [] : [toggleBtn]) : (sel.includes('button') ? [btn] : []))
  };
  return {
    card, btn, toggleBtn,
    reveal() { if (revealAfterExpand) visible = true; },
    getToggleClicks: () => toggleClicks,
    getAllowClicks: () => allowClicks
  };
}

async function testCollapsedCardPostExpandRescanClicksAfterReflow() {
  const { createVirtualClock } = require('./sw_vm_common');
  const clock = createVirtualClock(6_000_000);
  const c = makeCollapsedCard({ revealAfterExpand: true });
  const h = loadReflexMountHarness({ card: c.card, btn: c.btn, clock });
  const skips = [];
  const ctl = h.core.mount({
    enabled: true,
    attrPrefix: 'gaa',
    delayMs: 0,
    onCardSkipped: (ev) => skips.push(ev)
  });

  // Initial scan: button rect is 0x0 -> expands collapsed card and schedules 150ms & 600ms rescans
  ctl.scanNow();
  assert.strictEqual(c.getToggleClicks(), 1, 'Expected expandCollapsedCard to click collapsed toggle');
  assert.strictEqual(c.getAllowClicks(), 0);
  assert.strictEqual(skips.length, 1);
  assert.strictEqual(skips[0].reason, 'button_not_visible');
  assert.strictEqual(skips[0].rescanPending, true, 'Initial skip must report rescanPending=true');
  const scheduledDelays = h.timers.filter((t) => !t.cleared).map((t) => t.delay).sort((a, b) => a - b);
  assert.deepStrictEqual(scheduledDelays, [150, 600], 'Expected deduplicated 150ms and 600ms post-expand rescans');

  // Layout reflow completes at +100ms without any DOM mutation; 150ms rescan clicks Allow automatically
  clock.advance(100);
  c.reveal();
  clock.advance(50);
  h.flushDue();
  assert.strictEqual(c.getAllowClicks(), 1, 'Expected 150ms post-expand rescan to click Allow after reflow');

  // 600ms timer must not double-click
  clock.advance(500);
  h.flushDue();
  assert.strictEqual(c.getAllowClicks(), 1, 'Must not double-click on 600ms rescan');
  ctl.destroy();
}

async function testCollapsedCardPostExpandRescanRespectsCooldownWhenStillInvisible() {
  const { createVirtualClock } = require('./sw_vm_common');
  const clock = createVirtualClock(7_000_000);
  const c = makeCollapsedCard({ revealAfterExpand: false });
  const h = loadReflexMountHarness({ card: c.card, btn: c.btn, clock });
  const skips = [];
  const ctl = h.core.mount({
    enabled: true,
    attrPrefix: 'gaa',
    onCardSkipped: (ev) => skips.push(ev)
  });

  ctl.scanNow();
  assert.strictEqual(c.getToggleClicks(), 1);
  // Advance past both 150ms and 600ms while button stays invisible
  clock.advance(150);
  h.flushDue();
  clock.advance(450);
  h.flushDue();
  assert.strictEqual(h.timers.length, 2, 'Per-card 5s expand cooldown must prevent scheduling more than the initial 150ms and 600ms rescans');
  assert.strictEqual(h.timers.filter((t) => !t.cleared).length, 0, 'No dangling timers after 600ms rescan completes');
  assert.strictEqual(skips[skips.length - 1].rescanPending, false, 'Final skip after 600ms must report rescanPending=false');
  ctl.destroy();
}

runHarnessTests([
  ['approved_card_suppressed_from_skips', testApprovedCardSuppressedFromSkips],
  ['completed_card_without_primary_button_suppressed', testCompletedCardWithoutPrimaryButtonSuppressed],
  ['unapproved_disabled_button_still_emits_card_skipped', testUnapprovedDisabledButtonStillEmitsCardSkipped],
  ['inflight_approving_and_recent_click_suppressed', testInFlightApprovingAndRecentlyClickedSuppressed],
  ['opacity_zero_spinner_not_thinking', testOpacityZeroSpinnerNotThinking],
  ['historical_response_spinner_ignored', testHistoricalResponseSpinnerIgnored],
  ['completed_latest_response_suppresses_stale_thinking', testCompletedLatestResponseSuppressesStaleThinking],
  ['global_thinking_outside_response_still_detected', testGlobalThinkingOutsideResponseStillDetected],
  ['collapsed_card_post_expand_rescan_clicks_after_reflow', testCollapsedCardPostExpandRescanClicksAfterReflow],
  ['collapsed_card_post_expand_rescan_respects_cooldown_when_still_invisible', testCollapsedCardPostExpandRescanRespectsCooldownWhenStillInvisible]
]);
