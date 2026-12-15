'use strict';

const assert = require('assert');
const {
  createVirtualClock,
  createFakeChromeTabs,
  loadSwModule,
  runHarnessTests
} = require('./sw_vm_common');

function createLeaseHarness() {
  const clock = createVirtualClock(2_000_000);
  let authState = 'OK';
  let captchaHalt = false;
  const poolRecs = new Map();
  const sessionStore = { gautoLeases: {} };
  const events = [];
  let actuateBehavior = () => ({ ok: true, respCountBefore: 0, baselineModeId: '797f3d0293f288ad' });
  let hubBaselineModeId = '797f3d0293f288ad';

  const tabFake = createFakeChromeTabs({
    initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', title: 'Google Gemini', pinned: true, active: false }],
    startId: 200,
    clock,
    onSendMessage: async (tabId, payload) => {
      if (payload.type === 'LEASE_WAIT_COMPOSER') return { ok: true };
      if (payload.type === 'LEASE_READ_BASELINE_MODE') return { baselineModeId: hubBaselineModeId };
      if (payload.type === 'LEASE_RESTORE_MODE') return { ok: true };
      if (payload.type === 'LEASE_ACTUATE_TURN') {
        const res = await actuateBehavior(tabId, payload.spec);
        const t = tabFake.tabs.find((x) => x.id === tabId);
        if (t && res?.ok && t.url.endsWith('/app')) {
          t.url = `https://gemini.google.com/app/chat_for_${tabId}`;
        }
        return res;
      }
      if (payload.type === 'LEASE_GET_SNAPSHOT') {
        const t = tabFake.tabs.find((x) => x.id === tabId);
        const rec = poolRecs.get(tabId) || {};
        return {
          ok: true,
          report: {
            url: t ? t.url : '',
            title: t ? t.title : '',
            turnSeq: rec.turnSeq || 1,
            phase: rec.phase || 'IDLE',
            respCount: rec.respCount || 0,
            isGenerating: Boolean(rec.isGenerating),
            anyPendingCard: Boolean(rec.anyPendingCard),
            latestResponse: rec.latestResponse || ''
          }
        };
      }
      if (payload.type === 'LEASE_STOP') return { ok: true, stopped: true };
      return { ok: true };
    }
  });

  const chrome = {
    storage: {
      session: {
        async get(defaults) {
          return { ...defaults, gautoLeases: JSON.parse(JSON.stringify(sessionStore.gautoLeases || {})) };
        },
        async set(obj) {
          if (obj.gautoLeases !== undefined) {
            sessionStore.gautoLeases = JSON.parse(JSON.stringify(obj.gautoLeases));
          }
        }
      }
    },
    tabs: tabFake.api
  };

  const sandbox = loadSwModule('bg_lease.js', { clock, chrome });

  const ui = { enqueue: (_prio, fn) => Promise.resolve().then(fn) };
  const ctx = {
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => 1,
    isCaptchaHalt: () => captchaHalt,
    getAuthState: () => authState,
    getPoolRec: (tabId) => poolRecs.get(tabId) || null,
    onContentReport: (tab, _docId, report) => {
      const prev = poolRecs.get(tab.id) || { activeStreams: new Set(), lastClickTs: 0, awaitingNewDocFrom: '' };
      poolRecs.set(tab.id, { ...prev, ...report });
    },
    emitEvent: (kind, fields = {}) => events.push({ kind, fields }),
    markDirty: () => {},
    ensureTabInjected: async () => {}
  };

  const leaseCtl = sandbox.self.GautoLease.createLeaseController(ctx, ui);
  return {
    leaseCtl,
    tabs: tabFake.tabs,
    poolRecs,
    sessionStore,
    events,
    sentTabMessages: tabFake.sentMessages,
    advance: clock.advance,
    now: clock.now,
    setActuateBehavior: (fn) => { actuateBehavior = fn; },
    setAuthState: (s) => { authState = s; },
    setCaptchaHalt: (v) => { captchaHalt = v; }
  };
}

async function testCapacityAndIdempotency() {
  const h = createLeaseHarness();
  const [r1, r2] = await Promise.all([
    h.leaseCtl.handleRpc('create_lease', { prompt: 'Task A', difficulty: 'hard', request_id: 'idem-1' }),
    h.leaseCtl.handleRpc('create_lease', { prompt: 'Task A', difficulty: 'hard', request_id: 'idem-1' })
  ]);
  assert.strictEqual(r1.data.lease_id, r2.data.lease_id, 'Concurrent create_lease with same request_id must coalesce');
  assert.strictEqual(h.leaseCtl.getActiveCount(), 1);

  for (let i = 2; i <= 5; i++) {
    await h.leaseCtl.handleRpc('create_lease', { prompt: `Task ${i}`, difficulty: 'standard' });
  }
  assert.strictEqual(h.leaseCtl.getActiveCount(), 5);

  let capErr = null;
  try {
    await h.leaseCtl.handleRpc('create_lease', { prompt: 'Task 6', difficulty: 'simple' });
  } catch (err) {
    capErr = err;
  }
  assert(capErr && capErr.httpStatus === 429 && capErr.code === 'ERR_LEASE_CAPACITY', `Expected 429 ERR_LEASE_CAPACITY, got ${capErr}`);
}

