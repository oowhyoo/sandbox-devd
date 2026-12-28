'use strict';

const assert = require('assert');
const {
  createVirtualClock,
  createFakeChromeTabs,
  loadSwModule,
  runHarnessTests
} = require('./sw_vm_common');

function createWarmHarness({
  mode = 'guard',
  authState = 'OK',
  captchaHalt = false,
  hubTabId = 1,
  initialTabs = [{ id: 1, url: 'https://gemini.google.com/app', title: 'Google Gemini', pinned: true, active: false }],
  composerReady = true,
  cachedUsage = null
} = {}) {
  const clock = createVirtualClock(5_000_000);
  let curMode = mode;
  let curAuth = authState;
  let curCaptcha = captchaHalt;
  let curHubId = hubTabId;
  let tabCaptchaConfirmedFn = () => true;
  let activeLeases = 0;
  let composerOk = composerReady;
  let curUsage = cachedUsage;
  const leasedTabIds = new Set();
  const poolRecs = new Map();
  const events = [];
  const injectedTabs = [];
  const sessionStore = {};

  const tabFake = createFakeChromeTabs({
    initialTabs,
    startId: 300,
    clock,
    onSendMessage: async (tabId, payload) => {
      if (payload.type === 'LEASE_WAIT_COMPOSER') {
        if (typeof composerOk === 'function') return composerOk(tabId, payload);
        return composerOk ? { ok: true } : { ok: false, code: 'ERR_COMPOSER_NOT_READY' };
      }
      return { ok: true };
    }
  });

  const chrome = {
    tabs: tabFake.api,
    storage: {
      session: {
        async get(keys) {
          const out = {};
          const list = Array.isArray(keys) ? keys : Object.keys(keys || {});
          for (const k of list) {
            if (sessionStore[k] !== undefined) out[k] = JSON.parse(JSON.stringify(sessionStore[k]));
          }
          return out;
        },
        async set(obj) {
          for (const [k, v] of Object.entries(obj || {})) {
            sessionStore[k] = JSON.parse(JSON.stringify(v));
          }
        }
      }
    }
  };

  const timeoutDelays = [];
  const wrappedClock = {
    ...clock,
    setTimeout: (fn, delay) => {
      timeoutDelays.push(delay);
      return clock.setTimeout(fn, delay);
    }
  };
  const sandbox = loadSwModule('bg_warm.js', { clock: wrappedClock, chrome });
  const ctx = {
    getMode: () => curMode,
    getAuthState: () => curAuth,
    isCaptchaHalt: () => curCaptcha,
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => curHubId,
    getActiveLeaseCount: () => activeLeases,
    getCachedUsage: () => curUsage,
    isLeased: (tabId) => leasedTabIds.has(tabId),
    getPoolRec: (tabId) => poolRecs.get(tabId) || null,
    isTabCaptchaConfirmed: (tabId, now) => tabCaptchaConfirmedFn(tabId, now),
    emitEvent: (kind, fields = {}) => events.push({ kind, fields, ts: clock.now() }),
    markDirty: () => {},
    ensureTabInjected: async (tabId) => { injectedTabs.push(tabId); }
  };

  const warm = sandbox.self.GautoWarm.createWarmController(ctx);
  return {
    warm,
    tabs: tabFake.tabs,
    tabsApi: tabFake.api,
    timeoutDelays,
    closedTabIds: tabFake.closedTabIds,
    sentMessages: tabFake.sentMessages,
    events,
    injectedTabs,
    poolRecs,
    leasedTabIds,
    sessionStore,
    setMode: (v) => { curMode = v; },
    setAuthState: (v) => { curAuth = v; },
    setCaptchaHalt: (v) => { curCaptcha = Boolean(v); },
    setTabCaptchaConfirmed: (fn) => { tabCaptchaConfirmedFn = typeof fn === 'function' ? fn : () => Boolean(fn); },
    setHubTabId: (v) => { curHubId = v; },
    setActiveLeaseCount: (v) => { activeLeases = v; },
    setComposerReady: (v) => { composerOk = v; },
    setCachedUsage: (v) => { curUsage = v; },
    now: clock.now,
    advance: clock.advance,
    createFreshController: () => sandbox.self.GautoWarm.createWarmController(ctx)
  };
}

