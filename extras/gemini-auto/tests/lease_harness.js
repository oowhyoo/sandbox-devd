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
  let tabCaptchaConfirmedFn = () => true;
  const poolRecs = new Map();
  const sessionStore = { gautoLeases: {} };
  const events = [];
  const diags = [];
  let autoNavigateOnActuate = true;
  let actuateBehavior = () => ({ ok: true, respCountBefore: 0, baselineModeId: '797f3d0293f288ad' });
  let hubBaselineModeId = '797f3d0293f288ad';
  let waitAttachmentsBehavior = (_tabId, payload) => ({ ok: true, count: (payload.baselineCount || 0) + (payload.expectedCount || 0) });
  let fileInputNodeId = 42;
  const cdpCalls = [];
  const opLog = [];
  let claimWarmBehavior = () => null;
  let warmReplenishCalls = 0;
  let waitComposerBehavior = () => ({ ok: true });

  const tabFake = createFakeChromeTabs({
    initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', title: 'Google Gemini', pinned: true, active: false }],
    startId: 200,
    clock,
    onSendMessage: async (tabId, payload) => {
      opLog.push({ kind: 'tabMsg', tabId, type: payload.type });
      if (payload.type === 'LEASE_WAIT_COMPOSER') return waitComposerBehavior(tabId, payload);
      if (payload.type === 'LEASE_PREPARE_UPLOAD') return { ok: true, baselineCount: 0, hasInput: fileInputNodeId > 0 };
      if (payload.type === 'LEASE_WAIT_ATTACHMENTS') return waitAttachmentsBehavior(tabId, payload);
      if (payload.type === 'LEASE_READ_BASELINE_MODE') return { baselineModeId: hubBaselineModeId };
      if (payload.type === 'LEASE_RESTORE_MODE') return { ok: true };
      if (payload.type === 'LEASE_ACTUATE_TURN') {
        const res = await actuateBehavior(tabId, payload.spec);
        const t = tabFake.tabs.find((x) => x.id === tabId);
        if (autoNavigateOnActuate && t && res?.ok && t.url.endsWith('/app')) {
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
            turnSeq: rec.turnSeq !== undefined ? rec.turnSeq : 1,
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
    tabs: tabFake.api,
    debugger: {
      async attach(target, version) {
        cdpCalls.push({ op: 'attach', tabId: target.tabId, version });
        opLog.push({ kind: 'cdp', tabId: target.tabId, op: 'attach' });
      },
      async sendCommand(target, method, params) {
        cdpCalls.push({ op: 'sendCommand', tabId: target.tabId, method, params });
        opLog.push({ kind: 'cdp', tabId: target.tabId, op: method });
        if (method === 'DOM.getDocument') return { root: { nodeId: 1 } };
        if (method === 'DOM.querySelector') return { nodeId: fileInputNodeId };
        if (method === 'DOM.setFileInputFiles') return {};
        return {};
      },
      async detach(target) {
        cdpCalls.push({ op: 'detach', tabId: target.tabId });
        opLog.push({ kind: 'cdp', tabId: target.tabId, op: 'detach' });
      }
    }
  };

  const sandbox = loadSwModule(['bg_lease_guard.js', 'bg_lease.js'], { clock, chrome });

  const ui = { enqueue: (_prio, fn) => Promise.resolve().then(fn) };
  const ctx = {
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => 1,
    isCaptchaHalt: () => captchaHalt,
    getAuthState: () => authState,
    isTabCaptchaConfirmed: (tabId, now) => tabCaptchaConfirmedFn(tabId, now),
    getPoolRec: (tabId) => poolRecs.get(tabId) || null,
    onContentReport: (tab, _docId, report) => {
      const prev = poolRecs.get(tab.id) || { activeStreams: new Set(), lastClickTs: 0, awaitingNewDocFrom: '' };
      poolRecs.set(tab.id, { ...prev, ...report });
    },
    claimWarmTab: () => claimWarmBehavior(),
    scheduleWarmReplenish: () => { warmReplenishCalls += 1; },
    emitEvent: (kind, fields = {}) => events.push({ kind, fields }),
    emitDiag: (kind, severity = 'warn', fields = {}) => diags.push({ kind, severity, fields }),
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
    diags,
    cdpCalls,
    opLog,
    sentTabMessages: tabFake.sentMessages,
    advance: clock.advance,
    now: clock.now,
    setTabCaptchaConfirmed: (fn) => { tabCaptchaConfirmedFn = typeof fn === 'function' ? fn : () => Boolean(fn); },
    setAutoNavigateOnActuate: (v) => { autoNavigateOnActuate = Boolean(v); },
    setActuateBehavior: (fn) => { actuateBehavior = fn; },
    setWaitAttachmentsBehavior: (fn) => { waitAttachmentsBehavior = fn; },
    setFileInputNodeId: (id) => { fileInputNodeId = id; },
    setClaimWarmBehavior: (fn) => { claimWarmBehavior = fn; },
    setWaitComposerBehavior: (fn) => { waitComposerBehavior = fn; },
    getWarmReplenishCalls: () => warmReplenishCalls,
    setAuthState: (s) => { authState = s; },
    setCaptchaHalt: (v) => { captchaHalt = v; }
  };
}

async function testCapacityAndIdempotency() {
  const h = createLeaseHarness();
  const [r1, r2] = await Promise.all([
    h.leaseCtl.handleRpc('create_lease', { prompt: 'Task A', model: 'carbon', request_id: 'idem-1' }),
    h.leaseCtl.handleRpc('create_lease', { prompt: 'Task A', model: 'carbon', request_id: 'idem-1' })
  ]);
  assert.strictEqual(r1.data.lease_id, r2.data.lease_id, 'Concurrent create_lease with same request_id must coalesce');
  assert.strictEqual(h.leaseCtl.getActiveCount(), 1);

  for (let i = 2; i <= 5; i++) {
    await h.leaseCtl.handleRpc('create_lease', { prompt: `Task ${i}`, model: 'neon' });
  }
  assert.strictEqual(h.leaseCtl.getActiveCount(), 5);

  let capErr = null;
  try {
    await h.leaseCtl.handleRpc('create_lease', { prompt: 'Task 6', model: 'helium' });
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
    await h.leaseCtl.handleRpc('create_lease', { prompt: 'Carbon job', model: 'carbon' });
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
  const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Implement feature', model: 'neon' });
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
      model: 'carbon', turnSeq: 1, pendingTurnSeq: 2, dispatching: true
    },
    ls_dead: {
      leaseId: 'ls_dead', tabId: 999, chatUrl: 'https://gemini.google.com/app/dead_worker',
      model: 'helium', turnSeq: 1, pendingTurnSeq: 0, dispatching: false
    }
  };
  await h.leaseCtl.rehydrate();
  assert.strictEqual(h.leaseCtl.getActiveCount(), 1, 'Dead tab lease must be pruned during rehydrate');
  const listed = await h.leaseCtl.handleRpc('list_leases', {});
  assert.strictEqual(listed.data.leases.length, 1);
  assert.strictEqual(listed.data.leases[0].lease_id, 'ls_live');
  assert.strictEqual(listed.data.leases[0].turn_seq, 2, 'pendingTurnSeq confirmed by snapshot must commit on rehydrate');
}

async function testAttachValidationCapacityAndHaltGuards() {
  const h = createLeaseHarness();
  const tabsBefore = h.tabs.length;
  for (const bad of ['https://gemini.google.com/u/1/app/abc123', 'https://evil.com/app/abc123', 'https://gemini.google.com/app', 'not-a-url']) {
    let err = null;
    try {
      await h.leaseCtl.handleRpc('attach_lease', { chat_url: bad });
    } catch (e) {
      err = e;
    }
    assert(err && err.httpStatus === 400 && err.code === 'ERR_INVALID_CHAT_URL', `Expected 400 ERR_INVALID_CHAT_URL for ${bad}, got ${err}`);
  }
  assert.strictEqual(h.tabs.length, tabsBefore, 'Invalid attach URLs must open zero tabs');

  h.setAuthState('AUTH_REQUIRED');
  let authErr = null;
  try {
    await h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_auth' });
  } catch (e) {
    authErr = e;
  }
  assert(authErr && authErr.httpStatus === 503 && authErr.code === 'ERR_AUTH_REQUIRED', `Expected 503 ERR_AUTH_REQUIRED, got ${authErr}`);
  h.setAuthState('OK');

  h.setCaptchaHalt(true);
  let capHaltErr = null;
  try {
    await h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_cap' });
  } catch (e) {
    capHaltErr = e;
  }
  assert(capHaltErr && capHaltErr.httpStatus === 503 && capHaltErr.code === 'ERR_CAPTCHA_HALT', `Expected 503 ERR_CAPTCHA_HALT, got ${capHaltErr}`);
  h.setCaptchaHalt(false);

  for (let i = 1; i <= 5; i++) {
    await h.leaseCtl.handleRpc('attach_lease', { chat_url: `https://gemini.google.com/app/cap_${i}` });
  }
  let capErr = null;
  try {
    await h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/cap_6' });
  } catch (e) {
    capErr = e;
  }
  assert(capErr && capErr.httpStatus === 429 && capErr.code === 'ERR_LEASE_CAPACITY', `Expected 429 ERR_LEASE_CAPACITY, got ${capErr}`);
}

async function testAttachPromotesPassiveTabOpensNewAndGuardsDuplicate() {
  const h = createLeaseHarness();
  h.tabs.push({ id: 300, url: 'https://gemini.google.com/app/chat_existing', title: 'Existing Chat', pinned: false, active: false });
  h.poolRecs.set(300, {
    url: 'https://gemini.google.com/app/chat_existing',
    title: 'Existing Chat',
    awaitingNewDocFrom: '',
    turnSeq: 0,
    phase: 'COMPLETED',
    respCount: 2,
    isGenerating: false,
    anyPendingCard: false,
    activeStreams: new Set(),
    lastClickTs: 0,
    latestResponse: 'Prior answer ready.'
  });
  const tabsAfterSeed = h.tabs.length;

  const [a1, a2] = await Promise.all([
    h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_existing', request_id: 'att-1' }),
    h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_existing', request_id: 'att-1' })
  ]);
  assert.strictEqual(a1.httpStatus, 201);
  assert.strictEqual(a1.data.lease_id, a2.data.lease_id, 'Concurrent attach_lease with same request_id must coalesce');
  assert.strictEqual(a1.data.target_id, '300', 'Must promote existing passive guard tab');
  assert.strictEqual(a1.data.chat_url, 'https://gemini.google.com/app/chat_existing');
  assert.strictEqual(a1.data.status, 'TURN_COMPLETED');
  assert.strictEqual(a1.data.latest_response, 'Prior answer ready.');
  assert.strictEqual(h.tabs.length, tabsAfterSeed, 'Promoting passive tab must open zero new tabs');

  const waitMsgs = h.sentTabMessages.filter((m) => m.tabId === 300 && m.payload.type === 'LEASE_WAIT_COMPOSER');
  assert.strictEqual(waitMsgs.length, 1);
  assert.strictEqual(waitMsgs[0].payload.requireTaskToggle, false, 'Attach must not toggle Task mode');

  const got = await h.leaseCtl.handleRpc('get_lease', { lease_id: a1.data.lease_id });
  assert.strictEqual(got.data.lease.turn_seq, 0);
  assert.strictEqual(got.data.lease.latest_response, 'Prior answer ready.');

  let dupErr = null;
  try {
    await h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_existing' });
  } catch (e) {
    dupErr = e;
  }
  assert(dupErr && dupErr.httpStatus === 409 && dupErr.code === 'ERR_ALREADY_LEASED', `Expected 409 ERR_ALREADY_LEASED, got ${dupErr}`);
  assert.strictEqual(dupErr.existingLeaseId, a1.data.lease_id);

  // Open new tab when no passive tab exists on that URL
  const b = await h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_new' });
  assert.strictEqual(b.httpStatus, 201);
  assert.strictEqual(b.data.chat_url, 'https://gemini.google.com/app/chat_new');
  assert.strictEqual(h.tabs.length, tabsAfterSeed + 1, 'New tab must be opened when URL not already open');

  // Releasing adopted passive tab must preserve it; releasing newly created tab must close it
  const relA = await h.leaseCtl.handleRpc('release_lease', { lease_id: a1.data.lease_id });
  assert.strictEqual(relA.data.tab_preserved, true, 'Adopted passive tab must be preserved on release');
  assert(h.tabs.some((t) => t.id === 300), 'Original passive tab 300 must remain open after release');
  const relB = await h.leaseCtl.handleRpc('release_lease', { lease_id: b.data.lease_id });
  assert.strictEqual(relB.data.tab_preserved, false, 'Newly created attach tab must close on release');
  assert(!h.tabs.some((t) => t.id === Number(b.data.target_id)), 'Created attach tab must be closed on release');

  // Idle reclamation of an adopted passive tab must also preserve the tab
  const a3 = await h.leaseCtl.handleRpc('attach_lease', { chat_url: 'https://gemini.google.com/app/chat_existing', idle_timeout_sec: 60 });
  h.advance(70000);
  const swept = await h.leaseCtl.sweepIdleLeases(h.now());
  assert(swept.includes(a3.data.lease_id), 'Adopted passive lease must still be reclaimed on idle timeout');
  assert(h.tabs.some((t) => t.id === 300), 'Original passive tab 300 must remain open after idle reclamation');
}

async function testIdleLeaseReclamationAndActiveImmunity() {
  const h = createLeaseHarness();
  const cIdle = await h.leaseCtl.handleRpc('create_lease', {
    prompt: 'Idle job',
model: 'neon',
    idle_timeout_sec: 120
  });
  const cRun = await h.leaseCtl.handleRpc('create_lease', {
    prompt: 'Running job',
model: 'neon',
    idle_timeout_sec: 120
  });
  const cCard = await h.leaseCtl.handleRpc('create_lease', {
    prompt: 'Pending card job',
model: 'neon',
    idle_timeout_sec: 120
  });
  const lidIdle = cIdle.data.lease_id;
  const tabIdle = Number(cIdle.data.target_id);
  const lidRun = cRun.data.lease_id;
  const tabRun = Number(cRun.data.target_id);
  const lidCard = cCard.data.lease_id;
  const tabCard = Number(cCard.data.target_id);

  // Mark idle lease as completed (past 10s quiet guard)
  h.poolRecs.set(tabIdle, {
    url: `https://gemini.google.com/app/chat_for_${tabIdle}`,
    title: 'Idle Chat',
    awaitingNewDocFrom: '',
    turnSeq: 1,
    phase: 'COMPLETED',
    respCount: 1,
    isGenerating: false,
    anyPendingCard: false,
    activeStreams: new Set(),
    lastClickTs: h.now() - 20000,
    latestResponse: 'Done.'
  });
  h.leaseCtl.onLeaseReport(tabIdle, h.poolRecs.get(tabIdle));

  // Mark running lease as actively generating
  h.poolRecs.set(tabRun, {
    url: `https://gemini.google.com/app/chat_for_${tabRun}`,
    title: 'Running Chat',
    awaitingNewDocFrom: '',
    turnSeq: 1,
    phase: 'RUNNING',
    respCount: 0,
    isGenerating: true,
    anyPendingCard: false,
    activeStreams: new Set(['s-1']),
    lastClickTs: 0,
    latestResponse: ''
  });
  h.leaseCtl.onLeaseReport(tabRun, h.poolRecs.get(tabRun));

  // Mark card lease with pending confirmation card
  h.poolRecs.set(tabCard, {
    url: `https://gemini.google.com/app/chat_for_${tabCard}`,
    title: 'Card Chat',
    awaitingNewDocFrom: '',
    turnSeq: 1,
    phase: 'COMPLETED',
    respCount: 1,
    isGenerating: false,
    anyPendingCard: true,
    activeStreams: new Set(),
    lastClickTs: 0,
    latestResponse: 'Waiting for approval.'
  });
  h.leaseCtl.onLeaseReport(tabCard, h.poolRecs.get(tabCard));

  // Advance 100s (< 120s timeout): nothing reclaimed
  h.advance(100_000);
  const s1 = await h.leaseCtl.sweepIdleLeases();
  assert.strictEqual(s1.length, 0, 'Must not reclaim before idleTimeoutSec');
  assert.strictEqual(h.leaseCtl.getActiveCount(), 3);

  // Reading via get_lease refreshes lastActivityAt
  await h.leaseCtl.handleRpc('get_lease', { lease_id: lidIdle });
  h.advance(60_000); // 160s since start, only 60s since get_lease
  const s2 = await h.leaseCtl.sweepIdleLeases();
  assert.strictEqual(s2.length, 0, 'get_lease must refresh lastActivityAt');

  // noteApprovalOnTab refreshes lastActivityAt
  h.advance(70_000); // 130s since get_lease -> would expire without approval
  h.leaseCtl.noteApprovalOnTab(tabIdle);
  const s3 = await h.leaseCtl.sweepIdleLeases();
  assert.strictEqual(s3.length, 0, 'noteApprovalOnTab must refresh lastActivityAt');

  // Advance past 120s with no activity: ONLY completed idle lease is reclaimed
  h.advance(125_000);
  const reclaimed = await h.leaseCtl.sweepIdleLeases();
  assert.deepStrictEqual(Array.from(reclaimed), [lidIdle], 'Only idle TURN_COMPLETED lease must be reclaimed');
  assert.strictEqual(h.leaseCtl.getActiveCount(), 2, 'Active running and pending-card leases must survive');
  assert(!h.tabs.some((t) => t.id === tabIdle), 'Reclaimed lease tab must be closed');
  assert(h.tabs.some((t) => t.id === tabRun), 'Running lease tab must stay open');
  assert(h.tabs.some((t) => t.id === tabCard), 'Pending-card lease tab must stay open');
  assert(h.events.some((e) => e.kind === 'lease_reclaimed' && e.fields.lease_id === lidIdle), 'Must emit lease_reclaimed event');

  // Verify default idle_timeout_sec is 7200 and serialized
  const runView = await h.leaseCtl.handleRpc('get_lease', { lease_id: lidRun });
  assert.strictEqual(runView.data.lease.idle_timeout_sec, 120);
  assert(runView.data.lease.last_activity_at, 'Serialized lease must expose last_activity_at');
  const defLease = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Default TTL', model: 'helium' });
  const defView = await h.leaseCtl.handleRpc('get_lease', { lease_id: defLease.data.lease_id });
  assert.strictEqual(defView.data.lease.idle_timeout_sec, 7200, 'Default idle_timeout_sec must be 7200');
}

async function testFileUploadCreateAndSendViaCdp() {
  const h = createLeaseHarness();
  const files1 = ['/data/state/uploads/req1/a.txt', '/data/state/uploads/req1/b.png'];
  const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Analyze files', model: 'neon', files: files1 });
  assert.strictEqual(created.httpStatus, 201);
  const lid = created.data.lease_id;
  const tabId = Number(created.data.target_id);

  const setCalls = h.cdpCalls.filter((c) => c.method === 'DOM.setFileInputFiles');
  assert.strictEqual(setCalls.length, 1, 'create_lease with files must invoke DOM.setFileInputFiles');
  assert.deepStrictEqual(Array.from(setCalls[0].params.files), files1);
  assert.strictEqual(setCalls[0].params.nodeId, 42);
  assert.strictEqual(h.cdpCalls.filter((c) => c.op === 'detach').length, 1, 'debugger must detach after upload');

  const tabOps = h.opLog.filter((e) => e.tabId === tabId).map((e) => e.type || e.op);
  const idxSet = tabOps.indexOf('DOM.setFileInputFiles');
  const idxWait = tabOps.indexOf('LEASE_WAIT_ATTACHMENTS');
  const idxAct = tabOps.indexOf('LEASE_ACTUATE_TURN');
  assert(idxSet >= 0 && idxWait > idxSet && idxAct > idxWait, `Expected setFileInputFiles -> wait -> actuate order, got ${tabOps.join(' -> ')}`);

  const files2 = ['/data/state/uploads/req2/c.pdf'];
  const sent = await h.leaseCtl.handleRpc('send_turn', { lease_id: lid, prompt: 'Follow up with pdf', files: files2 });
  assert.strictEqual(sent.httpStatus, 200);
  const setCalls2 = h.cdpCalls.filter((c) => c.method === 'DOM.setFileInputFiles');
  assert.strictEqual(setCalls2.length, 2, 'send_turn with files must invoke DOM.setFileInputFiles');
  assert.deepStrictEqual(Array.from(setCalls2[1].params.files), files2);
  assert.strictEqual(h.cdpCalls.filter((c) => c.op === 'detach').length, 2, 'debugger must detach after send_turn upload');
}

async function testFileUploadValidationAndFailureGuards() {
  const h = createLeaseHarness();
  for (const badFiles of ['not-an-array', ['/etc/passwd'], ['/data/state/uploads/../secret.txt']]) {
    let err = null;
    try {
      await h.leaseCtl.handleRpc('create_lease', { prompt: 'Bad upload', model: 'neon', files: badFiles });
    } catch (e) {
      err = e;
    }
    assert(err && err.httpStatus === 400 && err.code === 'ERR_INVALID_FILES', `Expected 400 ERR_INVALID_FILES for ${JSON.stringify(badFiles)}`);
  }
  assert.strictEqual(h.leaseCtl.getActiveCount(), 0, 'Invalid files must fail before opening tab');

  h.setFileInputNodeId(0);
  let missingErr = null;
  try {
    await h.leaseCtl.handleRpc('create_lease', { prompt: 'Missing input', model: 'neon', files: ['/data/state/uploads/r1/a.txt'] });
  } catch (e) {
    missingErr = e;
  }
  assert(missingErr && missingErr.httpStatus === 502 && missingErr.code === 'ERR_FILE_INPUT_NOT_FOUND', `Expected 502 ERR_FILE_INPUT_NOT_FOUND, got ${missingErr}`);
  assert.strictEqual(h.leaseCtl.getActiveCount(), 0, 'Missing file input must roll back lease slot');
  assert.strictEqual(h.cdpCalls.filter((c) => c.op === 'detach').length, 1, 'debugger must detach even when input not found');

  h.setFileInputNodeId(42);
  h.setWaitAttachmentsBehavior(() => ({ ok: false, code: 'ERR_FILE_UPLOAD_TIMEOUT' }));
  const actBefore = h.sentTabMessages.filter((m) => m.payload.type === 'LEASE_ACTUATE_TURN').length;
  let timeoutErr = null;
  try {
    await h.leaseCtl.handleRpc('create_lease', { prompt: 'Timeout upload', model: 'neon', files: ['/data/state/uploads/r2/a.txt'] });
  } catch (e) {
    timeoutErr = e;
  }
  assert(timeoutErr && timeoutErr.httpStatus === 502 && timeoutErr.code === 'ERR_FILE_UPLOAD_TIMEOUT', `Expected 502 ERR_FILE_UPLOAD_TIMEOUT, got ${timeoutErr}`);
  const actAfter = h.sentTabMessages.filter((m) => m.payload.type === 'LEASE_ACTUATE_TURN').length;
  assert.strictEqual(actAfter, actBefore, 'Must not actuate turn when attachment upload times out');
  assert.strictEqual(h.leaseCtl.getActiveCount(), 0, 'Attachment timeout must roll back lease slot');
}

async function testCanonicalUrlMonotonicAndReturnedOnSendAndRelease() {
  const h = createLeaseHarness();
  const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Check URL', model: 'neon' });
  const lid = created.data.lease_id;
  const tid = Number(created.data.target_id);
  const canon = created.data.chat_url;
  assert(canon.includes('/app/chat_for_'), `Expected canonical URL, got ${canon}`);

  // Stale bare /app report must NOT downgrade canonical URL
  h.leaseCtl.onLeaseReport(tid, { url: 'https://gemini.google.com/app', title: 'Google Gemini', turnSeq: 1, phase: 'RUNNING', activeStreams: new Set() });
  h.leaseCtl.onTabUrlChanged(tid, 'https://gemini.google.com/app');
  const sent = await h.leaseCtl.handleRpc('send_turn', { lease_id: lid, prompt: 'Follow-up' });
  assert.strictEqual(sent.data.chat_url, canon, 'send_turn must return preserved canonical chat_url');

  const hijacked = 'https://gemini.google.com/app/upgraded999';
  h.leaseCtl.onLeaseReport(tid, { url: hijacked, title: 'Other Chat', turnSeq: 1, phase: 'RUNNING', activeStreams: new Set() });
  h.leaseCtl.onTabUrlChanged(tid, hijacked);
  assert.strictEqual(h.leaseCtl.getLeaseChatUrlForTab(tid), canon, 'different canonical URL must not overwrite established lease.chatUrl');
  const rel = await h.leaseCtl.handleRpc('release_lease', { lease_id: lid });
  assert.strictEqual(rel.data.chat_url, canon, 'release_lease must preserve original canonical chat_url on drift');
}

runHarnessTests([
  ['capacity_and_idempotency', testCapacityAndIdempotency],
  ['hub_mode_restored_even_on_actuation_failure', testHubModeRestoredEvenOnActuationFailure],
  ['turn_completion_post_click_quiet_guard_and_release', testTurnCompletionPostClickQuietGuardAndRelease],
  ['rehydrate_recovers_pending_turn_and_prunes_dead_tabs', testRehydrateRecoversPendingTurnAndPrunesDeadTabs],
  ['attach_validation_capacity_and_halt_guards', testAttachValidationCapacityAndHaltGuards],
  ['attach_promotes_passive_tab_opens_new_and_guards_duplicate', testAttachPromotesPassiveTabOpensNewAndGuardsDuplicate],
  ['idle_lease_reclamation_and_active_immunity', testIdleLeaseReclamationAndActiveImmunity],
  ['file_upload_create_and_send_via_cdp', testFileUploadCreateAndSendViaCdp],
  ['file_upload_validation_and_failure_guards', testFileUploadValidationAndFailureGuards],
  ['canonical_url_monotonic_and_returned_on_send_and_release', testCanonicalUrlMonotonicAndReturnedOnSendAndRelease],
  ['warm_tab_claim_hits_without_cold_create_and_schedules_replenish', async function testWarmTabClaimHitsWithoutColdCreate() {
    const h = createLeaseHarness();
    const warmTab = { id: 77, url: 'https://gemini.google.com/app', title: 'Google Gemini', pinned: false, active: false, status: 'complete', autoDiscardable: false };
    h.tabs.push(warmTab);
    let claimedOnce = false;
    h.setClaimWarmBehavior(() => {
      if (claimedOnce) return null;
      claimedOnce = true;
      return { tabId: 77, url: warmTab.url, createdAt: h.now() - 5000, readyAt: h.now() - 3000 };
    });
    const res = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Fast warm dispatch', model: 'neon' });
    assert.strictEqual(res.httpStatus, 201);
    assert.strictEqual(res.data.target_id, '77', 'Must reuse claimed warm tab without creating a cold tab');
    assert.strictEqual(res.data.warm_hit, true, 'Expected warm_hit=true telemetry');
    assert.strictEqual(typeof res.data.dispatch_ms, 'number');
    assert.strictEqual(h.getWarmReplenishCalls(), 1, 'Must schedule warm pool replenishment after claim');
  }],
  ['warm_tab_unready_falls_back_cleanly_to_cold_tab', async function testWarmTabUnreadyFallsBackCleanly() {
    const h = createLeaseHarness();
    const brokenWarm = { id: 88, url: 'https://gemini.google.com/app', title: 'Google Gemini', pinned: false, active: false, status: 'complete', autoDiscardable: false };
    h.tabs.push(brokenWarm);
    h.setClaimWarmBehavior(() => ({ tabId: 88, url: brokenWarm.url, createdAt: h.now() - 5000, readyAt: h.now() - 3000 }));
    h.setWaitComposerBehavior((tabId) => (tabId === 88 ? { ok: false, code: 'ERR_COMPOSER_NOT_READY' } : { ok: true }));
    const res = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Fallback dispatch', model: 'neon' });
    assert.strictEqual(res.httpStatus, 201);
    assert.notStrictEqual(res.data.target_id, '88', 'Broken warm tab must be discarded in favor of cold tab');
    assert.strictEqual(res.data.warm_hit, false, 'Fallback to cold tab must report warm_hit=false');
    assert.strictEqual(h.tabs.some((t) => t.id === 88), false, 'Broken warm tab must be closed');
    assert.strictEqual(h.getWarmReplenishCalls(), 1);
  }],
  ['other_tab_captcha_halt_does_not_interrupt_healthy_leased_tab', async function testOtherTabCaptchaDoesNotInterruptHealthyLease() {
    const h = createLeaseHarness();
    const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Healthy worker', model: 'neon' });
    const lid = created.data.lease_id;
    const tid = Number(created.data.target_id);
    h.poolRecs.set(tid, { turnSeq: 1, phase: 'THINKING', isGenerating: true, anyPendingCard: false, activeStreams: new Set(['s1']), lastClickTs: 0, awaitingNewDocFrom: '' });
    // Simulate another tab hitting /sorry -> global captchaHalt=true, but this leased tab is still healthy
    h.setCaptchaHalt(true);
    const healthyView = await h.leaseCtl.handleRpc('get_lease', { lease_id: lid });
    assert.strictEqual(healthyView.data.lease.status, 'RUNNING', 'Healthy leased tab must remain RUNNING when another tab hits /sorry');
    // New dispatch must still be paused with 503 ERR_CAPTCHA_HALT
    let createErr = null;
    try {
      await h.leaseCtl.handleRpc('create_lease', { prompt: 'Paused dispatch', model: 'neon' });
    } catch (e) {
      createErr = e;
    }
    assert(createErr && createErr.httpStatus === 503 && createErr.code === 'ERR_CAPTCHA_HALT', `Expected 503 ERR_CAPTCHA_HALT, got ${createErr}`);
    // If THIS leased tab itself hits /sorry, it reports CAPTCHA_HALT
    const rec = h.poolRecs.get(tid);
    rec.captchaChallenge = true;
    const chalView = await h.leaseCtl.handleRpc('get_lease', { lease_id: lid });
    assert.strictEqual(chalView.data.lease.status, 'CAPTCHA_HALT', 'Challenged leased tab itself must report CAPTCHA_HALT');
  }],
  ['leased_tab_reports_captcha_pending_during_grace_and_escalates_after', async function testLeasedTabCaptchaPendingGrace() {
    const h = createLeaseHarness();
    const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Transient sorry test', model: 'neon' });
    const lid = created.data.lease_id;
    const tid = Number(created.data.target_id);
    h.poolRecs.set(tid, { captchaChallenge: true, turnSeq: 1, phase: 'THINKING', isGenerating: true, anyPendingCard: false, activeStreams: new Set(), lastClickTs: 0, awaitingNewDocFrom: '' });
    h.setTabCaptchaConfirmed(false);
    h.setCaptchaHalt(false);

    const pendingView = await h.leaseCtl.handleRpc('get_lease', { lease_id: lid });
    assert.strictEqual(pendingView.data.lease.status, 'CAPTCHA_PENDING', 'Leased tab must report CAPTCHA_PENDING during grace window');

    // New dispatch is not blocked by ERR_CAPTCHA_HALT during grace window
    const created2 = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Second task during grace', model: 'neon' });
    assert.strictEqual(created2.httpStatus, 201);

    // After grace expiry -> escalates to CAPTCHA_HALT
    h.setTabCaptchaConfirmed(true);
    const haltView = await h.leaseCtl.handleRpc('get_lease', { lease_id: lid });
    assert.strictEqual(haltView.data.lease.status, 'CAPTCHA_HALT', 'Leased tab must escalate to CAPTCHA_HALT after grace');
  }],
  ['create_lease_rejects_bare_app_google_abuse_idle_with_502_and_diag', async function testCreateLeaseRejectsBareAppIdle() {
    const h = createLeaseHarness();
    h.setAutoNavigateOnActuate(false);
    h.setActuateBehavior((tabId) => {
      const t = h.tabs.find((x) => x.id === tabId);
      if (t) t.url = 'https://gemini.google.com/app?google_abuse=GOOGLE_ABUSE_EXEMPTION';
      return { ok: true, respCountBefore: 0, baselineModeId: '797f3d0293f288ad' };
    });
    const timer = setInterval(() => h.advance(20000), 20);
    let errCaught = null;
    try {
      await h.leaseCtl.handleRpc('create_lease', { prompt: 'Silent drop test', model: 'neon' });
    } catch (e) {
      errCaught = e;
    } finally {
      clearInterval(timer);
    }
    assert(errCaught && errCaught.httpStatus === 502 && errCaught.code === 'ERR_SUBMIT_NOT_CONFIRMED', 'Expected 502 ERR_SUBMIT_NOT_CONFIRMED');
    assert.strictEqual(h.leaseCtl.getActiveCount(), 0, 'Empty tab lease must be cleaned up');
    assert.strictEqual(h.tabs.length, 1, 'Empty tab must be closed (only hub tab remains)');
    const d = h.diags.find((x) => x.kind === 'submit_not_confirmed');
    assert(d && d.severity === 'warn' && d.fields.lease_id, 'Must emit submit_not_confirmed warn diag');
  }],
  ['create_lease_propagates_actuate_err_submit_not_confirmed_with_diag', async function testCreateLeasePropagatesActuateUnconfirmed() {
    const h = createLeaseHarness();
    h.setActuateBehavior(() => ({ ok: false, code: 'ERR_SUBMIT_NOT_CONFIRMED' }));
    let errCaught = null;
    try {
      await h.leaseCtl.handleRpc('create_lease', { prompt: 'Actuate unconfirmed', model: 'neon' });
    } catch (e) {
      errCaught = e;
    }
    assert(errCaught && errCaught.httpStatus === 502 && errCaught.code === 'ERR_SUBMIT_NOT_CONFIRMED', 'Expected 502 ERR_SUBMIT_NOT_CONFIRMED');
    assert.strictEqual(h.leaseCtl.getActiveCount(), 0);
    assert.strictEqual(h.tabs.length, 1);
    const d = h.diags.find((x) => x.kind === 'submit_not_confirmed');
    assert(d && d.severity === 'warn', 'Must emit submit_not_confirmed diag on actuate failure');
  }],
  ['create_lease_rejects_bare_app_even_with_stale_activity', async function testCreateLeaseRejectsBareAppEvenWithActivity() {
    const h = createLeaseHarness();
    h.setAutoNavigateOnActuate(false);
    h.setActuateBehavior((tabId) => {
      h.poolRecs.set(tabId, {
        url: 'https://gemini.google.com/app',
        title: 'Gemini',
        turnSeq: 1,
        phase: 'RUNNING',
        respCount: 0,
        isGenerating: true,
        anyPendingCard: false,
        activeStreams: new Set(['s1'])
      });
      return { ok: true, respCountBefore: 0, baselineModeId: '797f3d0293f288ad' };
    });
    const timer = setInterval(() => h.advance(20000), 20);
    let err = null;
    try {
      await h.leaseCtl.handleRpc('create_lease', { prompt: 'Never landed on chat', model: 'neon' });
    } catch (e) {
      err = e;
    } finally {
      clearInterval(timer);
    }
    assert(err && err.httpStatus === 502 && err.code === 'ERR_SUBMIT_NOT_CONFIRMED', 'Bare /app without canonical chat URL must fail 502 ERR_SUBMIT_NOT_CONFIRMED');
    assert.strictEqual(h.diags.filter((x) => x.kind === 'submit_not_confirmed').length, 1);
  }],
  ['send_turn_auto_heals_bare_app_drift_before_send', async function testSendTurnAutoHealsBareAppDrift() {
    const h = createLeaseHarness();
    const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Turn 1', model: 'neon' });
    const lid = created.data.lease_id;
    const tid = Number(created.data.target_id);
    const origUrl = created.data.chat_url;
    const t = h.tabs.find((x) => x.id === tid);
    t.url = 'https://gemini.google.com/app';
    const sent = await h.leaseCtl.handleRpc('send_turn', { lease_id: lid, prompt: 'Turn 2 after drift' });
    assert.strictEqual(sent.httpStatus, 200);
    assert.strictEqual(t.url, origUrl, 'send_turn must navigate bare /app back to canonical chat URL before actuating');
    assert(h.diags.some((d) => d.kind === 'lease_send_bare_app_heal'), 'Must emit lease_send_bare_app_heal diag');
  }],
  ['canonical_lease_url_immutable_on_drift_and_emits_diag', async function testCanonicalLeaseUrlImmutableOnDrift() {
    const h = createLeaseHarness();
    const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'L3 audit', model: 'neon' });
    const lid = created.data.lease_id;
    const tid = Number(created.data.target_id);
    const origUrl = created.data.chat_url;
    const hijackedUrl = 'https://gemini.google.com/app/a642c47b6c156782';
    const t = h.tabs.find((x) => x.id === tid);
    t.url = hijackedUrl;
    h.leaseCtl.onTabUrlChanged(tid, hijackedUrl);
    h.leaseCtl.onLeaseReport(tid, { url: hijackedUrl, title: 'Human Personal Chat', activeStreams: new Set() });
    assert.strictEqual(h.leaseCtl.getLeaseChatUrlForTab(tid), origUrl, 'Canonical lease.chatUrl must stay immutable on drift');
    const driftDiag = h.diags.find((d) => d.kind === 'lease_tab_drifted');
    assert(driftDiag && driftDiag.fields.expected_url === origUrl && driftDiag.fields.actual_url === hijackedUrl, 'Must emit lease_tab_drifted diag');
  }],
  ['send_turn_blocks_drifted_tab_with_409_and_never_actuates', async function testSendTurnBlocksDriftedTab() {
    const h = createLeaseHarness();
    const created = await h.leaseCtl.handleRpc('create_lease', { prompt: 'Turn 1', model: 'neon' });
    const lid = created.data.lease_id;
    const tid = Number(created.data.target_id);
    const t = h.tabs.find((x) => x.id === tid);
    t.url = 'https://gemini.google.com/app/a642c47b6c156782';
    const actBefore = h.sentTabMessages.filter((m) => m.type === 'LEASE_ACTUATE_TURN' || m.msg?.type === 'LEASE_ACTUATE_TURN').length;
    let errCaught = null;
    try {
      await h.leaseCtl.handleRpc('send_turn', { lease_id: lid, prompt: 'Do not inject into human chat!' });
    } catch (e) {
      errCaught = e;
    }
    assert(errCaught && errCaught.httpStatus === 409 && errCaught.code === 'ERR_LEASE_URL_MISMATCH', 'Expected 409 ERR_LEASE_URL_MISMATCH');
    const actAfter = h.sentTabMessages.filter((m) => m.type === 'LEASE_ACTUATE_TURN' || m.msg?.type === 'LEASE_ACTUATE_TURN').length;
    assert.strictEqual(actAfter, actBefore, 'Must never send LEASE_ACTUATE_TURN to a drifted tab');
    const blk = h.diags.find((d) => d.kind === 'wrong_session_inject_blocked');
    assert(blk && blk.severity === 'error' && blk.fields.actual_url === t.url, 'Must emit wrong_session_inject_blocked error diag');
  }],
  ['create_lease_blocks_drifted_non_bare_tab_with_409', async function testCreateLeaseBlocksDriftedNonBareTab() {
    const h = createLeaseHarness();
    h.setWaitComposerBehavior((tabId) => {
      const t = h.tabs.find((x) => x.id === tabId);
      if (t) t.url = 'https://gemini.google.com/app/a642c47b6c156782';
      return { ok: true };
    });
    let errCaught = null;
    try {
      await h.leaseCtl.handleRpc('create_lease', { prompt: 'Should not inject', model: 'neon' });
    } catch (e) {
      errCaught = e;
    }
    assert(errCaught && errCaught.httpStatus === 409 && errCaught.code === 'ERR_LEASE_URL_MISMATCH', 'Expected 409 ERR_LEASE_URL_MISMATCH on drifted new tab');
    assert.strictEqual(h.sentTabMessages.filter((m) => m.msg?.type === 'LEASE_ACTUATE_TURN').length, 0, 'Must never actuate drifted create tab');
    assert(h.diags.some((d) => d.kind === 'wrong_session_inject_blocked'), 'Must emit wrong_session_inject_blocked diag');
  }],
  ['compute_lease_status_blocks_bare_app_or_empty_response', async function testAntiFalseComplete() {
    const h = createLeaseHarness(), c = await h.leaseCtl.handleRpc('create_lease', { prompt: 'T1', model: 'neon' }), lid = c.data.lease_id, tid = Number(c.data.target_id), canon = c.data.chat_url;
    h.poolRecs.set(tid, { url: canon, turnSeq: 1, phase: 'RUNNING', respCount: 0, isGenerating: true, anyPendingCard: false, activeStreams: new Set(['s1']), lastClickTs: 0, latestResponse: '' });
    h.leaseCtl.onLeaseReport(tid, h.poolRecs.get(tid)); h.advance(2000);
    const base = { turnSeq: 1, phase: 'COMPLETED', isGenerating: false, anyPendingCard: false, activeStreams: new Set(), lastClickTs: 0 };
    const tab = h.tabs.find((x) => x.id === tid); tab.url = 'https://gemini.google.com/app'; h.poolRecs.set(tid, { ...base, url: tab.url, respCount: 0, latestResponse: '' });
    assert.notStrictEqual((await h.leaseCtl.handleRpc('get_lease', { lease_id: lid })).data.lease.status, 'TURN_COMPLETED', 'Bare /app empty response must not complete');
    tab.url = canon; h.poolRecs.set(tid, { ...base, url: canon, respCount: 0, latestResponse: '   ' }); assert.notStrictEqual((await h.leaseCtl.handleRpc('get_lease', { lease_id: lid })).data.lease.status, 'TURN_COMPLETED', 'Empty response at baseline must not complete');
    tab.url = 'https://gemini.google.com/app/other9999'; h.poolRecs.set(tid, { ...base, url: tab.url, respCount: 1, latestResponse: 'Wrong' }); assert.notStrictEqual((await h.leaseCtl.handleRpc('get_lease', { lease_id: lid })).data.lease.status, 'TURN_COMPLETED', 'Mismatched chat URL must not complete');
  }]
]);