async function testHubModeRestoredEvenOnActuationFailure() {
  const h = createLeaseHarness();
  h.setActuateBehavior(() => ({ ok: false, code: 'ERR_COMPOSER_LOCKED' }));
  let errCaught = null;
  try {
    await h.leaseCtl.handleRpc('create_lease', { prompt: 'Carbon job', difficulty: 'hard' });
  } catch (err) {
    errCaught = err;
  }
  assert(errCaught && errCaught.httpStatus === 502, 'Expected 502 actuation failure');
  assert.strictEqual(h.leaseCtl.getActiveCount(), 0, 'Failed create_lease must roll back lease slot and close tab');
  const restoreMsgs = h.sentTabMessages.filter((m) => m.tabId === 1 && m.payload.type === 'LEASE_RESTORE_MODE');
  assert.strictEqual(restoreMsgs.length, 1, 'Hub baseline mode must be restored even when actuation fails');
  assert.strictEqual(restoreMsgs[0].payload.modeId, '797f3d0293f288ad');
}

async function testTurnCompletionPostClickQuietGuardAndRelease() {
  const h = createLeaseHarness();
  const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Implement feature', difficulty: 'standard' });
  const lid = created.data.lease_id;
  const tabId = Number(created.data.target_id);

  // Drive transient RUNNING frame before approval click and final COMPLETED frame
  h.poolRecs.set(tabId, {
    url: `https://gemini.google.com/app/chat_for_${tabId}`,
    title: 'Worker Chat',
    awaitingNewDocFrom: '',
    turnSeq: 1,
    phase: 'RUNNING',
    respCount: 0,
    isGenerating: true,
    anyPendingCard: true,
    activeStreams: new Set(['req-1']),
    lastClickTs: 0,
    latestResponse: ''
  });
  h.leaseCtl.onLeaseReport(tabId, h.poolRecs.get(tabId));
  h.advance(1500);

  h.poolRecs.set(tabId, {
    url: `https://gemini.google.com/app/chat_for_${tabId}`,
    title: 'Worker Chat',
    awaitingNewDocFrom: '',
    turnSeq: 1,
    phase: 'COMPLETED',
    respCount: 1,
    isGenerating: false,
    anyPendingCard: false,
    activeStreams: new Set(),
    lastClickTs: h.now() - 4000,
    latestResponse: 'All tests green.'
  });
  h.leaseCtl.onLeaseReport(tabId, h.poolRecs.get(tabId));
  h.advance(2000);

  // Only 6s since last approval click (< 10s quiet window) -> still RUNNING
  const mid = await h.leaseCtl.handleRpc('get_lease', { lease_id: lid });
  assert.strictEqual(mid.data.lease.status, 'RUNNING', 'Must stay RUNNING inside 10s post-click quiet guard');

  // Advance past 10s post-click quiet window -> TURN_COMPLETED
  h.advance(6000);
  const done = await h.leaseCtl.handleRpc('get_lease', { lease_id: lid });
  assert.strictEqual(done.data.lease.status, 'TURN_COMPLETED');
  assert.strictEqual(done.data.lease.latest_response, 'All tests green.');

  const rel = await h.leaseCtl.handleRpc('release_lease', { lease_id: lid });
  assert.strictEqual(rel.data.ok, true);
  assert.strictEqual(h.leaseCtl.getActiveCount(), 0);
  assert(h.events.some((e) => e.kind === 'lease_released' && e.fields.lease_id === lid));
}

async function testRehydrateRecoversPendingTurnAndPrunesDeadTabs() {
  const h = createLeaseHarness();
  h.tabs.push({ id: 250, url: 'https://gemini.google.com/app/live_worker', title: 'Live Worker', pinned: false, active: false });
  h.poolRecs.set(250, { turnSeq: 2, phase: 'RUNNING', respCount: 1, activeStreams: new Set() });
  h.sessionStore.gautoLeases = {
    ls_live: {
      leaseId: 'ls_live', tabId: 250, chatUrl: 'https://gemini.google.com/app/live_worker',
      difficulty: 'hard', turnSeq: 1, pendingTurnSeq: 2, dispatching: true
    },
    ls_dead: {
      leaseId: 'ls_dead', tabId: 999, chatUrl: 'https://gemini.google.com/app/dead_worker',
      difficulty: 'simple', turnSeq: 1, pendingTurnSeq: 0, dispatching: false
    }
  };
  await h.leaseCtl.rehydrate();
  assert.strictEqual(h.leaseCtl.getActiveCount(), 1, 'Dead tab lease must be pruned during rehydrate');
  const listed = await h.leaseCtl.handleRpc('list_leases', {});
  assert.strictEqual(listed.data.leases.length, 1);
  assert.strictEqual(listed.data.leases[0].lease_id, 'ls_live');
  assert.strictEqual(listed.data.leases[0].turn_seq, 2, 'pendingTurnSeq confirmed by snapshot must commit on rehydrate');
}

runHarnessTests([
  ['capacity_and_idempotency', testCapacityAndIdempotency],
  ['hub_mode_restored_even_on_actuation_failure', testHubModeRestoredEvenOnActuationFailure],
  ['turn_completion_post_click_quiet_guard_and_release', testTurnCompletionPostClickQuietGuardAndRelease],
  ['rehydrate_recovers_pending_turn_and_prunes_dead_tabs', testRehydrateRecoversPendingTurnAndPrunesDeadTabs]
]);