async function testSpawnsHydratesClaimsAndReplenishes() {
  const h = createWarmHarness({ composerReady: true });
  await h.warm.reconcile();
  const st1 = h.warm.getStatus();
  assert(st1.tab_id && st1.tab_id !== 1, 'Should spawn a bounded warm tab distinct from HUB');
  assert.strictEqual(st1.ready, false, 'Warm tab starts hydrating until composer probe succeeds');
  assert.strictEqual(h.warm.isWarmTab(st1.tab_id), true);
  assert.strictEqual(h.warm.isWarmTab(1), false, 'HUB tab must never be marked WARM');
  assert.strictEqual(st1.replenishes, 1);

  // Advance past probe interval -> probe succeeds and marks warm tab ready
  h.advance(2500);
  await h.warm.reconcile();
  const st2 = h.warm.getStatus();
  assert.strictEqual(st2.ready, true, 'Warm tab must become ready after composer probe passes');
  assert(h.events.some((e) => e.kind === 'warm_tab_ready'));

  // Atomic synchronous claim: first caller gets tab, second concurrent caller gets null (miss)
  const claimed1 = h.warm.claimTab();
  const claimed2 = h.warm.claimTab();
  assert(claimed1 && claimed1.tabId === st1.tab_id, 'First claim must receive the warm tab');
  assert.strictEqual(claimed2, null, 'Second concurrent claim must miss cleanly without double-claiming');
  assert.strictEqual(h.warm.isWarmTab(st1.tab_id), false);
  assert.strictEqual(h.warm.getStatus().hits, 1);
  assert.strictEqual(h.warm.getStatus().misses, 1);

  // Replenishes after cooldown
  h.advance(6000);
  await h.warm.reconcile();
  const st3 = h.warm.getStatus();
  assert(st3.tab_id && st3.tab_id !== st1.tab_id, 'Must replenish a fresh warm tab after claim');
  assert.strictEqual(st3.replenishes, 2);
}

async function testRecyclesOnAuthBrokenCaptchaDriftStaleAndStandby() {
  const h = createWarmHarness({ composerReady: true });
  await h.warm.reconcile();
  const tid1 = h.warm.getStatus().tab_id;
  h.advance(2500);
  await h.warm.reconcile();
  assert.strictEqual(h.warm.getStatus().ready, true);

  // 1) Auth-broken warm tab -> recycled
  h.poolRecs.set(tid1, { authRequired: true });
  await h.warm.reconcile();
  assert(h.closedTabIds.includes(tid1), 'Auth-broken warm tab must be closed');
  assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'auth_broken');

  // 2) Respawn and trigger URL drift
  h.advance(6000);
  await h.warm.reconcile();
  const tid2 = h.warm.getStatus().tab_id;
  assert(tid2 && tid2 !== tid1);
  h.warm.onTabUrlChanged(tid2, 'https://accounts.google.com/v3/signin');
  await new Promise((r) => setImmediate(r));
  assert(h.closedTabIds.includes(tid2), 'Auth-redirected warm tab must be closed');
  assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'auth_or_captcha_redirect');

  // 3) Respawn and exceed stale TTL (30m)
  h.advance(6000);
  await h.warm.reconcile();
  const tid3 = h.warm.getStatus().tab_id;
  h.advance(30 * 60 * 1000 + 1000);
  await h.warm.reconcile();
  assert(h.closedTabIds.includes(tid3), 'Stale warm tab past 30m TTL must be closed');
  assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'stale_ttl');

  // 4) Respawn and transition to standby -> warm tab closed and not respawned
  h.advance(6000);
  await h.warm.reconcile();
  const tid4 = h.warm.getStatus().tab_id;
  assert(tid4);
  h.setMode('standby');
  await h.warm.reconcile();
  assert(h.closedTabIds.includes(tid4), 'Warm tab must be closed when entering standby');
  assert.strictEqual(h.warm.getStatus().tab_id, null);
  assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'standby');
}

