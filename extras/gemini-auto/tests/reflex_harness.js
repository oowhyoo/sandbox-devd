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

runHarnessTests([
  ['approved_card_suppressed_from_skips', testApprovedCardSuppressedFromSkips],
  ['completed_card_without_primary_button_suppressed', testCompletedCardWithoutPrimaryButtonSuppressed],
  ['unapproved_disabled_button_still_emits_card_skipped', testUnapprovedDisabledButtonStillEmitsCardSkipped],
  ['inflight_approving_and_recent_click_suppressed', testInFlightApprovingAndRecentlyClickedSuppressed]
]);
