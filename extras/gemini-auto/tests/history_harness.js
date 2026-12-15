'use strict';

const assert = require('assert');
const {
  createVirtualClock,
  createFakeChromeTabs,
  loadSwModule,
  runHarnessTests
} = require('./sw_vm_common');

function createHistoryHarness({ initialTabs = [] } = {}) {
  const clock = createVirtualClock(3_000_000);
  let authState = 'OK';
  let captchaHalt = false;
  const leasedTabIds = new Set();
  const leasedNormUrls = new Set();
  const poolRecs = new Map();
  let messageHandler = async (_tabId, payload) => ({ ok: true, echoedType: payload.type });

  const tabFake = createFakeChromeTabs({
    initialTabs,
    startId: 300,
    clock,
    onSendMessage: (tabId, payload) => messageHandler(tabId, payload)
  });
  const sandbox = loadSwModule('bg_history.js', { clock, chrome: { tabs: tabFake.api } });

  const ui = { enqueue: (_prio, fn) => Promise.resolve().then(fn) };
  const ctx = {
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => 1,
    isCaptchaHalt: () => captchaHalt,
    getAuthState: () => authState,
    isLeased: (id) => leasedTabIds.has(id),
    getLeasedNormUrls: () => [...leasedNormUrls],
    getPoolRec: (id) => poolRecs.get(id) || null,
    ensureTabInjected: async () => {}
  };

  const historyCtl = sandbox.self.GautoHistory.createHistoryController(ctx, ui);
  return {
    historyCtl,
    tabs: tabFake.tabs,
    leasedTabIds,
    leasedNormUrls,
    poolRecs,
    advance: clock.advance,
    setMessageHandler: (fn) => { messageHandler = fn; },
    setAuthState: (s) => { authState = s; },
    setCaptchaHalt: (v) => { captchaHalt = v; }
  };
}

async function testSingleConcurrencyBusyLock() {
  const h = createHistoryHarness({ initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: true }] });
  let releaseFirst = null;
  h.setMessageHandler(() => new Promise((resolve) => { releaseFirst = () => resolve({ ok: true, items: [] }); }));

  const firstPromise = h.historyCtl.handleRpc('history_list', {});
  await new Promise((r) => setImmediate(r));
  let busyErr = null;
  try {
    await h.historyCtl.handleRpc('history_export', { chat_id: 'abcd1234' });
  } catch (err) {
    busyErr = err;
  }
  assert(busyErr && busyErr.httpStatus === 409 && busyErr.code === 'ERR_HISTORY_BUSY', `Expected 409 ERR_HISTORY_BUSY, got ${busyErr}`);
  releaseFirst();
  const firstRes = await firstPromise;
  assert.strictEqual(firstRes.httpStatus, 200);
}

async function testActiveSessionGuardBlocksLiveAndInflightIntendedChats() {
  const h = createHistoryHarness({
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app/hubchat111', pinned: true },
      { id: 2, url: 'https://gemini.google.com/app/passive222', pinned: false },
      { id: 3, url: 'https://gemini.google.com/app', pinned: false },
      { id: 4, url: 'https://gemini.google.com/app/leased444', pinned: false }
    ]
  });
  // Tab 3 is mid-soft-sync on /app, but its pool record intendedUrl is inflight333!
  h.poolRecs.set(3, { intendedUrl: 'https://gemini.google.com/app/inflight333' });
  h.leasedTabIds.add(4);
  h.leasedNormUrls.add('https://gemini.google.com/app/leasedurl777');

  for (const protectedId of ['hubchat111', 'passive222', 'inflight333', 'leased444', 'leasedurl777']) {
    let caught = null;
    try {
      await h.historyCtl.handleRpc('history_delete', { chat_id: protectedId });
    } catch (err) {
      caught = err;
    }
    assert(
      caught && caught.httpStatus === 409 && caught.code === 'ERR_PROTECTED_CHAT',
      `Expected ERR_PROTECTED_CHAT for ${protectedId}, got ${caught}`
    );
  }

  // First export safe555 so the History Worker Tab itself is sitting on /app/safe555, then delete safe555 -> must NOT self-block!
  await h.historyCtl.handleRpc('history_export', { chat_id: 'safe5555' });
  const delOk = await h.historyCtl.handleRpc('history_delete', { chat_id: 'safe5555' });
  assert.strictEqual(delOk.httpStatus, 200);
}

async function testTabRemovedRecoveryAndScrollTimeoutForwarding() {
  const h = createHistoryHarness({ initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: true }] });
  let receivedOpts = null;
  h.setMessageHandler(async (_tabId, payload) => {
    receivedOpts = payload.opts;
    return { ok: true, chat_id: payload.opts?.chat_id, complete: true, turns: [] };
  });
  await h.historyCtl.handleRpc('history_export', { chat_id: 'longchat999', scroll_timeout_ms: 480000 });
  assert.strictEqual(receivedOpts.scroll_timeout_ms, 480000);

  const histTab = h.tabs.find((t) => h.historyCtl.isHistoryTab(t.id));
  assert(histTab, 'Expected dedicated history tab');
  const oldId = histTab.id;
  h.tabs.splice(h.tabs.findIndex((t) => t.id === oldId), 1);
  h.historyCtl.onTabRemoved(oldId);
  assert.strictEqual(h.historyCtl.isHistoryTab(oldId), false);

  await h.historyCtl.handleRpc('history_list', {});
  const newHistTab = h.tabs.find((t) => h.historyCtl.isHistoryTab(t.id));
  assert(newHistTab && newHistTab.id !== oldId, 'Should recreate history worker tab after removal');
}

async function testAuthCaptchaAndContentErrorPropagation() {
  const h = createHistoryHarness({ initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: true }] });
  h.setAuthState('AUTH_REQUIRED');
  let authErr = null;
  try { await h.historyCtl.handleRpc('history_list', {}); } catch (e) { authErr = e; }
  assert(authErr && authErr.httpStatus === 401 && authErr.code === 'ERR_AUTH_REQUIRED');

  h.setAuthState('OK');
  h.setCaptchaHalt(true);
  let capErr = null;
  try { await h.historyCtl.handleRpc('history_export', { chat_id: 'abcd1234' }); } catch (e) { capErr = e; }
  assert(capErr && capErr.httpStatus === 429 && capErr.code === 'ERR_CAPTCHA_CHALLENGE');

  h.setCaptchaHalt(false);
  h.setMessageHandler(async () => ({ ok: false, httpStatus: 404, code: 'ERR_CHAT_NOT_FOUND', message: 'missing chat' }));
  let contentErr = null;
  try { await h.historyCtl.handleRpc('history_delete', { chat_id: 'gone1234' }); } catch (e) { contentErr = e; }
  assert(contentErr && contentErr.httpStatus === 404 && contentErr.code === 'ERR_CHAT_NOT_FOUND');
}

runHarnessTests([
  ['single_concurrency_busy_lock', testSingleConcurrencyBusyLock],
  ['active_session_guard_blocks_live_and_inflight_intended_chats', testActiveSessionGuardBlocksLiveAndInflightIntendedChats],
  ['tab_removed_recovery_and_scroll_timeout_forwarding', testTabRemovedRecoveryAndScrollTimeoutForwarding],
  ['auth_captcha_and_content_error_propagation', testAuthCaptchaAndContentErrorPropagation]
]);