async function testHydrateTimeoutAndCapacityAndHubSafety() {
  const h = createWarmHarness({ composerReady: false, hubTabId: 0, initialTabs: [] });
  // NORN-08: Dedicated HUB tab is retired; warm tab spawns cleanly even when hubTabId === 0
  await h.warm.reconcile();
  const tid1 = h.warm.getStatus().tab_id;
  assert(tid1);
  h.advance(46000);
  await h.warm.reconcile();
  assert(h.closedTabIds.includes(tid1), 'Unhydrated warm tab must be recycled after hydrate timeout');
  assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'hydrate_timeout');

  // At MAX_WORKER_LEASES (5), must not spawn a new warm tab
  h.setActiveLeaseCount(5);
  h.advance(10000);
  await h.warm.reconcile();
  assert.strictEqual(h.warm.getStatus().tab_id, null, 'Must not spawn warm tab at full lease capacity');
  assert.strictEqual(h.closedTabIds.includes(1), false, 'HUB tab must never be closed by warm controller');
}

async function testRehydratePersistsAcrossSwRestartAndRpcControl() {
  const h = createWarmHarness({ composerReady: true });
  await h.warm.reconcile();
  const tid1 = h.warm.getStatus().tab_id;
  h.advance(2500);
  await h.warm.reconcile();
  assert.strictEqual(h.warm.getStatus().ready, true);

  // Simulate Service Worker restart with a fresh controller reading chrome.storage.session
  const warm2 = h.createFreshController();
  await warm2.rehydrate();
  assert.strictEqual(warm2.isWarmTab(tid1), true, 'Rehydrated SW must preserve warm tab ownership');
  assert.strictEqual(warm2.getStatus().ready, true, 'Rehydrated SW must preserve ready flag');

  // RPC warm_status & force replenish_warm
  const stRpc = await warm2.handleRpc('warm_status', {});
  assert.strictEqual(stRpc.httpStatus, 200);
  assert.strictEqual(stRpc.data.warm_pool.tab_id, tid1);

  const repRpc = await warm2.handleRpc('replenish_warm', { force: true });
  assert.strictEqual(repRpc.httpStatus, 200);
  assert(h.closedTabIds.includes(tid1), 'Force replenish must recycle old warm tab');
  assert(repRpc.data.warm_pool.tab_id && repRpc.data.warm_pool.tab_id !== tid1, 'Force replenish must spawn a replacement warm tab');
}

async function testQuotaGateBlocksHotAndAllowsCoolOrNull() {
  const h = createWarmHarness({ composerReady: true, cachedUsage: { current_pct: 80 } });
  await h.warm.reconcile();
  assert.strictEqual(h.warm.getStatus().tab_id, null, 'canSpawn must be false at current_pct === 80');
  assert.strictEqual(h.warm.getStatus().quota_routable, false);

  h.setCachedUsage({ current_pct: 94 });
  h.advance(6000);
  await h.warm.reconcile();
  assert.strictEqual(h.warm.getStatus().tab_id, null, 'canSpawn must be false at current_pct >= 80');
  assert.strictEqual(h.warm.getStatus().quota_routable, false);

  h.setCachedUsage({ current_pct: 79.9 });
  h.advance(6000);
  await h.warm.reconcile();
  const tid1 = h.warm.getStatus().tab_id;
  assert(tid1, 'canSpawn must be true when current_pct < 80');
  assert.strictEqual(h.warm.getStatus().quota_routable, true);

  // Rising to >= 80% recycles idle warm tab with reason quota_hot
  h.setCachedUsage({ current_pct: 85 });
  await h.warm.reconcile();
  assert(h.closedTabIds.includes(tid1), 'Warm tab must be recycled when quota reaches >= 80%');
  assert.strictEqual(h.warm.getStatus().tab_id, null);
  assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'quota_hot');

  // usage === null remains routable
  h.setCachedUsage(null);
  h.advance(6000);
  await h.warm.reconcile();
  assert(h.warm.getStatus().tab_id, 'canSpawn must be true when usage is null');
  assert.strictEqual(h.warm.getStatus().quota_routable, true);
}

async function testChallengePausesReplenishAndRpc() {
  const h = createWarmHarness({ composerReady: true });
  h.setCaptchaHalt(true);
  assert.strictEqual(h.warm.getStatus().paused_reason, 'captcha_challenge');
  h.warm.scheduleReplenish(0);
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(h.warm.getStatus().tab_id, null, 'scheduleReplenish must not spawn during captcha_challenge');
  await assert.rejects(
    () => h.warm.handleRpc('replenish_warm', {}),
    (err) => err.httpStatus === 429 && err.code === 'ERR_CAPTCHA_CHALLENGE'
  );

  h.setCaptchaHalt(false);
  h.setAuthState('AUTH_REQUIRED');
  assert.strictEqual(h.warm.getStatus().paused_reason, 'auth_required');
  h.warm.scheduleReplenish(0);
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(h.warm.getStatus().tab_id, null, 'scheduleReplenish must not spawn during auth_required');
  await assert.rejects(
    () => h.warm.handleRpc('replenish_warm', {}),
    (err) => err.httpStatus === 401 && err.code === 'ERR_AUTH_REQUIRED'
  );
}

runHarnessTests([
  ['spawns_hydrates_claims_and_replenishes', testSpawnsHydratesClaimsAndReplenishes],
  ['recycles_on_auth_broken_captcha_drift_stale_and_standby', testRecyclesOnAuthBrokenCaptchaDriftStaleAndStandby],
  ['hydrate_timeout_and_capacity_and_hub_safety', testHydrateTimeoutAndCapacityAndHubSafety],
  ['rehydrate_persists_across_sw_restart_and_rpc_control', testRehydratePersistsAcrossSwRestartAndRpcControl],
  ['quota_gate_blocks_hot_and_allows_cool_or_null', testQuotaGateBlocksHotAndAllowsCoolOrNull],
  ['challenge_pauses_replenish_and_rpc', testChallengePausesReplenishAndRpc],
  ['captcha_pending_does_not_recycle_warm_tab_until_confirmed', async function testWarmCaptchaPendingGrace() {
    const h = createWarmHarness({ composerReady: true });
    await h.warm.reconcile();
    h.advance(2500);
    await h.warm.reconcile();
    const tid = h.warm.getStatus().tab_id;
    assert(tid && h.warm.getStatus().ready, 'Warm tab should be ready');

    // Tab enters transient /sorry during grace window (not confirmed yet)
    const tabObj = h.tabs.find((t) => t.id === tid);
    tabObj.url = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app';
    h.poolRecs.set(tid, { captchaChallenge: true });
    h.setTabCaptchaConfirmed(false);

    h.warm.onTabUrlChanged(tid, tabObj.url);
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(h.closedTabIds.includes(tid), false, 'onTabUrlChanged must not recycle warm tab during CAPTCHA_PENDING grace');

    await h.warm.reconcile();
    assert.strictEqual(h.closedTabIds.includes(tid), false, 'reconcile must not recycle warm tab during CAPTCHA_PENDING grace');
    assert.strictEqual(h.warm.getStatus().tab_id, tid, 'Warm slot must remain intact during grace');

    // Claiming during CAPTCHA_PENDING returns null without recycling the tab
    assert.strictEqual(h.warm.claimTab(), null, 'Must not claim a CAPTCHA_PENDING warm tab');
    assert.strictEqual(h.closedTabIds.includes(tid), false, 'claimTab must not recycle during CAPTCHA_PENDING grace');

    // Once grace expires (confirmed=true), reconcile recycles the warm tab
    h.setTabCaptchaConfirmed(true);
    await h.warm.reconcile();
    assert.strictEqual(h.closedTabIds.includes(tid), true, 'Must recycle warm tab once CAPTCHA is confirmed after grace');
  }],
  ['probe_timeout_bounds_hanging_send_message', async function testProbeTimeoutBoundsHangingSendMessage() {
    const h = createWarmHarness({ composerReady: () => new Promise(() => {}) });
    await h.warm.reconcile();
    const tid = h.warm.getStatus().tab_id;
    assert(tid, 'Warm tab should be created');

    // Advance past probe interval + inject grace; sendMessage hangs forever.
    h.advance(3500);
    const outcome = await Promise.race([
      h.warm.reconcile().then(() => 'resolved'),
      new Promise((resolve) => setTimeout(() => resolve('hung'), 200))
    ]);
    assert.strictEqual(outcome, 'resolved', 'reconcile() must not hang when sendMessage never resolves');
    assert(h.timeoutDelays.includes(3200), 'probeSlotReady must bound sendMessage with timeoutMs + 2000ms (3200ms)');
    assert.strictEqual(h.warm.getStatus().ready, false, 'Timed-out probe must leave tab unready');
    assert(h.injectedTabs.includes(tid), 'Timed-out probe after inject grace must fall back to ensureTabInjected');

    // Once tab recovers, subsequent probe must succeed (slot.probing was cleared in finally).
    h.setComposerReady(true);
    h.advance(2500);
    await h.warm.reconcile();
    assert.strictEqual(h.warm.getStatus().ready, true, 'Warm tab must probe and become ready after prior timeout');
  }],
  ['stuck_reconciling_lock_recovers_after_15s', async function testStuckReconcilingLockRecoversAfter15s() {
    const h = createWarmHarness({ composerReady: true });
    await h.warm.reconcile();
    const tid = h.warm.getStatus().tab_id;
    assert(tid, 'Warm tab should be created');

    const origGet = h.tabsApi.get;
    let releaseStuck = null;
    let getCalls = 0;
    h.tabsApi.get = (id) => {
      getCalls += 1;
      if (getCalls === 1) {
        return new Promise((resolve) => { releaseStuck = () => resolve({ id, url: 'https://gemini.google.com/app', pinned: false }); });
      }
      return origGet(id);
    };

    // Start a reconcile that stalls inside chrome.tabs.get.
    const stuckP = h.warm.reconcile();
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(getCalls, 1, 'First reconcile should enter chrome.tabs.get');

    // Within 15s, lock remains active and blocks re-entry.
    h.advance(10000);
    await h.warm.reconcile();
    assert.strictEqual(getCalls, 1, 'reconcile() must stay locked while stuck <= 15s');

    // Past 15s, lock auto-resets and allows recovery reconcile to proceed.
    h.advance(6000);
    await h.warm.reconcile();
    assert.strictEqual(getCalls, 2, 'reconcile() must auto-reset stuck reconciling lock after > 15s');
    assert.strictEqual(h.warm.getStatus().ready, true, 'Recovered reconcile should probe and mark tab ready');

    // Unwinding the old stalled call must not break subsequent reconciles.
    releaseStuck();
    await stuckP;
    h.advance(1000);
    await h.warm.reconcile();
    assert.strictEqual(getCalls, 3, 'Subsequent reconcile must still run after old stalled call unwinds');
  }],
  ['claim_miss_recycles_unready_warm_tab_past_hydrate_timeout', async function testClaimMissRecyclesUnreadyWarmTabPastHydrateTimeout() {
    const h = createWarmHarness({ composerReady: false });
    await h.warm.reconcile();
    const tid = h.warm.getStatus().tab_id;
    assert(tid, 'Warm tab should be created');
    assert.strictEqual(h.warm.getStatus().ready, false);

    // Before WARM_HYDRATE_TIMEOUT_MS (45s): claim misses without recycling.
    h.advance(44000);
    assert.strictEqual(h.warm.claimTab(), null, 'Unready warm tab must miss on claim');
    assert.strictEqual(h.warm.getStatus().misses, 1);
    assert.strictEqual(h.closedTabIds.includes(tid), false, 'Must not recycle before WARM_HYDRATE_TIMEOUT_MS');

    // At/past WARM_HYDRATE_TIMEOUT_MS (45s): claim misses and immediately recycles.
    h.advance(2000);
    assert.strictEqual(h.warm.claimTab(), null, 'Timed-out unready warm tab must miss on claim');
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(h.warm.getStatus().misses, 2);
    assert.strictEqual(h.closedTabIds.includes(tid), true, 'Timed-out unready warm tab must be closed immediately on claim miss');
    assert.strictEqual(h.warm.getStatus().tab_id, null, 'Warm slot must be cleared on hydrate_timeout recycle');
    assert.strictEqual(h.warm.getStatus().recycles, 1);
    assert.strictEqual(h.warm.getStatus().last_recycle_reason, 'hydrate_timeout');
  }]
]);
