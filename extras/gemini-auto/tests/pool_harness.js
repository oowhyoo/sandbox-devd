'use strict';

const assert = require('assert');
const {
  createVirtualClock,
  createFakeChromeTabs,
  loadSwModule,
  runHarnessTests
} = require('./sw_vm_common');

function createPoolHarness({ maxTabs = 4, tabStaggerSec = 1, initialTabs = [], wsConnected = true, mode = 'guard', stopReason = null, passiveGuard = true, captchaGraceMs = 20000, captchaHealWaitMs = undefined, captchaHealMaxRetries = undefined, captchaHealHealthyResetMs = undefined, failTabCreate = false, historyInIsLeased = true } = {}) {
  const clock = createVirtualClock(1_000_000);
  const tabFake = createFakeChromeTabs({ initialTabs, startId: 100, clock });
  const { tabs, sentMessages, closedTabIds, reloadedTabIds } = tabFake;
  const tabOps = [];
  const releasedLeaseTabIds = [];
  const rawCreate = tabFake.api.create;
  const rawRemove = tabFake.api.remove;
  tabFake.api.create = async (opts) => {
    if (failTabCreate) throw new Error('simulated_create_failure');
    const created = await rawCreate(opts);
    tabOps.push({ op: 'create', url: opts?.url || '', tabId: created?.id || 0, openCountAfter: tabs.length });
    return created;
  };
  tabFake.api.remove = async (tabId) => {
    const openCountBefore = tabs.length;
    tabOps.push({ op: 'remove', tabId, openCountBefore });
    return rawRemove(tabId);
  };
  const events = [];
  const diags = [];
  const autoResumes = [];
  const historyTabIds = new Set();
  const warmTabIds = new Set();
  const leaseByTabId = new Map();
  const leaseChatUrlByTabId = new Map();
  let warmPoolStatus = null;
  let wsUp = wsConnected;
  let curMode = mode;
  let curStopReason = stopReason;
  let curPassiveGuard = Boolean(passiveGuard);
  let curCaptchaGraceMs = captchaGraceMs;

  const sandbox = loadSwModule(['bg_pool_challenge.js', 'bg_pool.js'], { clock, chrome: { tabs: tabFake.api } });

  const ctx = {
    getMode: () => curMode,
    getStopReason: () => curStopReason,
    isPassiveGuard: () => curPassiveGuard,
    requestAutoResume: async (prevReason) => {
      autoResumes.push(prevReason);
      curMode = 'guard';
      curStopReason = null;
      return true;
    },
    getMaxTabs: () => maxTabs,
    getAppOrigin: () => 'https://gemini.google.com',
    getTabStaggerSec: () => tabStaggerSec,
    getCaptchaGraceMs: () => curCaptchaGraceMs,
    ...(captchaHealWaitMs !== undefined ? { getCaptchaHealWaitMs: () => captchaHealWaitMs } : {}),
    ...(captchaHealMaxRetries !== undefined ? { getCaptchaHealMaxRetries: () => captchaHealMaxRetries } : {}),
    ...(captchaHealHealthyResetMs !== undefined ? { getCaptchaHealHealthyResetMs: () => captchaHealHealthyResetMs } : {}),
    getTotalApproved: () => 0,
    getLastActivitySec: () => clock.now() / 1000,
    isWsConnected: () => wsUp,
    noteActivity: () => {},
    markDirty: () => {},
    emitEvent: (kind, fields = {}) => events.push({ kind, fields, ts: clock.now() }),
    emitDiag: (kind, severity = 'warn', fields = {}) => diags.push({ kind, severity, fields, ts: clock.now() }),
    isLeased: (tabId) => leaseByTabId.has(tabId) || (historyInIsLeased && historyTabIds.has(tabId)),
    releaseTabLease: (tabId) => {
      const lid = leaseByTabId.get(tabId) || '';
      if (lid) {
        leaseByTabId.delete(tabId);
        leaseChatUrlByTabId.delete(tabId);
        releasedLeaseTabIds.push(tabId);
        tabOps.push({ op: 'release_lease', tabId, leaseId: lid });
      }
      return lid;
    },
    isWarmTab: (tabId) => warmTabIds.has(tabId),
    getWarmPoolStatus: () => warmPoolStatus,
    isHistoryTab: (tabId) => historyTabIds.has(tabId),
    getLeaseIdForTab: (tabId) => leaseByTabId.get(tabId) || '',
    getLeaseChatUrlForTab: (tabId) => leaseChatUrlByTabId.get(tabId) || '',
    getActiveLeaseCount: () => leaseByTabId.size,
    getLeasedNormUrls: () => [],
    onLeaseReport: () => {},
    ensureTabInjected: async () => {}
  };

  const pool = sandbox.self.GautoPool.createPoolController(ctx);

  return {
    pool,
    tabs,
    tabOps,
    releasedLeaseTabIds,
    events,
    diags,
    sentMessages,
    closedTabIds,
    reloadedTabIds,
    historyTabIds,
    warmTabIds,
    leaseByTabId,
    leaseChatUrlByTabId,
    autoResumes,
    getMode: () => curMode,
    getStopReason: () => curStopReason,
    setMode: (m, reason = null) => { curMode = m; curStopReason = reason; },
    setPassiveGuard: (v) => { curPassiveGuard = Boolean(v); },
    setCaptchaGraceMs: (v) => { curCaptchaGraceMs = v; },
    setWarmPoolStatus: (v) => { warmPoolStatus = v; },
    setWsConnected: (v) => { wsUp = Boolean(v); },
    now: clock.now,
    advance: clock.advance,
    reportHub(sidebarLinks, extra = {}) {
      const carrier = tabs.find((t) => t.id === 1) || tabs.find((t) => (t.url || '').includes('/app')) || tabs[0];
      assert(carrier, 'Expected an active carrier tab');
      pool.onContentReport(carrier, `carrier-${carrier.id}`, {
        url: carrier.url || 'https://gemini.google.com/app',
        title: carrier.title || 'Google Gemini',
        hasAppShell: true,
        authRequired: false,
        sidebarLinks,
        ...extra
      });
    },
    reportTab(tabId, report) {
      const t = tabs.find((x) => x.id === tabId);
      assert(t, `Tab ${tabId} not found`);
      if (report.url) t.url = report.url;
      if (report.title) t.title = report.title;
      pool.onContentReport(t, `doc-${tabId}`, {
        hasAppShell: true,
        authRequired: false,
        isTaskChat: true,
        isGenerating: false,
        anyPendingCard: false,
        domState: 'IDLE',
        ...report
      });
    }
  };
}

async function testSoftSyncBounceDoesNotCoolOrDuplicate() {
  const chatUrl = 'https://gemini.google.com/app/samplechat000001';
  const h = createPoolHarness({
    maxTabs: 5,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true, title: 'Google Gemini' },
      { id: 2, url: chatUrl, pinned: false, title: 'Sample Task Conversation' }
    ]
  });
  const links = [{ url: chatUrl, label: 'Sample Task Conversation', rank: 1, icons: ['flag'], priority: 2 }];
  h.reportHub(links);
  h.reportTab(2, { url: chatUrl, anyPendingCard: false });
  await h.pool.reconcile();

  // Advance past 35s so bg_pool triggers GAA_SOFT_SYNC_IF_NEEDED
  h.advance(36000);
  h.reportHub(links);
  await h.pool.reconcile();
  assert(
    h.sentMessages.some((m) => m.tabId === 2 && m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED'),
    'Expected GAA_SOFT_SYNC_IF_NEEDED to be sent to tab 2'
  );

  // Simulate 280ms SPA bounce to /app during soft-sync, with a reconcile firing mid-bounce
  h.advance(200);
  h.reportTab(2, { url: 'https://gemini.google.com/app', anyPendingCard: false });
  await h.pool.reconcile();

  // Simulate returning to chatUrl 200ms later
  h.advance(200);
  h.reportTab(2, { url: chatUrl, anyPendingCard: false });
  await h.pool.reconcile();

  const bounces = h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled');
  assert.strictEqual(bounces.length, 0, `Unexpected bounce cool during soft-sync: ${JSON.stringify(bounces)}`);
  assert.strictEqual(h.pool.getRec(2).intendedUrl, chatUrl, 'intendedUrl should not be overwritten to /app');
  const matchingTabs = h.tabs.filter((t) => !t.pinned && t.url === chatUrl);
  assert.strictEqual(matchingTabs.length, 1, `Expected 1 passive tab for chat, got ${matchingTabs.length}`);
}

async function testRealRedirectBounceStillCoolsAfterGrace() {
  const deadUrl = 'https://gemini.google.com/app/deadchat12345678';
  const h = createPoolHarness({
    maxTabs: 5,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: deadUrl, pinned: false }
    ]
  });
  h.reportHub([]);
  h.reportTab(2, { url: deadUrl });
  await h.pool.reconcile();

  // 1st genuine redirect to /app with NO soft-sync in progress -> auto-retries navigating back to deadUrl once
  h.advance(1000);
  h.reportTab(2, { url: 'https://gemini.google.com/app' });
  h.advance(4000);
  h.reportTab(2, { url: 'https://gemini.google.com/app' });

  const retries = h.events.filter((e) => e.kind === 'tab_redirect_bounce_retried');
  assert.strictEqual(retries.length, 1, 'Expected 1st persistent /app bounce to retry once before cooling');
  assert.strictEqual(h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled').length, 0);
  assert.strictEqual(h.pool.getRec(2).intendedUrl, deadUrl);

  // 2nd bounce back to /app after retry -> genuine dead chat now cools down
  h.advance(5000);
  h.reportTab(2, { url: 'https://gemini.google.com/app', docId: 'doc_retry_2' });
  h.advance(4000);
  h.reportTab(2, { url: 'https://gemini.google.com/app', docId: 'doc_retry_2' });

  const bounces = h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled');
  assert.strictEqual(bounces.length, 1, 'Expected 2nd persistent /app redirect after retry to cool');
  assert.strictEqual(h.pool.getRec(2).intendedUrl, 'https://gemini.google.com/app');
}

async function testFreshPassiveTabNotHardReloadedDuringInitialLoad() {
  const freshUrl = 'https://gemini.google.com/app/freshload1234567';
  const h = createPoolHarness({
    maxTabs: 5,
    tabStaggerSec: 1,
    initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: true }]
  });
  const links = [{ url: freshUrl, label: 'Fresh Flagged Chat', rank: 1, icons: ['flag'], priority: 2 }];
  h.reportHub(links);
  h.advance(2000);
  await h.pool.reconcile();
  const opened = h.tabs.find((t) => !t.pinned && t.url === freshUrl);
  assert(opened, 'Expected pool to open passive tab for flagged chat');

  // 500ms after tab_opened (before hasAppShell arrives): must NOT interrupt load with sidebar_flag_hard_reloaded
  h.advance(500);
  h.reportHub(links);
  await h.pool.reconcile();
  assert.strictEqual(
    h.events.filter((e) => e.kind === 'sidebar_flag_hard_reloaded').length,
    0,
    'Freshly opened passive tab must not be hard-reloaded before initial load grace expires'
  );

  // If still stuck without hasAppShell after 15s load grace, escalation is allowed
  h.advance(15000);
  h.reportHub(links);
  await h.pool.reconcile();
  assert.strictEqual(
    h.events.filter((e) => e.kind === 'sidebar_flag_hard_reloaded' && e.fields.url === freshUrl).length,
    1,
    'Stuck unloaded tab should escalate to hard reload after 15s grace'
  );
}

async function testCheckingStallAutoReloadsAndReopensWithBackoff() {
  const h = createPoolHarness({
    maxTabs: 5,
    tabStaggerSec: 1,
    initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: false }]
  });
  // Initial reconcile attaches tab 1 while authState is CHECKING (hasAppShell=false)
  await h.pool.reconcile();
  assert.strictEqual(h.pool.getAuthState(), 'CHECKING');
  assert.strictEqual(h.events.filter((e) => e.kind === 'checking_stall_reloaded').length, 0);

  // At +30s (<45s grace): must NOT reload yet
  h.advance(30000);
  await h.pool.reconcile();
  assert.strictEqual(h.events.filter((e) => e.kind === 'checking_stall_reloaded').length, 0);

  // At +45s (attempt 1): reloads stuck tab
  h.advance(16000);
  await h.pool.reconcile();
  let heals = h.events.filter((e) => e.kind === 'checking_stall_reloaded');
  assert.strictEqual(heals.length, 1);
  assert.strictEqual(heals[0].fields.action, 'reload');
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 1).length, 1);

  // At +90s (attempt 2): reloads stuck tab a second time
  h.advance(46000);
  await h.pool.reconcile();
  heals = h.events.filter((e) => e.kind === 'checking_stall_reloaded');
  assert.strictEqual(heals.length, 2);
  assert.strictEqual(heals[1].fields.action, 'reload');

  // At +135s (attempt 3): opens fresh /app tab and closes wedged tab 1
  h.advance(46000);
  await h.pool.reconcile();
  heals = h.events.filter((e) => e.kind === 'checking_stall_reloaded');
  assert.strictEqual(heals.length, 3);
  assert.strictEqual(heals[2].fields.action, 'reopen');
  assert(h.closedTabIds.includes(1), 'Wedged tab 1 must be closed after replacement opens');
  const replacement = h.tabs.find((t) => t.id !== 1);
  assert(replacement, 'Expected replacement /app tab to remain open');

  // After 3 attempts, 5-minute backoff prevents thrashing at +60s
  h.advance(60000);
  await h.pool.reconcile();
  assert.strictEqual(h.events.filter((e) => e.kind === 'checking_stall_reloaded').length, 3);

  // Once replacement hydrates and authState becomes OK, counter resets
  h.reportTab(replacement.id, { url: 'https://gemini.google.com/app', hasAppShell: true });
  await h.pool.reconcile();
  assert.strictEqual(h.pool.getAuthState(), 'OK');
}

async function testDuplicatePassiveTabsAreDeduplicated() {
  const stuckUrl = 'https://gemini.google.com/app/samplechat000001';
  const ipv6Url = 'https://gemini.google.com/app/samplechat000002';
  const h = createPoolHarness({
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: stuckUrl, pinned: false },
      { id: 3, url: stuckUrl, pinned: false },
      { id: 4, url: stuckUrl, pinned: false }
    ]
  });
  const links = [
    { url: stuckUrl, label: 'Stuck Chat', rank: 1, icons: ['flag'], priority: 2 },
    { url: ipv6Url, label: 'IPv6 Chat', rank: 2, icons: ['flag'], priority: 2 }
  ];
  h.reportHub(links);
  for (const id of [2, 3, 4]) h.reportTab(id, { url: stuckUrl, anyPendingCard: false });

  h.advance(2000);
  await h.pool.reconcile();
  h.advance(2000);
  await h.pool.reconcile();

  const stuckTabs = h.tabs.filter((t) => !t.pinned && t.url === stuckUrl);
  assert.strictEqual(stuckTabs.length, 1, `Expected duplicate tabs collapsed to 1, got ${stuckTabs.length}`);
  const ipv6Tabs = h.tabs.filter((t) => !t.pinned && t.url === ipv6Url);
  assert.strictEqual(ipv6Tabs.length, 1, 'Expected freed slot to open ipv6 chat');
  const blocked = h.diags.filter((d) => d.kind === 'pool_open_blocked' && d.fields.reason === 'pool_full_no_victim');
  assert.strictEqual(blocked.length, 0, 'Should not emit pool_full_no_victim when duplicates exist');
}

async function testStaleFlagChatBecomesEvictableAndDoesNotStarve() {
  const u1 = 'https://gemini.google.com/app/stale00000000001';
  const u2 = 'https://gemini.google.com/app/stale00000000002';
  const u3 = 'https://gemini.google.com/app/stale00000000003';
  const ipv6Url = 'https://gemini.google.com/app/49b51741159d1f73';
  const h = createPoolHarness({
    maxTabs: 3,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 2, url: u1, pinned: false },
      { id: 3, url: u2, pinned: false },
      { id: 4, url: u3, pinned: false }
    ]
  });
  const staleLinks = [
    { url: u1, label: 'Stale 1', rank: 1, icons: ['flag'], priority: 2 },
    { url: u2, label: 'Stale 2', rank: 2, icons: ['flag'], priority: 2 },
    { url: u3, label: 'Stale 3', rank: 3, icons: ['flag'], priority: 2 }
  ];
  h.reportHub(staleLinks);
  for (const [id, u] of [[2, u1], [3, u2], [4, u3]]) h.reportTab(id, { url: u, anyPendingCard: false });

  // Run 3 soft-sync rounds with no pending cards appearing
  for (let i = 0; i < 3; i++) {
    h.advance(36000);
    h.reportHub(staleLinks);
    for (const [id, u] of [[2, u1], [3, u2], [4, u3]]) h.reportTab(id, { url: u, anyPendingCard: false });
    await h.pool.reconcile();
  }

  // Now a 4th hot chat arrives in sidebar BELOW the 3 stale-flag chats (rank 4)
  const allLinks = [
    ...staleLinks,
    { url: ipv6Url, label: 'IPv6 Chat', rank: 4, icons: ['flag'], priority: 2 }
  ];
  h.advance(5000);
  h.reportHub(allLinks);
  await h.pool.reconcile();

  const rotated = h.events.filter((e) => e.kind === 'tab_rotated' && e.fields.new_url === ipv6Url);
  assert.strictEqual(rotated.length, 1, 'Expected a stale-flag tab to be rotated for new hot chat');
  const blocked = h.diags.filter((d) => d.kind === 'pool_open_blocked' && d.fields.reason === 'pool_full_no_victim');
  assert.strictEqual(blocked.length, 0, 'Stale-flag tabs must not starve new hot chats');

  const summary = await h.pool.buildSummary();
  const staleTabs = summary.tabs.filter((t) => t.role === 'PASSIVE' && t.url !== ipv6Url);
  assert(staleTabs.every((t) => t.state === 'STALE_FLAG'), `Expected STALE_FLAG state, got ${JSON.stringify(staleTabs.map((t) => t.state))}`);
}

async function testHistoryTabLabeledHistory() {
  const h = createPoolHarness({
    maxTabs: 4,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 6, url: 'https://gemini.google.com/app/abf9b97de062daaa', pinned: false }
    ]
  });
  h.historyTabIds.add(6);
  h.reportHub([]);
  h.reportTab(6, { url: 'https://gemini.google.com/app/abf9b97de062daaa' });

  const summary = await h.pool.buildSummary();
  const histTab = summary.tabs.find((t) => t.url.endsWith('abf9b97de062daaa'));
  assert.strictEqual(histTab.role, 'HISTORY', `Expected HISTORY role in summary, got ${histTab.role}`);
  const snap = h.pool.buildIncidentSnapshot();
  const snapHist = snap.tabs.find((t) => t.chat_id === 'abf9b97de062daaa');
  assert.strictEqual(snapHist.role, 'HISTORY', `Expected HISTORY role in snapshot, got ${snapHist.role}`);
}

async function testUnannouncedBriefHubBounceDoesNotCool() {
  const chatUrl = 'https://gemini.google.com/app/localbounce12345';
  const h = createPoolHarness({
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: chatUrl, pinned: false }
    ]
  });
  h.reportHub([{ url: chatUrl, label: 'Local Soft Sync', rank: 1, icons: ['flag'], priority: 2 }]);
  h.reportTab(2, { url: chatUrl });
  await h.pool.reconcile();

  // Content script triggers its own 300ms SPA bounce to /app without bg_pool lastSyncTs
  h.advance(500);
  h.reportTab(2, { url: 'https://gemini.google.com/app' });
  h.advance(300);
  h.reportTab(2, { url: chatUrl });

  const bounces = h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled');
  assert.strictEqual(bounces.length, 0, 'Brief <3s SPA bounce to /app must not trigger redirect bounce cool');
  assert.strictEqual(h.pool.getRec(2).intendedUrl, chatUrl);
}

async function testSoftSyncBounceToHubDoesNotResetSoftSyncCount() {
  const stuckUrl = 'https://gemini.google.com/app/samplechat000001';
  const h = createPoolHarness({
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: stuckUrl, pinned: false }
    ]
  });
  const links = [{ url: stuckUrl, label: 'Stuck Chat', rank: 1, icons: ['flag'], priority: 2 }];
  h.reportHub(links);
  h.reportTab(2, { url: stuckUrl, anyPendingCard: false });
  h.advance(15000);
  await h.pool.reconcile();
  // Attempt 1 SPA bounce through /app must NOT reset softSyncCount from 1 to 0
  h.advance(150);
  h.reportTab(2, { url: 'https://gemini.google.com/app', anyPendingCard: false });
  await h.pool.reconcile();
  h.advance(150);
  h.reportTab(2, { url: stuckUrl, anyPendingCard: false });
  await h.pool.reconcile();

  // Subsequent rounds escalate to hard reload (round 2) and STALE_FLAG (round 3) despite /app hops
  for (let i = 0; i < 2; i++) {
    h.advance(36000);
    h.reportHub(links);
    await h.pool.reconcile();
    h.advance(150);
    h.reportTab(2, { url: 'https://gemini.google.com/app', anyPendingCard: false });
    await h.pool.reconcile();
    h.advance(150);
    h.reportTab(2, { url: stuckUrl, anyPendingCard: false });
    await h.pool.reconcile();
  }

  const summary = await h.pool.buildSummary();
  const tab2 = summary.tabs.find((t) => t.url === stuckUrl);
  assert.strictEqual(tab2.state, 'STALE_FLAG', `Expected STALE_FLAG after 3 bounced soft-syncs, got ${tab2.state}`);

  // Escalation ladder fires 1 SPA soft-sync + 1 hard reload -> STALE_FLAG, then backs off for 5min
  const countAfter3 = h.sentMessages.filter((m) => m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED').length;
  const reloadsAfter3 = h.reloadedTabIds.filter((r) => r.tabId === 2).length;
  assert.strictEqual(countAfter3, 1);
  assert.strictEqual(reloadsAfter3, 1);
  h.advance(40000);
  h.reportHub(links);
  await h.pool.reconcile();
  const countAt40s = h.sentMessages.filter((m) => m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED').length;
  const reloadsAt40s = h.reloadedTabIds.filter((r) => r.tabId === 2).length;
  assert.strictEqual(countAt40s, 1, 'Must back off to 5min once STALE_FLAG is reached');
  assert.strictEqual(reloadsAt40s, 1, 'Must not hard-reload again during 5min STALE_FLAG backoff');
}

async function testDeadHubPushChannelReloadsOnNetErrorAndIdleHeartbeat() {
  // NORN-08: Dedicated pinned HUB is retired; static unpinned /app fallback opens ONLY at 0 tabs and NEVER periodically reloads
  const h = createPoolHarness({ maxTabs: 4, tabStaggerSec: 1, initialTabs: [] });
  await h.pool.reconcile();
  assert.strictEqual(h.tabs.length, 1, 'Static fallback tab must open when 0 tabs exist');
  assert.strictEqual(h.tabs[0].pinned, false, 'Static fallback tab must be unpinned');
  assert.strictEqual(h.tabs[0].url, 'https://gemini.google.com/app');
  assert(h.events.some((e) => e.kind === 'fallback_tab_opened'), 'Expected fallback_tab_opened event');

  const fbId = h.tabs[0].id;
  h.reportTab(fbId, { url: 'https://gemini.google.com/app', isTaskChat: false, hasAppShell: true });
  h.advance(50000);
  h.pool.onNetworkError(fbId, 'net::ERR_CONNECTION_CLOSED');
  await h.pool.reconcile();
  h.advance(185000);
  await h.pool.reconcile();
  h.setWsConnected(false);
  h.advance(1850000);
  await h.pool.reconcile();
  assert.strictEqual(h.reloadedTabIds.length, 0, 'Static fallback tab must NEVER periodically reload');
  assert.strictEqual(h.events.filter((e) => e.kind === 'hub_heartbeat_refreshed').length, 0);
  assert.strictEqual(h.pool.getHubTabId(), 0, 'getHubTabId() must return 0 after HUB retirement');
}

async function testFlagSyncEscalatesFromSoftSyncToHardReloadToStaleFlagDiag() {
  const chatUrl = 'https://gemini.google.com/app/escalate99999999';
  const genUrl = 'https://gemini.google.com/app/generating888888';
  const h = createPoolHarness({
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: chatUrl, pinned: false },
      { id: 3, url: genUrl, pinned: false }
    ]
  });
  const links = [
    { url: chatUrl, label: 'Long Blocked Chat', rank: 1, icons: ['flag'], priority: 2 },
    { url: genUrl, label: 'Actively Streaming Chat', rank: 2, icons: ['flag'], priority: 2 }
  ];
  h.reportHub(links);
  h.reportTab(2, { url: chatUrl, anyPendingCard: false });
  h.reportTab(3, { url: genUrl, isGenerating: true, anyPendingCard: false });

  // Attempt 1 (after tab settle >= FLAG_ESCALATE_MS): SPA soft-sync, 0 hard reloads
  h.advance(15000);
  await h.pool.reconcile();
  assert.strictEqual(h.sentMessages.filter((m) => m.tabId === 2 && m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED').length, 1);
  assert.strictEqual(h.sentMessages.filter((m) => m.tabId === 3 && m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED').length, 0, 'Generating tab must not receive soft-sync');
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 2).length, 0);
  // Drive transient SPA soft-sync frames (chatUrl -> /app -> chatUrl)
  h.advance(150);
  h.reportTab(2, { url: 'https://gemini.google.com/app', anyPendingCard: false });
  await h.pool.reconcile();
  h.advance(150);
  h.reportTab(2, { url: chatUrl, anyPendingCard: false });
  await h.pool.reconcile();

  // Attempt 2 (+15s, SPA soft-sync didn't reveal card): escalates to hard chrome.tabs.reload(2)
  h.advance(15000);
  h.reportHub(links);
  await h.pool.reconcile();
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 2).length, 1, 'Attempt 2 must hard-reload passive tab');
  assert(h.events.some((e) => e.kind === 'sidebar_flag_hard_reloaded' && e.fields.url === chatUrl));

  // Reload finishes still without a clickable card -> Attempt 3 (+15s) enters STALE_FLAG and emits stale_flag_orphaned_card diag
  h.advance(1000);
  h.reportTab(2, { url: chatUrl, anyPendingCard: false });
  h.advance(15000);
  h.reportHub(links);
  await h.pool.reconcile();

  // Hub 180s heartbeat reload (where hub hasAppShell temporarily drops to false) must NOT wipe STALE_FLAG backoff!
  h.advance(185000);
  await h.pool.reconcile();
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 2).length, 1, 'Hub reload must not reset STALE_FLAG and re-reload passive tab');
  h.advance(1000);
  h.reportHub(links);
  await h.pool.reconcile();

  const summary = await h.pool.buildSummary();
  assert.strictEqual(summary.tabs.some((t) => t.role === 'HUB'), false, 'HUB role must be retired');
  assert(Array.isArray(summary.sidebar_hot) && summary.sidebar_hot.length >= 1, 'Summary must expose piggybacked sidebar_hot items');
  const tab2 = summary.tabs.find((t) => t.url === chatUrl);
  assert.strictEqual(tab2.state, 'STALE_FLAG');
  assert(
    h.diags.some((d) => d.kind === 'stale_flag_orphaned_card' && d.fields.chat_id === 'escalate99999999'),
    'Attempt 3 must emit stale_flag_orphaned_card diagnostic trace'
  );
}

async function testStrandedAppSoftSyncEscalatesToHardNavigateWithoutBounceCool() {
  const chatUrl = 'https://gemini.google.com/app/stranded77777777';
  const h = createPoolHarness({
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: chatUrl, pinned: false }
    ]
  });
  const links = [{ url: chatUrl, label: 'Collapsed Passive Sidebar Chat', rank: 1, icons: ['flag'], priority: 2 }];
  h.reportHub(links);
  h.reportTab(2, { url: chatUrl, anyPendingCard: false });

  // Try 1 fires GAA_SOFT_SYNC_IF_NEEDED after settle, hopping tab 2 to /app where it strands because sidebar is collapsed
  h.advance(15000);
  await h.pool.reconcile();
  h.advance(200);
  h.reportTab(2, { url: 'https://gemini.google.com/app', anyPendingCard: false });
  h.advance(9000);
  h.reportTab(2, { url: 'https://gemini.google.com/app', anyPendingCard: false });
  assert.strictEqual(
    h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled').length,
    0,
    'Stranded Try 1 soft-sync on /app must not trigger false redirect bounce cooldown before Try 2'
  );

  // At +15.2s (>= FLAG_ESCALATE_MS), Try 2 rescues tab 2 back to chatUrl via chrome.tabs.update
  h.advance(6000);
  h.reportHub(links);
  await h.pool.reconcile();
  assert.strictEqual(h.tabs.find((t) => t.id === 2).url, chatUrl, 'Try 2 must navigate stranded /app tab back to chatUrl');
  assert(h.events.some((e) => e.kind === 'sidebar_flag_hard_reloaded' && e.fields.url === chatUrl));
}


async function testSignedInAccountPropagatesAndClearsOnAuthRequired() {
  const h = createPoolHarness({
    maxTabs: 4,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true, title: 'Google Gemini' },
      { id: 2, url: 'https://gemini.google.com/app/chat0000000001', pinned: false, title: 'Worker' }
    ]
  });

  // Initial summary before Hub reports signedInAccount is null
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, null);

  // Hub report with whitespace-padded display label is trimmed and collapsed
  h.reportHub([], { signedInAccount: '  Alice   Example  ' });
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, 'Alice Example');

  // NORN-08: Any active /app/* tab can piggyback signed_in_account
  h.reportTab(2, { url: 'https://gemini.google.com/app/chat0000000001', signedInAccount: 'Other Person' });
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, 'Other Person');

  // Labels longer than 60 chars are truncated to 60 chars
  const longName = 'A'.repeat(75);
  h.reportHub([], { signedInAccount: longName });
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, 'A'.repeat(60));

  // Explicit null clears signed_in_account
  h.reportHub([], { signedInAccount: null });
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, null);

  // Signed-out Hub clears signed_in_account even if label was present
  h.reportHub([], { signedInAccount: 'Alice Example' });
  h.reportHub([], { authRequired: true, hasAppShell: false, signedInAccount: 'Alice Example' });
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, null);
}

async function testUnpinnedSingleHubSurvivesLoginToGuardTransition() {
  const h = createPoolHarness({
    maxTabs: 6,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: false, title: 'Google Gemini' }
    ]
  });
  h.reportTab(1, {
    url: 'https://gemini.google.com/app',
    hasAppShell: true,
    isTaskChat: false,
    isGenerating: false,
    anyPendingCard: false,
    sidebarLinks: []
  });
  h.advance(30000);
  await h.pool.reconcile();
  assert.strictEqual(h.tabs.length, 1, 'Sole unpinned /app tab must survive transition to guard mode');
  assert.strictEqual(h.tabs[0].pinned, false, 'Sole /app tab must remain unpinned static fallback (no HUB pinning)');
  assert.strictEqual(
    h.events.filter((e) => e.kind === 'non_task_tab_closed').length,
    0,
    'Newly pinned Hub tab must never be closed as non_task_tab_closed'
  );
}

async function testStaleCaptchaHubAutoReopensOnceAndRecovers() {
  const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=stale';
  const h = createPoolHarness({
    maxTabs: 6,
    initialTabs: [
      { id: 1, url: sorryUrl, pinned: true, title: 'https://gemini.google.com/app' },
      { id: 2, url: 'https://gemini.google.com/app', pinned: false, title: 'Google Gemini' }
    ]
  });
  h.reportTab(2, { url: 'https://gemini.google.com/app', hasAppShell: true });
  await h.pool.reconcile();
  h.advance(20000);
  await h.pool.reconcile();
  assert.strictEqual(h.pool.isCaptchaHalt(), false, 'First stale /sorry hub tab should auto-reopen and clear captchaHalt');
  assert(h.closedTabIds.includes(1), 'Stale /sorry hub tab should be closed');
  const reopened = h.tabs.find((t) => !t.pinned && t.url === 'https://gemini.google.com/app');
  assert(reopened, 'Replacement unpinned /app tab should be created');
  assert(
    h.events.some((e) => e.kind === 'captcha_tab_reopened' && e.fields.attempt === 1),
    'Expected captcha_tab_reopened event'
  );
}

async function testPersistentCaptchaHaltsAfterBoundedRetry() {
  const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=live';
  const h = createPoolHarness({
    maxTabs: 6,
    captchaGraceMs: 0,
    initialTabs: [
      { id: 1, url: sorryUrl, pinned: true, title: 'https://gemini.google.com/app' }
    ]
  });
  // Attempt 1 closes and reopens
  await h.pool.reconcile();
  assert.strictEqual(h.pool.isCaptchaHalt(), false);
  const reopenTab = h.tabs.find((t) => t.url === 'https://gemini.google.com/app');
  assert(reopenTab);
  // Immediately lands on /sorry again -> within cooldown, must halt without infinite reopen loop
  h.advance(3000);
  h.reportTab(reopenTab.id, { url: sorryUrl, hasAppShell: false, captchaChallenge: true });
  await h.pool.reconcile();
  assert.strictEqual(h.pool.isCaptchaHalt(), true, 'Immediate /sorry bounce after reopen must trigger captchaHalt');
  assert.strictEqual(h.events.filter((e) => e.kind === 'captcha_tab_reopened').length, 1);
}

async function testReloadBudgetExhaustedLatchesAcrossBuildSummary() {
  const chatUrl = 'https://gemini.google.com/app/budget00000001';
  const h = createPoolHarness({
    maxTabs: 4,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: chatUrl, pinned: false }
    ]
  });
  h.reportHub([{ url: chatUrl, label: 'Stuck Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]);
  for (let i = 0; i < 6; i++) {
    h.advance(5000);
    h.reportHub([{ url: chatUrl, label: 'Stuck Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]);
    h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
    h.advance(125000);
    await h.pool.reconcile();
  }
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 2).length, 6, 'Expected 6 stall reloads before budget exhaustion');

  // 7th stall exhausts budget; repeated buildSummary() + reconcile() ticks must NOT spam reload_budget_exhausted
  h.advance(5000);
  h.reportHub([{ url: chatUrl, label: 'Stuck Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]);
  h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
  h.advance(125000);
  for (let i = 0; i < 5; i++) {
    await h.pool.reconcile();
    const sum = await h.pool.buildSummary();
    const t2 = sum.tabs.find((t) => t.url === chatUrl);
    assert.strictEqual(t2.state, 'RELOAD_BUDGET_PAUSED', 'buildSummary must preserve RELOAD_BUDGET_PAUSED');
    h.advance(1500);
  }
  const exhausted = h.diags.filter((d) => d.kind === 'reload_budget_exhausted');
  assert.strictEqual(exhausted.length, 1, `Expected exactly 1 reload_budget_exhausted diag, got ${exhausted.length}`);
}

async function testReloadBudgetResetsOnTabRotationToNewChat() {
  const oldUrl = 'https://gemini.google.com/app/oldchat0000001';
  const newUrl = 'https://gemini.google.com/app/newchat0000002';
  const h = createPoolHarness({
    maxTabs: 1,
    passiveGuard: true,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: oldUrl, pinned: false }
    ]
  });
  // Exhaust reload budget (6 reloads) on oldUrl in tab 2.
  for (let i = 0; i < 6; i++) {
    h.advance(5000);
    h.reportHub([{ url: oldUrl, label: 'Old Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]);
    h.reportTab(2, { url: oldUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
    h.advance(125000);
    await h.pool.reconcile();
  }
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 2).length, 6, 'Expected 6 reloads on oldUrl');

  // Rotate tab 2 to a completely different chat (newUrl) after HOT_PIN_MS expires while reloads remain in 1h window.
  h.advance(605000);
  h.reportTab(2, { url: oldUrl, isGenerating: false, anyPendingCard: false, domState: 'IDLE', lastMutTs: h.now() });
  h.reportHub([{ url: newUrl, label: 'New Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]);
  await h.pool.reconcile();
  assert.ok(h.events.some((e) => e.kind === 'tab_rotated' && e.fields.new_url === newUrl), 'Expected tab_rotated to newUrl');

  // A stall on newUrl must get its own reload budget instead of inheriting oldUrl's exhausted count.
  const reloadsBefore = h.reloadedTabIds.filter((r) => r.tabId === 2).length;
  h.advance(5000);
  h.reportTab(2, { url: newUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
  h.advance(125000);
  await h.pool.reconcile();
  assert.strictEqual(
    h.reloadedTabIds.filter((r) => r.tabId === 2).length,
    reloadsBefore + 1,
    'Rotated tab must reset reloadTimes and reload newUrl on first stall'
  );
  assert.strictEqual(
    h.diags.filter((d) => d.kind === 'reload_budget_exhausted' && d.url === newUrl).length,
    0,
    'Must not emit reload_budget_exhausted for newUrl after only 1 stall'
  );
}

async function testRemoteStallRefreshSurvivesUnhydratedNonTaskReport() {
  const chatUrl = 'https://gemini.google.com/app/stallrace00001';
  const h = createPoolHarness({
    maxTabs: 4,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: chatUrl, pinned: false }
    ]
  });
  h.reportHub([]);
  h.reportTab(2, { url: chatUrl, isTaskChat: true, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
  await h.pool.reconcile();

  // Advance 125s -> triggers remote_stall_refreshed
  h.advance(125000);
  await h.pool.reconcile();
  assert(h.events.some((e) => e.kind === 'remote_stall_refreshed'), 'Expected remote_stall_refreshed');

  // 3s later: Angular mounts basic shell before task DOM hydrates -> reports isTaskChat: false
  h.advance(3000);
  const t2 = h.tabs.find((t) => t.id === 2);
  h.pool.onContentReport(t2, 'doc-reloaded-2', {
    url: chatUrl, title: 'Google Gemini', hasAppShell: true, authRequired: false,
    isTaskChat: false, isGenerating: false, anyPendingCard: false, domState: 'IDLE'
  });
  await h.pool.reconcile();
  assert.strictEqual(h.closedTabIds.includes(2), false, 'Reloaded task tab must NOT be closed as non_task_tab_closed');
  assert.strictEqual(h.events.filter((e) => e.kind === 'non_task_tab_closed').length, 0);
}

async function testOrphanPassiveAppTabClosedAfterGrace() {
  const h = createPoolHarness({
    maxTabs: 4,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
      { id: 2, url: 'https://gemini.google.com/app', pinned: false }
    ]
  });
  h.reportHub([]);
  h.reportTab(2, { url: 'https://gemini.google.com/app', isTaskChat: false, isGenerating: false, anyPendingCard: false });
  await h.pool.reconcile();
  assert.strictEqual(h.closedTabIds.includes(2), false, 'Orphan /app tab must respect initial grace window');

  h.advance(16000);
  h.reportHub([]);
  await h.pool.reconcile();
  assert(h.closedTabIds.includes(2), 'Orphan PASSIVE /app tab must be closed after grace window');
  assert(h.events.some((e) => e.kind === 'orphan_hub_tab_closed'), 'Expected orphan_hub_tab_closed event');
  assert.strictEqual(h.closedTabIds.includes(1), false, 'Pinned HUB tab must remain open');
}

async function testStaleFlagNotifiedOnceWithoutPeriodicSoftSyncRetry() {
  const chatUrl = 'https://gemini.google.com/app/stalelatch0001';
  const h = createPoolHarness({
    maxTabs: 4,
    initialTabs: [
      { id: 2, url: chatUrl, pinned: false }
    ]
  });
  const links = [{ url: chatUrl, label: 'Orphan Flag', rank: 1, icons: ['flag'], priority: 2 }];
  h.reportTab(2, { url: chatUrl, isTaskChat: true, isGenerating: false, anyPendingCard: false, sidebarLinks: links });
  // Attempt 1 (soft sync), Attempt 2 (hard reload), Attempt 3 (stale_flag_orphaned_card)
  await h.pool.reconcile();
  h.advance(16000);
  await h.pool.reconcile();
  h.advance(16000);
  h.reportTab(2, { url: chatUrl, isTaskChat: true, isGenerating: false, anyPendingCard: false, sidebarLinks: links });
  await h.pool.reconcile();

  const softSyncsAtLatch = h.sentMessages.filter((m) => m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED').length;
  // Advance 15 minutes across 3 backoff windows -> must NOT re-emit or keep hammering soft-sync
  for (let i = 0; i < 3; i++) {
    h.advance(310000);
    h.reportHub(links);
    await h.pool.reconcile();
  }
  assert.strictEqual(h.diags.filter((d) => d.kind === 'stale_flag_orphaned_card').length, 1, 'stale_flag_orphaned_card must be emitted once per flag epoch');
  assert.strictEqual(h.sentMessages.filter((m) => m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED').length, softSyncsAtLatch, 'No periodic soft-sync retries after stale latch');
}

runHarnessTests([
  ['soft_sync_bounce_does_not_cool_or_duplicate', testSoftSyncBounceDoesNotCoolOrDuplicate],
  ['real_redirect_bounce_still_cools_after_grace', testRealRedirectBounceStillCoolsAfterGrace],
  ['fresh_passive_tab_not_hard_reloaded_during_initial_load', testFreshPassiveTabNotHardReloadedDuringInitialLoad],
  ['checking_stall_auto_reloads_and_reopens_with_backoff', testCheckingStallAutoReloadsAndReopensWithBackoff],
  ['duplicate_passive_tabs_are_deduplicated', testDuplicatePassiveTabsAreDeduplicated],
  ['stale_flag_chat_becomes_evictable_and_does_not_starve', testStaleFlagChatBecomesEvictableAndDoesNotStarve],
  ['history_tab_labeled_history', testHistoryTabLabeledHistory],
  ['unannounced_brief_hub_bounce_does_not_cool', testUnannouncedBriefHubBounceDoesNotCool],
  ['soft_sync_bounce_to_hub_does_not_reset_soft_sync_count', testSoftSyncBounceToHubDoesNotResetSoftSyncCount],
  ['dead_hub_push_channel_reloads_on_net_error_and_idle_heartbeat', testDeadHubPushChannelReloadsOnNetErrorAndIdleHeartbeat],
  ['flag_sync_escalates_from_soft_sync_to_hard_reload_to_stale_flag_diag', testFlagSyncEscalatesFromSoftSyncToHardReloadToStaleFlagDiag],
  ['stranded_app_soft_sync_escalates_to_hard_navigate_without_bounce_cool', testStrandedAppSoftSyncEscalatesToHardNavigateWithoutBounceCool],
  ['signed_in_account_propagates_and_clears_on_auth_required', testSignedInAccountPropagatesAndClearsOnAuthRequired],
  ['unpinned_single_hub_survives_login_to_guard_transition', testUnpinnedSingleHubSurvivesLoginToGuardTransition],
  ['stale_captcha_hub_auto_reopens_once_and_recovers', testStaleCaptchaHubAutoReopensOnceAndRecovers],
  ['persistent_captcha_halts_after_bounded_retry', testPersistentCaptchaHaltsAfterBoundedRetry],
  ['reload_budget_exhausted_latches_across_build_summary', testReloadBudgetExhaustedLatchesAcrossBuildSummary],
  ['reload_budget_resets_on_tab_rotation_to_new_chat', testReloadBudgetResetsOnTabRotationToNewChat],
  ['remote_stall_refresh_survives_unhydrated_non_task_report', testRemoteStallRefreshSurvivesUnhydratedNonTaskReport],
  ['orphan_passive_app_tab_closed_after_grace', testOrphanPassiveAppTabClosedAfterGrace],
  ['stale_flag_notified_once_without_periodic_soft_sync_retry', testStaleFlagNotifiedOnceWithoutPeriodicSoftSyncRetry],
  ['warm_tab_isolated_from_hub_and_orphan_reaping', async function testWarmTabIsolatedFromHubAndOrphanReaping() {
    const h = createPoolHarness({
      maxTabs: 4,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true },
        { id: 2, url: 'https://gemini.google.com/app', pinned: false }
      ]
    });
    h.warmTabIds.add(2);
    h.setWarmPoolStatus({ target: 1, tab_id: 2, ready: true, hits: 3, misses: 1 });
    h.reportHub([]);
    h.reportTab(2, { url: 'https://gemini.google.com/app', isTaskChat: false, isGenerating: false, anyPendingCard: false });
    await h.pool.reconcile();
    h.advance(30000);
    h.reportHub([]);
    await h.pool.reconcile();
    assert.strictEqual(h.closedTabIds.includes(2), false, 'WARM /app tab must NEVER be closed as an orphan PASSIVE tab');
    assert.strictEqual(h.events.some((e) => e.kind === 'orphan_hub_tab_closed'), false);
    const summary = await h.pool.buildSummary();
    const warmDto = summary.tabs.find((t) => t.role === 'WARM');
    assert(warmDto, 'Expected WARM role in buildSummary().tabs');
    assert.strictEqual(summary.tabs.some((t) => t.role === 'HUB' || t.is_hub), false, 'HUB role must remain retired');
    assert.strictEqual(summary.warm_pool.tab_id, 2);
    assert.strictEqual(summary.warm_pool.hits, 3);
  }],
  ['sidebar_and_account_piggyback_on_active_chat_tab_without_hub', async function testSidebarAndAccountPiggybackOnActiveChatTab() {
    const activeUrl = 'https://gemini.google.com/app/leased00000001';
    const hotUrl = 'https://gemini.google.com/app/hotflag00000002';
    const h = createPoolHarness({
      maxTabs: 4,
      passiveGuard: true,
      initialTabs: [
        { id: 2, url: activeUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(2, 'ls_active_commander');
    h.reportTab(2, {
      url: activeUrl,
      signedInAccount: 'Piggyback User',
      sidebarLinks: [{ url: hotUrl, label: 'Hot Flag', rank: 1, icons: ['flag'], priority: 2 }]
    });
    await h.pool.reconcile();
    const summary = await h.pool.buildSummary();
    assert.strictEqual(summary.signed_in_account, 'Piggyback User');
    assert.strictEqual(summary.sidebar_hot.length, 1);
    assert.strictEqual(summary.passive_guard, true);
    assert.strictEqual(h.tabs.some((t) => t.pinned), false, 'No pinned HUB tab should ever be created');
    assert(h.tabs.some((t) => t.url === hotUrl), 'Piggybacked sidebar flag must open passive worker tab');
  }],
  ['leased_tab_recovers_from_remote_stall_and_sidebar_flag', async function testLeasedTabRecoversFromRemoteStallAndSidebarFlag() {
    const chatUrl = 'https://gemini.google.com/app/3c172f793b2e706c';
    const h = createPoolHarness({
      maxTabs: 4,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true, title: 'Google Gemini' },
        { id: 2, url: chatUrl, pinned: false, title: 'Personal Agent Portfolio Patrol - Google Gemini' }
      ]
    });
    h.leaseByTabId.set(2, 'ls_b193277bd915');
    const links = [{ url: chatUrl, label: 'Personal Agent Portfolio Patrol', rank: 3, icons: ['flag', 'more_vert'], priority: 2 }];
    h.reportHub(links);
    h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING' });
    await h.pool.reconcile();

    // Advance past REMOTE_STALL_MS (120s) while sidebar shows flag and leased tab is stuck in THINKING
    h.advance(130000);
    h.reportHub(links);
    await h.pool.reconcile();

    const reloaded = h.reloadedTabIds.filter((r) => r.tabId === 2).length;
    assert(reloaded >= 1, 'Expected stalled LEASED tab in REMOTE_THINKING to be reloaded for recovery');
    assert(h.events.some((e) => e.kind === 'remote_stall_refreshed' && e.fields.url === chatUrl), 'Expected remote_stall_refreshed event for stalled LEASED tab');
  }],
  ['leased_tab_idle_with_sidebar_flag_escalates_soft_sync_and_reload', async function testLeasedTabIdleWithSidebarFlagEscalates() {
    const chatUrl = 'https://gemini.google.com/app/leasedflag000001';
    const h = createPoolHarness({
      maxTabs: 4,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true, title: 'Google Gemini' },
        { id: 2, url: chatUrl, pinned: false, title: 'Leased Flag Chat' }
      ]
    });
    h.leaseByTabId.set(2, 'ls_flag_worker');
    // Simulate warm-claimed tab whose intendedUrl was originally /app
    h.pool.markNavigating(2, 'https://gemini.google.com/app');
    const links = [{ url: chatUrl, label: 'Leased Flag Chat', rank: 1, icons: ['flag', 'more_vert'], priority: 2 }];
    h.reportHub(links);
    h.reportTab(2, { url: chatUrl, isGenerating: false, anyPendingCard: false, domState: 'IDLE' });
    await h.pool.reconcile();

    // First escalation: soft-sync via GAA_SOFT_SYNC_IF_NEEDED
    h.advance(20000);
    h.reportHub(links);
    await h.pool.reconcile();
    assert(
      h.sentMessages.some((m) => m.tabId === 2 && m.msg.type === 'GAA_SOFT_SYNC_IF_NEEDED' && m.msg.path === '/app/leasedflag000001'),
      'Expected GAA_SOFT_SYNC_IF_NEEDED for IDLE LEASED tab with sidebar flag'
    );

    // Second escalation: hard reload if flag still persists with no pending card
    h.advance(20000);
    h.reportHub(links);
    await h.pool.reconcile();
    assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 2).length, 1, 'Expected hard reload on second flag escalation for LEASED tab');
    assert.strictEqual(h.closedTabIds.includes(2), false, 'LEASED tab must never be closed during flag escalation');
  }],
  ['captcha_challenge_auto_focuses_sorry_tab', async function testCaptchaAutoFocusesSorryTab() {
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'captcha_challenge',
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true, active: true },
        { id: 2, url: 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app', pinned: false, active: false }
      ]
    });
    await h.pool.reconcile();
    h.advance(20000);
    await h.pool.reconcile();
    const sorryTab = h.tabs.find((t) => t.id === 2);
    assert.strictEqual(sorryTab.active, true, 'Expected /sorry tab to be auto-activated');
    assert(
      h.events.some((e) => e.kind === 'challenge_tab_focused' && e.fields.tab_id === 2 && e.fields.reason === 'captcha_challenge'),
      'Expected challenge_tab_focused event for /sorry tab'
    );
  }],
  ['auth_required_auto_focuses_login_tab', async function testAuthRequiredAutoFocusesLoginTab() {
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'auth_required',
      initialTabs: [
        { id: 1, url: 'https://accounts.google.com/v3/signin/identifier', pinned: false, active: false }
      ]
    });
    await h.pool.reconcile();
    assert.strictEqual(h.pool.getAuthState(), 'AUTH_REQUIRED');
    assert.strictEqual(h.tabs[0].active, true, 'Expected accounts.google.com login tab to be auto-activated');
    assert(
      h.events.some((e) => e.kind === 'challenge_tab_focused' && e.fields.tab_id === 1 && e.fields.reason === 'auth_required'),
      'Expected challenge_tab_focused event for login tab'
    );
  }],
  ['auto_resumes_guard_after_challenge_clears_but_not_ttl_expired', async function testAutoResumesGuardAfterChallengeClears() {
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'captcha_challenge',
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true, active: false },
        { id: 2, url: 'https://www.google.com/sorry/index', pinned: false, active: false }
      ]
    });
    h.reportHub([]);
    await h.pool.reconcile();
    assert.strictEqual(h.getMode(), 'standby', 'Must stay standby while /sorry tab is still open');
    assert.strictEqual(h.autoResumes.length, 0);

    // Human solves CAPTCHA -> tab leaves /sorry and lands on /app
    h.tabs[1].url = 'https://gemini.google.com/app';
    h.reportTab(2, { url: 'https://gemini.google.com/app', captchaChallenge: false, hasAppShell: true, authRequired: false });
    await h.pool.reconcile();
    assert.strictEqual(h.getMode(), 'guard', 'Expected auto-resume to guard once /sorry cleared and auth_state==OK');
    assert.strictEqual(h.getStopReason(), null);
    assert.deepStrictEqual(h.autoResumes, ['captcha_challenge']);
    assert(h.events.some((e) => e.kind === 'challenge_auto_resumed' && e.fields.prev_reason === 'captcha_challenge'));

    // Non-challenge standby (ttl_expired) must NOT auto-resume
    h.setMode('standby', 'ttl_expired');
    await h.pool.reconcile();
    assert.strictEqual(h.getMode(), 'standby', 'Non-challenge standby must not auto-resume');
    assert.strictEqual(h.autoResumes.length, 1);
  }],
  ['probes_newly_appeared_rank1_chat_without_icons_after_baseline', async function testProbesNewRank1Chat() {
    const h = createPoolHarness({
      maxTabs: 3,
      passiveGuard: true,
      initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: true, active: false }]
    });
    h.reportHub([
      { url: 'https://gemini.google.com/app/existing1', label: 'Existing 1', rank: 1, icons: ['more_vert'], priority: 0 },
      { url: 'https://gemini.google.com/app/existing2', label: 'Existing 2', rank: 2, icons: ['more_vert'], priority: 0 }
    ]);
    await h.pool.reconcile();
    assert.strictEqual(h.tabs.filter((t) => !t.pinned).length, 0, 'Baseline priority-0 chats must not be opened');

    h.reportHub([
      { url: 'https://gemini.google.com/app/newchat99', label: 'New Manual Chat', rank: 1, icons: ['more_vert'], priority: 0 },
      { url: 'https://gemini.google.com/app/existing1', label: 'Existing 1', rank: 2, icons: ['more_vert'], priority: 0 },
      { url: 'https://gemini.google.com/app/existing2', label: 'Existing 2', rank: 3, icons: ['more_vert'], priority: 0 }
    ]);
    await h.pool.reconcile();
    const opened = h.tabs.filter((t) => !t.pinned);
    assert.strictEqual(opened.length, 1, 'Expected new rank-1 priority-0 chat to be probed into PASSIVE pool');
    assert.strictEqual(opened[0].url, 'https://gemini.google.com/app/newchat99');
  }],
  ['worker_only_default_disables_passive_sidebar_scanning', async function testWorkerOnlyDefaultDisablesPassiveSidebarScanning() {
    const leasedUrl = 'https://gemini.google.com/app/worker00000001';
    const flaggedUrl = 'https://gemini.google.com/app/flagged0000002';
    const h = createPoolHarness({
      maxTabs: 4,
      passiveGuard: false,
      initialTabs: [
        { id: 1, url: leasedUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(1, 'ls_worker_1');
    h.reportTab(1, {
      url: leasedUrl,
      signedInAccount: 'Worker Account',
      sidebarLinks: [{ url: flaggedUrl, label: 'Flagged Chat', rank: 1, icons: ['flag'], priority: 2 }]
    });
    await h.pool.reconcile();
    assert.strictEqual(h.tabs.length, 1, 'Worker-only mode must NOT open passive tabs from sidebar');
    const sum = await h.pool.buildSummary();
    assert.strictEqual(sum.passive_guard, false);
    assert.strictEqual(sum.sidebar_hot.length, 0);
    assert.strictEqual(sum.signed_in_account, 'Worker Account', 'signed_in_account must still piggyback in worker-only mode');

    // Close all tabs -> static fallback opens ONLY at 0 tabs
    h.tabs.length = 0;
    h.leaseByTabId.clear();
    await h.pool.reconcile();
    assert.strictEqual(h.tabs.length, 1, 'Static fallback tab must open at 0 tabs');
    assert.strictEqual(h.tabs[0].pinned, false);
    assert.strictEqual(h.tabs[0].url, 'https://gemini.google.com/app');
  }],
  ['pool_full_preempts_pure_thinking_passive_tab_never_leased_or_pending', async function testPoolFullPreemptsPureThinkingPassiveTab() {
    const leasedUrl = 'https://gemini.google.com/app/leased00000001';
    const pendingUrl = 'https://gemini.google.com/app/pending0000002';
    const thinkingUrl = 'https://gemini.google.com/app/thinking000003';
    const urgentUrl = 'https://gemini.google.com/app/urgentflag0004';
    const h = createPoolHarness({
      maxTabs: 3,
      tabStaggerSec: 1,
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: leasedUrl, pinned: false },
        { id: 2, url: pendingUrl, pinned: false },
        { id: 3, url: thinkingUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(1, 'ls_leased_1');
    const links = [
      { url: urgentUrl, label: 'Urgent Flag', rank: 1, icons: ['flag'], priority: 2 },
      { url: thinkingUrl, label: 'Cloud Thinking', rank: 2, icons: ['progress_activity'], priority: 1 }
    ];
    h.reportTab(1, { url: leasedUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', sidebarLinks: links });
    h.reportTab(2, { url: pendingUrl, isGenerating: false, anyPendingCard: true, domState: 'WAITING_APPROVAL' });
    h.reportTab(3, { url: thinkingUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING' });

    // Recent click (<3s ago) protects Tab 3 from immediate preemption
    h.pool.getRec(3).lastClickTs = h.now();
    await h.pool.reconcile();
    assert.strictEqual(h.tabs.find((t) => t.id === 3).url, thinkingUrl, 'Recent click <3s ago must protect pure THINKING tab');

    // After 4s (>=3s), priority>=2 flag preempts pure cloud-THINKING PASSIVE Tab 3, never touching LEASED Tab 1 or pending Tab 2
    h.advance(4000);
    h.reportTab(1, { url: leasedUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', sidebarLinks: links });
    h.reportTab(2, { url: pendingUrl, isGenerating: false, anyPendingCard: true, domState: 'WAITING_APPROVAL' });
    h.reportTab(3, { url: thinkingUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING' });
    await h.pool.reconcile();
    assert.strictEqual(h.tabs.find((t) => t.id === 3).url, urgentUrl, 'Priority>=2 flag must preempt pure THINKING PASSIVE tab');
    assert.strictEqual(h.tabs.find((t) => t.id === 1).url, leasedUrl, 'LEASED tab must NEVER be preempted');
    assert.strictEqual(h.tabs.find((t) => t.id === 2).url, pendingUrl, 'PASSIVE tab with anyPendingCard must NEVER be preempted');
    assert(
      h.events.some((e) => e.kind === 'tab_rotated' && e.fields.new_url === urgentUrl && e.fields.preempted_thinking === true),
      'Expected tab_rotated event with preempted_thinking=true'
    );
  }],
  ['strict_per_tab_captcha_isolation_preserves_healthy_tabs', async function testStrictPerTabCaptchaIsolation() {
    const leasedUrl = 'https://gemini.google.com/app/leased00000001';
    const passiveUrl = 'https://gemini.google.com/app/passive0000002';
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app/bad0003';
    const h = createPoolHarness({
      maxTabs: 4,
      mode: 'standby',
      stopReason: 'captcha_challenge',
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: leasedUrl, pinned: false },
        { id: 2, url: passiveUrl, pinned: false },
        { id: 3, url: sorryUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(1, 'ls_healthy_1');
    h.reportTab(1, { url: leasedUrl, anyPendingCard: true, captchaChallenge: false, hasAppShell: true });
    h.reportTab(2, { url: passiveUrl, anyPendingCard: false, captchaChallenge: false, hasAppShell: true });
    h.reportTab(3, { url: sorryUrl, anyPendingCard: false, captchaChallenge: true, hasAppShell: false });
    h.advance(20000);
    await h.pool.reconcile();

    const summary = await h.pool.buildSummary();
    const dto1 = summary.tabs.find((t) => t.url === leasedUrl);
    const dto2 = summary.tabs.find((t) => t.url === passiveUrl);
    const dto3 = summary.tabs.find((t) => t.url === sorryUrl);
    assert.strictEqual(dto1.state, 'WAITING_APPROVAL', 'Healthy LEASED tab must stay WAITING_APPROVAL during per-tab CAPTCHA');
    assert.strictEqual(dto1.captcha_challenge, false);
    assert.strictEqual(dto2.state, 'WATCHING', 'Healthy PASSIVE tab must stay WATCHING during per-tab CAPTCHA');
    assert.strictEqual(dto2.captcha_challenge, false);
    assert.strictEqual(dto3.state, 'CAPTCHA_HALT', 'Challenged /sorry tab must be isolated as CAPTCHA_HALT');
    assert.strictEqual(dto3.captcha_challenge, true);
  }],
  ['reload_budget_clears_on_card_approval_and_dom_progress', async function testReloadBudgetClearsOnCardApprovalAndDomProgress() {
    const chatUrl = 'https://gemini.google.com/app/progress000001';
    const h = createPoolHarness({
      maxTabs: 4,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true },
        { id: 2, url: chatUrl, pinned: false }
      ]
    });
    for (let i = 0; i < 6; i++) {
      h.advance(5000);
      h.reportHub([{ url: chatUrl, label: 'Long Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]);
      h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
      h.advance(125000);
      await h.pool.reconcile();
    }
    h.advance(5000);
    h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
    h.advance(125000);
    await h.pool.reconcile();
    let sum = await h.pool.buildSummary();
    assert.strictEqual(sum.tabs.find((t) => t.url === chatUrl).state, 'RELOAD_BUDGET_PAUSED');

    // Real DOM progress clears RELOAD_BUDGET_PAUSED immediately
    h.advance(3000);
    h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
    sum = await h.pool.buildSummary();
    assert.notStrictEqual(
      sum.tabs.find((t) => t.url === chatUrl).state,
      'RELOAD_BUDGET_PAUSED',
      'New DOM mutation must clear RELOAD_BUDGET_PAUSED'
    );

    // Trigger exhaustion again, then instant auto_approved card (noteClick without reconcile seeing anyPendingCard=true)
    h.advance(125000);
    await h.pool.reconcile();
    sum = await h.pool.buildSummary();
    assert.strictEqual(sum.tabs.find((t) => t.url === chatUrl).state, 'RELOAD_BUDGET_PAUSED');

    h.advance(2000);
    h.pool.noteClick(2);
    h.reportTab(2, { url: chatUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });
    sum = await h.pool.buildSummary();
    assert.notStrictEqual(
      sum.tabs.find((t) => t.url === chatUrl).state,
      'RELOAD_BUDGET_PAUSED',
      'Card approval (noteClick) must clear RELOAD_BUDGET_PAUSED'
    );

    // After card approval resets budget, a later stall must reload instead of immediately re-exhausting
    const reloadsBefore = h.reloadedTabIds.filter((r) => r.tabId === 2).length;
    h.advance(125000);
    await h.pool.reconcile();
    assert.strictEqual(
      h.reloadedTabIds.filter((r) => r.tabId === 2).length,
      reloadsBefore + 1,
      'Card approval must replenish reload budget for subsequent tool turns'
    );
  }],
  ['leased_tab_stranded_at_hub_recovers_via_lease_chat_url', async function testLeasedTabStrandedAtHubRecoversViaLeaseChatUrl() {
    const hubUrl = 'https://gemini.google.com/app';
    const chatUrl = 'https://gemini.google.com/app/strandedlease01';
    const h = createPoolHarness({
      maxTabs: 4,
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: hubUrl, pinned: false },
        { id: 2, url: hubUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(2, 'ls_stranded_01');
    h.leaseChatUrlByTabId.set(2, chatUrl);
    h.reportHub([{ url: chatUrl, label: 'Stranded Leased Critic', rank: 1, icons: ['progress_activity'], priority: 1 }]);
    h.reportTab(2, { url: hubUrl, isGenerating: true, anyPendingCard: false, domState: 'THINKING', lastMutTs: h.now() });

    // Stalled >120s at /app while lease already knows canonical /app/<id> -> must navigate tab to canonical chatUrl
    h.advance(125000);
    await h.pool.reconcile();
    const t2 = h.tabs.find((t) => t.id === 2);
    assert.strictEqual(t2.url, chatUrl, 'Stalled leased tab stranded at /app must navigate to canonical lease.chatUrl');
    assert.ok(
      h.events.some((e) => e.kind === 'remote_stall_refreshed' && e.fields.url === chatUrl),
      'Must emit remote_stall_refreshed targeting canonical lease.chatUrl'
    );
  }],
  ['captcha_pending_grace_suppresses_halt_focus_close_and_reload', async function testCaptchaPendingGraceSuppressesActions() {
    const okUrl = 'https://gemini.google.com/app/ok00000001';
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app/chat0002';
    const h = createPoolHarness({
      maxTabs: 4,
      mode: 'guard',
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: okUrl, pinned: false, active: true },
        { id: 2, url: 'https://gemini.google.com/app/chat0002', pinned: false, active: false }
      ]
    });
    h.reportTab(1, { url: okUrl, hasAppShell: true });
    h.reportTab(2, { url: 'https://gemini.google.com/app/chat0002', hasAppShell: true, isGenerating: true, domState: 'THINKING' });
    // Advance so tab 2 would otherwise be considered stalled (>120s), then hit /sorry
    h.advance(130000);
    h.reportTab(2, { url: sorryUrl, captchaChallenge: true, hasAppShell: false, isGenerating: true });
    await h.pool.reconcile();

    const summary1 = await h.pool.buildSummary();
    const dto2 = summary1.tabs.find((t) => t.url === sorryUrl);
    assert.strictEqual(summary1.captcha_halt, false, 'Global captcha_halt must stay false during 20s grace');
    assert.strictEqual(h.pool.isCaptchaHalt(), false, 'isCaptchaHalt() must stay false during 20s grace');
    assert.strictEqual(dto2.state, 'CAPTCHA_PENDING', 'Challenged tab must report CAPTCHA_PENDING during grace');
    assert.strictEqual(dto2.captcha_challenge, false, 'Confirmed captcha_challenge flag must stay false during grace');
    assert.strictEqual(h.tabs.find((t) => t.id === 2).active, false, 'Must NOT focus tab during CAPTCHA_PENDING grace');
    assert.strictEqual(h.closedTabIds.length, 0, 'Must NOT close/reopen tab during CAPTCHA_PENDING grace');
    assert.strictEqual(h.reloadedTabIds.length, 0, 'checkStallAndReload must stay frozen during CAPTCHA_PENDING grace');

    // Still under 20s (19s) -> remains CAPTCHA_PENDING
    h.advance(19000);
    await h.pool.reconcile();
    const summary2 = await h.pool.buildSummary();
    assert.strictEqual(summary2.captcha_halt, false, 'Must remain non-halted at 19s (<20s)');
    assert.strictEqual(summary2.tabs.find((t) => t.url === sorryUrl).state, 'CAPTCHA_PENDING');
    assert.strictEqual(h.closedTabIds.length, 0);
  }],
  ['captcha_pending_in_grace_recovery_resets_timer_seamlessly', async function testCaptchaPendingInGraceRecovery() {
    const chatUrl = 'https://gemini.google.com/app/chat0003';
    const sorryUrl = 'https://www.google.com/sorry/index?continue=' + chatUrl;
    const h = createPoolHarness({
      maxTabs: 4,
      mode: 'guard',
      passiveGuard: true,
      initialTabs: [{ id: 1, url: chatUrl, pinned: false, active: false }]
    });
    h.leaseByTabId.set(1, 'ls_recover');
    h.reportTab(1, { url: sorryUrl, captchaChallenge: true, hasAppShell: false });
    await h.pool.reconcile();
    assert.strictEqual(h.pool.isCaptchaHalt(), false);
    assert(h.pool.getRec(1).captchaFirstSeenAt > 0, 'captchaFirstSeenAt must be recorded on first detection');

    // Clears after 10s -> seamless recovery, captchaFirstSeenAt reset to 0
    h.advance(10000);
    h.reportTab(1, { url: chatUrl, captchaChallenge: false, hasAppShell: true });
    await h.pool.reconcile();
    assert.strictEqual(h.pool.getRec(1).captchaFirstSeenAt, 0, 'captchaFirstSeenAt must reset to 0 on recovery');
    const sOk = await h.pool.buildSummary();
    assert.strictEqual(sOk.captcha_halt, false);
    assert.strictEqual(sOk.tabs[0].state, 'WATCHING');

    // Second transient hit gets a fresh full 20s window (advancing 15s is still CAPTCHA_PENDING)
    h.reportTab(1, { url: sorryUrl, captchaChallenge: true, hasAppShell: false });
    h.advance(15000);
    await h.pool.reconcile();
    assert.strictEqual(h.pool.isCaptchaHalt(), false, 'Second transient hit must get a fresh 20s grace window');
    const sPending = await h.pool.buildSummary();
    assert.strictEqual(sPending.tabs[0].state, 'CAPTCHA_PENDING');
  }],
  ['captcha_pending_escalates_to_captcha_halt_after_grace_and_custom_grace', async function testCaptchaEscalatesAfterGrace() {
    const chatUrl = 'https://gemini.google.com/app/chat0004';
    const sorryUrl = 'https://www.google.com/sorry/index?continue=' + chatUrl;
    const h = createPoolHarness({
      maxTabs: 4,
      mode: 'guard',
      passiveGuard: true,
      initialTabs: [{ id: 1, url: chatUrl, pinned: false, active: false }]
    });
    h.leaseByTabId.set(1, 'ls_escalate');
    h.reportTab(1, { url: sorryUrl, captchaChallenge: true, hasAppShell: false });
    await h.pool.reconcile();
    assert.strictEqual(h.pool.isCaptchaHalt(), false);

    // Advance >= 20s -> escalates to full CAPTCHA_HALT and focuses challenge tab
    h.advance(20000);
    await h.pool.reconcile();
    const sHalt = await h.pool.buildSummary();
    assert.strictEqual(h.pool.isCaptchaHalt(), true, 'Must escalate to captchaHalt after >= 20s');
    assert.strictEqual(sHalt.captcha_halt, true);
    assert.strictEqual(sHalt.tabs[0].state, 'CAPTCHA_HALT');
    assert.strictEqual(sHalt.tabs[0].captcha_challenge, true);
    assert.strictEqual(h.tabs[0].active, true, 'Must focus challenged tab after grace expiry');

    // Custom captchaGraceMs=0 escalates immediately without waiting
    const hZero = createPoolHarness({
      maxTabs: 4,
      mode: 'guard',
      captchaGraceMs: 0,
      initialTabs: [{ id: 2, url: sorryUrl, pinned: false, active: false }]
    });
    hZero.leaseByTabId.set(2, 'ls_zero');
    hZero.reportTab(2, { url: sorryUrl, captchaChallenge: true, hasAppShell: false });
    await hZero.pool.reconcile();
    assert.strictEqual(hZero.pool.isCaptchaHalt(), true, 'captchaGraceMs=0 must escalate immediately');
  }],
  ['cross_tab_sidebar_signal_diff_restricted_to_active_carrier_no_flapping', async function testCrossTabSidebarNoFlapping() {
    const cleanUrl = 'https://gemini.google.com/app/chatflap0001';
    const abuseUrl = cleanUrl + '?google_abuse=GOOGLE_ABUSE_EXEMPTION%3Dabc123';
    const h = createPoolHarness({
      maxTabs: 4,
      mode: 'guard',
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true, title: 'Google Gemini' },
        { id: 2, url: cleanUrl, pinned: false, title: 'Duplicate Tab' }
      ]
    });
    const linksA = [{ url: abuseUrl, label: 'Flap Chat', rank: 1, icons: ['flag'], priority: 2 }];
    const linksB = [{ url: cleanUrl, label: 'Flap Chat', rank: 1, icons: [], priority: 0 }];

    // Tab 1 establishes initial baseline as active sidebar carrier
    h.reportTab(1, { url: 'https://gemini.google.com/app', sidebarLinks: linksA });
    let sigs = h.diags.filter((d) => d.kind === 'sidebar_signal_changed');
    assert.strictEqual(sigs.length, 1, 'Initial carrier report must emit 1 sidebar_signal_changed');
    assert.strictEqual(sigs[0].fields.chat_id, 'chatflap0001');
    assert.strictEqual(sigs[0].fields.url, cleanUrl, 'Emitted URL must strip ?google_abuse= query string');

    // Rapid alternating reports from Tab 2 (conflicting sidebar) and Tab 1 must NOT flap
    for (let i = 0; i < 10; i++) {
      h.advance(100);
      h.reportTab(2, { url: cleanUrl, sidebarLinks: linksB });
      h.advance(100);
      h.reportTab(1, { url: 'https://gemini.google.com/app', sidebarLinks: linksA });
    }
    sigs = h.diags.filter((d) => d.kind === 'sidebar_signal_changed');
    assert.strictEqual(sigs.length, 1, `Duplicate tab must not flap sidebar_signal_changed; got ${sigs.length}`);

    // When active carrier Tab 1 navigates away, Tab 2 takes over and emits a genuine transition
    h.advance(6000);
    h.pool.markNavigating(1, 'https://gemini.google.com/app/otherchat01');
    h.reportTab(2, {
      url: cleanUrl,
      sidebarLinks: [{ url: cleanUrl, label: 'Flap Chat', rank: 1, icons: ['progress_activity'], priority: 1 }]
    });
    sigs = h.diags.filter((d) => d.kind === 'sidebar_signal_changed');
    assert.strictEqual(sigs.length, 2, 'Carrier failover must allow genuine sidebar_signal_changed transition');
  }],
  ['standby_captcha_heal_waits_5min_replaces_open_before_close_and_releases_lease', async function testStandbyCaptchaHeal5MinOpenBeforeCloseAndLease() {
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=ep1';
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'captcha_challenge',
      captchaGraceMs: 0,
      initialTabs: [{ id: 1, url: sorryUrl, pinned: false, active: true }]
    });
    h.leaseByTabId.set(1, 'ls_stale_sorry');
    await h.pool.reconcile();
    assert.strictEqual(h.tabOps.length, 0, 'Must arm 5-min timer without immediate replacement');

    h.advance(299_000);
    await h.pool.reconcile();
    assert.strictEqual(h.tabOps.length, 0, 'Must not replace before 5-min (300s) timer expires');

    h.advance(1_000);
    await h.pool.reconcile();
    const createIdx = h.tabOps.findIndex((o) => o.op === 'create' && o.url === 'https://gemini.google.com/app');
    const removeIdx = h.tabOps.findIndex((o) => o.op === 'remove' && o.tabId === 1);
    assert(createIdx >= 0, 'Must create replacement /app tab after 5-min wait');
    assert(removeIdx > createIdx, 'Must strictly open replacement /app tab BEFORE removing old /sorry tab');
    assert(h.tabOps[removeIdx].openCountBefore >= 2, 'Chromium must never reach 0 tabs during replacement');
    assert.strictEqual(h.leaseByTabId.has(1), false, 'Must release stale worker lease on old /sorry tab');
    assert(h.releasedLeaseTabIds.includes(1), 'releaseTabLease must be called for old /sorry tab');
    assert.strictEqual(h.sentMessages.filter((m) => m.tabId === 1).length, 0, 'Must never interact with /sorry DOM');
    const ev = h.events.find((e) => e.kind === 'captcha_standby_tab_replaced');
    assert(ev && ev.fields.attempt === 1 && ev.fields.max_attempts === 2 && ev.fields.released_lease_id === 'ls_stale_sorry');
  }],
  ['standby_captcha_heal_caps_at_2_retries_then_stops_permanently', async function testStandbyCaptchaHealCapsAtTwoRetries() {
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=cap';
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'captcha_challenge',
      captchaGraceMs: 0,
      initialTabs: [{ id: 1, url: sorryUrl, pinned: false, active: true }]
    });
    // Arm & fire retry 1 after 5 min
    await h.pool.reconcile();
    h.advance(300_000);
    await h.pool.reconcile();
    assert.strictEqual(h.events.filter((e) => e.kind === 'captcha_standby_tab_replaced').length, 1);

    // Replacement bounces back to /sorry -> arm & fire retry 2 after another 5 min
    const tabAfter1 = h.tabs[0];
    tabAfter1.url = sorryUrl;
    h.reportTab(tabAfter1.id, { url: sorryUrl, hasAppShell: false, captchaChallenge: true });
    await h.pool.reconcile();
    h.advance(300_000);
    await h.pool.reconcile();
    assert.strictEqual(h.events.filter((e) => e.kind === 'captcha_standby_tab_replaced').length, 2);

    // Replacement 2 bounces back to /sorry -> must stop permanently in human standby
    const tabAfter2 = h.tabs[0];
    tabAfter2.url = sorryUrl;
    h.reportTab(tabAfter2.id, { url: sorryUrl, hasAppShell: false, captchaChallenge: true });
    await h.pool.reconcile();
    h.advance(600_000);
    await h.pool.reconcile();
    assert.strictEqual(h.events.filter((e) => e.kind === 'captcha_standby_tab_replaced').length, 2, 'Must never exceed 2 retries');
    assert.strictEqual(h.events.filter((e) => e.kind === 'captcha_standby_heal_exhausted').length, 1);
    const st = h.pool.getStandbyHealState();
    assert.strictEqual(st.retryCount, 2);
    assert.strictEqual(st.exhausted, true);
  }],
  ['standby_captcha_heal_resets_counter_on_healthy_recovery_and_auto_resumes', async function testStandbyCaptchaHealResetsOnHealthyRecovery() {
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=rec';
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'captcha_challenge',
      captchaGraceMs: 0,
      initialTabs: [{ id: 1, url: sorryUrl, pinned: false, active: true }]
    });
    await h.pool.reconcile();
    h.advance(300_000);
    await h.pool.reconcile();
    assert.strictEqual(h.pool.getStandbyHealState().retryCount, 1);

    // Replacement lands on authenticated /app -> triggers AUTO_RESUME_GUARD
    const newTab = h.tabs[0];
    h.reportTab(newTab.id, { url: 'https://gemini.google.com/app', hasAppShell: true, authRequired: false, captchaChallenge: false });
    await h.pool.reconcile();
    assert.strictEqual(h.getMode(), 'guard', 'Must trigger AUTO_RESUME_GUARD on healthy /app recovery');
    assert.deepStrictEqual(h.autoResumes, ['captcha_challenge']);

    // Brief bounce to /sorry before 2-min healthy window must NOT reset retry counter
    h.advance(30_000);
    h.setMode('standby', 'captcha_challenge');
    newTab.url = sorryUrl;
    h.reportTab(newTab.id, { url: sorryUrl, hasAppShell: false, captchaChallenge: true });
    await h.pool.reconcile();
    assert.strictEqual(h.pool.getStandbyHealState().retryCount, 1, 'Retry count must not reset before 2-min healthy window');

    // Now recover to authenticated /app and remain healthy for >= 2 min -> counter resets to 0
    newTab.url = 'https://gemini.google.com/app';
    h.reportTab(newTab.id, { url: 'https://gemini.google.com/app', hasAppShell: true, authRequired: false, captchaChallenge: false });
    await h.pool.reconcile();
    assert.strictEqual(h.getMode(), 'guard');
    h.advance(120_000);
    h.reportTab(newTab.id, { url: 'https://gemini.google.com/app', hasAppShell: true, authRequired: false, captchaChallenge: false });
    await h.pool.reconcile();
    assert.strictEqual(h.pool.getStandbyHealState().retryCount, 0, 'Retry count must reset to 0 after 2-min healthy recovery');
    assert.strictEqual(h.pool.getStandbyHealState().exhausted, false);
  }],
  ['standby_captcha_heal_aborts_remove_if_create_fails', async function testStandbyCaptchaHealAbortsRemoveIfCreateFails() {
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=fail';
    const h = createPoolHarness({
      mode: 'standby',
      stopReason: 'captcha_challenge',
      captchaGraceMs: 0,
      failTabCreate: true,
      initialTabs: [{ id: 1, url: sorryUrl, pinned: false, active: true }]
    });
    await h.pool.reconcile();
    h.advance(300_000);
    await h.pool.reconcile();
    assert.strictEqual(h.closedTabIds.length, 0, 'Must never remove last /sorry tab when chrome.tabs.create fails');
    assert.strictEqual(h.tabs.length, 1);
    assert.strictEqual(h.pool.getStandbyHealState().retryCount, 0);
  }],
  ['history_tabs_do_not_consume_passive_budget_slots', async function testHistoryTabsDoNotConsumePassiveBudgetSlots() {
    const histUrl = 'https://gemini.google.com/app/hist000000000001';
    const flagUrl = 'https://gemini.google.com/app/flag000000000001';
    const h = createPoolHarness({
      maxTabs: 2,
      tabStaggerSec: 1,
      historyInIsLeased: false,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: false },
        { id: 2, url: histUrl, pinned: false }
      ]
    });
    h.historyTabIds.add(2);
    h.reportHub([{ url: flagUrl, label: 'Flagged Approval Chat', rank: 1, icons: ['flag'], priority: 2 }]);
    h.reportTab(2, { url: histUrl, isGenerating: false, anyPendingCard: false });
    h.advance(2000);
    await h.pool.reconcile();

    const opened = h.events.filter((e) => e.kind === 'tab_opened' && e.fields.url === flagUrl);
    assert.strictEqual(opened.length, 1, 'History tab must not consume passiveBudget; flagged chat should open in free slot');
    assert.strictEqual(h.tabs.find((t) => t.id === 2)?.url, histUrl, 'History tab must never be rotated');
    const blocked = h.diags.filter((d) => d.kind === 'pool_open_blocked' && d.fields.reason === 'pool_full_no_victim');
    assert.strictEqual(blocked.length, 0, 'Must not report pool_full_no_victim when only a history tab occupies slot');
  }],
  ['priority2_flagged_chat_bypasses_10s_stagger_cooldown', async function testPriority2FlaggedChatBypasses10sStaggerCooldown() {
    const flag1 = 'https://gemini.google.com/app/flag111111111111';
    const flag2 = 'https://gemini.google.com/app/flag222222222222';
    const think1 = 'https://gemini.google.com/app/thnk111111111111';
    const h = createPoolHarness({
      maxTabs: 4,
      tabStaggerSec: 10,
      initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: false }]
    });
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 2, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    assert(h.tabs.some((t) => t.url === flag1), 'First flagged chat should open immediately');

    // At +1s (< 2s FLAG_STAGGER_MS), even priority>=2 waits
    h.advance(1000);
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: flag2, label: 'Flag 2', rank: 2, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 3, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    assert(!h.tabs.some((t) => t.url === flag2), 'Flag 2 should still wait under 2s fast-path stagger');

    // At +2.5s (>= 2s FLAG_STAGGER_MS, < 10s staggerMs), priority 1 stays blocked
    h.advance(1500);
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 2, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    assert(!h.tabs.some((t) => t.url === think1), 'Priority 1 chat must still obey full 10s staggerMs');

    // With flag2 present at +2.5s, priority>=2 bypasses the 10s stagger cooldown
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: flag2, label: 'Flag 2', rank: 2, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 3, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    assert(h.tabs.some((t) => t.url === flag2), 'Priority>=2 flagged chat must open within <=2s fast-path stagger');

    // After full 10s from last open, priority 1 opens normally
    h.advance(10000);
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: flag2, label: 'Flag 2', rank: 2, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 3, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    assert(h.tabs.some((t) => t.url === think1), 'Priority 1 chat should open after full 10s staggerMs');
  }],
  ['leased_tab_with_sorry_intended_url_and_abuse_query_recovers_flagged_chat', async function testLeasedTabWithSorryIntendedUrlAndAbuseQueryRecoversFlaggedChat() {
    const hubUrl = 'https://gemini.google.com/app';
    const abuseHubUrl = 'https://gemini.google.com/app?google_abuse=GOOGLE_ABUSE_EXEMPTION_123';
    const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app/sorrychat0001';
    const canonicalChatUrl = 'https://gemini.google.com/app/sorrychat0001';
    const dirtyLeaseUrl = 'https://gemini.google.com/app/sorrychat0001?google_abuse=TRANSIENT_456';
    const h = createPoolHarness({
      maxTabs: 4,
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: hubUrl, pinned: false },
        { id: 2, url: abuseHubUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(2, 'ls_sorry_01');
    h.leaseChatUrlByTabId.set(2, dirtyLeaseUrl);
    h.pool.markNavigating(2, sorryUrl);
    h.reportHub([{ url: canonicalChatUrl, label: 'Flagged After Captcha', rank: 1, icons: ['flag'], priority: 2 }]);
    h.reportTab(2, { url: abuseHubUrl, hasAppShell: true, isGenerating: false, anyPendingCard: false });

    h.advance(30000);
    await h.pool.reconcile();
    const t2 = h.tabs.find((t) => t.id === 2);
    assert.strictEqual(t2.url, canonicalChatUrl, 'Leased tab with /sorry intendedUrl must remount to canonical lease chatUrl (stripping ?google_abuse=)');
    assert.ok(
      h.events.some((e) => e.kind === 'sidebar_flag_hard_reloaded' && e.fields.url === canonicalChatUrl),
      'Must emit sidebar_flag_hard_reloaded targeting canonical lease chatUrl'
    );
  }],
  ['leased_tab_with_non_chat_intended_url_falls_back_to_canonical_lease_url', async function testLeasedTabWithNonChatIntendedUrlFallsBackToCanonicalLeaseUrl() {
    const hubUrl = 'https://gemini.google.com/app';
    const abuseHubUrl = 'https://gemini.google.com/app?google_abuse=GOOGLE_ABUSE_789';
    const nonChatIntendedUrl = 'https://gemini.google.com/settings';
    const canonicalChatUrl = 'https://gemini.google.com/app/nonchatlease1';
    const dirtyLeaseUrl = 'https://gemini.google.com/app/nonchatlease1?google_abuse=DROP_ME';
    const h = createPoolHarness({
      maxTabs: 4,
      passiveGuard: true,
      initialTabs: [
        { id: 1, url: hubUrl, pinned: false },
        { id: 2, url: abuseHubUrl, pinned: false }
      ]
    });
    h.leaseByTabId.set(2, 'ls_nonchat_01');
    h.leaseChatUrlByTabId.set(2, dirtyLeaseUrl);
    h.pool.markNavigating(2, nonChatIntendedUrl);
    h.reportHub([{ url: canonicalChatUrl, label: 'Flagged Non-Chat Drift', rank: 1, icons: ['flag'], priority: 2 }]);
    h.reportTab(2, { url: abuseHubUrl, hasAppShell: true, isGenerating: false, anyPendingCard: false });

    h.advance(30000);
    await h.pool.reconcile();
    const t2 = h.tabs.find((t) => t.id === 2);
    assert.strictEqual(t2.url, canonicalChatUrl, 'Leased tab with non-chat intendedUrl must remount to canonical lease chatUrl');
    assert.ok(
      h.events.some((e) => e.kind === 'sidebar_flag_hard_reloaded' && e.fields.url === canonicalChatUrl),
      'Must emit sidebar_flag_hard_reloaded targeting canonical lease chatUrl'
    );
  }],
  ['stagger_cooldown_diag_only_emitted_for_priority2_with_priority_field', async function testStaggerCooldownDiagOnlyForPriority2() {
    const flag1 = 'https://gemini.google.com/app/flga111111111111';
    const flag2 = 'https://gemini.google.com/app/flgb222222222222';
    const think1 = 'https://gemini.google.com/app/thka111111111111';
    const h = createPoolHarness({
      maxTabs: 4,
      tabStaggerSec: 10,
      initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: false }]
    });
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 2, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    h.advance(1000);
    h.reportHub([
      { url: flag1, label: 'Flag 1', rank: 1, icons: ['flag'], priority: 2 },
      { url: flag2, label: 'Flag 2', rank: 2, icons: ['flag'], priority: 2 },
      { url: think1, label: 'Think 1', rank: 3, icons: ['progress_activity'], priority: 1 }
    ]);
    await h.pool.reconcile();
    const staggerDiags = h.diags.filter((d) => d.kind === 'pool_open_blocked' && d.fields.reason === 'stagger_cooldown');
    assert.strictEqual(staggerDiags.filter((d) => d.fields.url === think1).length, 0, 'priority=1 must not emit stagger_cooldown diag');
    const flag2Diags = staggerDiags.filter((d) => d.fields.url === flag2);
    assert.strictEqual(flag2Diags.length, 1, 'priority>=2 must emit stagger_cooldown diag when throttled');
    assert.strictEqual(flag2Diags[0].fields.priority, 2, 'stagger_cooldown diag must include priority field');
  }],
  ['dedupe_skips_bare_origin_and_non_chat_landing_urls', async function testDedupeSkipsBareOriginAndNonChatLandingUrls() {
    const h = createPoolHarness({
      maxTabs: 5,
      tabStaggerSec: 1,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true },
        { id: 2, url: 'https://gemini.google.com/', pinned: false },
        { id: 3, url: 'https://gemini.google.com/?usp=chrome_ntp', pinned: false },
        { id: 4, url: 'https://gemini.google.com/settings', pinned: false },
        { id: 5, url: 'https://gemini.google.com/settings/', pinned: false }
      ]
    });
    h.reportHub([]);
    await h.pool.reconcile();

    assert.strictEqual(h.closedTabIds.length, 0, `Bare origin and non-chat URLs must not be dedupe-closed, closed: ${JSON.stringify(h.closedTabIds)}`);
    const dupClosed = h.events.filter((e) => e.kind === 'duplicate_tab_closed');
    assert.strictEqual(dupClosed.length, 0, `Must not emit duplicate_tab_closed for bare origin or non-chat URLs, got: ${JSON.stringify(dupClosed)}`);
    for (const id of [2, 3, 4, 5]) {
      assert(h.tabs.some((t) => t.id === id), `Expected tab ${id} to remain open`);
    }
  }],
  ['flag_escalation_waits_for_tab_and_nav_settle', async function testFlagEscalationWaitsForTabAndNavSettle() {
    const chatUrl = 'https://gemini.google.com/app/freshflag0000001';
    const h = createPoolHarness({
      maxTabs: 4,
      tabStaggerSec: 1,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true },
        { id: 2, url: chatUrl, pinned: false }
      ]
    });
    const links = [{ url: chatUrl, label: 'Fresh Flagged Chat', rank: 1, icons: ['flag'], priority: 2 }];
    h.reportHub(links);
    h.reportTab(2, { url: chatUrl, hasAppShell: false, anyPendingCard: false });

    // ~490ms after creation: must NOT soft-sync or hard-reload
    h.advance(490);
    await h.pool.reconcile();
    assert.strictEqual(h.reloadedTabIds.length, 0, 'Fresh tab must not be hard-reloaded at 490ms');
    assert.strictEqual(
      h.events.filter((e) => e.kind === 'sidebar_flag_soft_synced' || e.kind === 'sidebar_flag_hard_reloaded').length,
      0,
      'Fresh tab must not escalate before FLAG_ESCALATE_MS'
    );

    // At 14s (< 15s FLAG_ESCALATE_MS): still must NOT escalate
    h.advance(13510);
    await h.pool.reconcile();
    assert.strictEqual(h.reloadedTabIds.length, 0, 'Tab younger than FLAG_ESCALATE_MS must not be hard-reloaded');

    // Past 15s: now eligible to escalate (no appShell -> hard reload)
    h.advance(1000);
    await h.pool.reconcile();
    assert.strictEqual(
      h.events.filter((e) => e.kind === 'sidebar_flag_hard_reloaded').length,
      1,
      'Expected hard reload after FLAG_ESCALATE_MS settles'
    );

    // After markNavigating, escalation timer must reset until FLAG_ESCALATE_MS elapses from navTs
    h.pool.markNavigating(2, chatUrl);
    h.advance(500);
    h.reportHub(links);
    await h.pool.reconcile();
    assert.strictEqual(
      h.events.filter((e) => e.kind === 'sidebar_flag_hard_reloaded' || e.kind === 'sidebar_flag_soft_synced').length,
      1,
      'Freshly navigated tab must not escalate before navTs settles for FLAG_ESCALATE_MS'
    );
  }],
  ['pending_url_tab_retains_rec_and_mounted', async function testPendingUrlTabRetainsRecAndMounted() {
    const pendingChat = 'https://gemini.google.com/app/pending000000001';
    const h = createPoolHarness({
      maxTabs: 3,
      tabStaggerSec: 1,
      initialTabs: [{ id: 1, url: 'https://gemini.google.com/app', pinned: true }]
    });
    h.reportHub([{ url: pendingChat, label: 'Pending Chat', rank: 1, icons: ['flag'], priority: 2 }]);
    h.tabs.push({ id: 2, url: '', pendingUrl: pendingChat, pinned: false, title: '' });
    h.pool.ensureRec(2, pendingChat, 'Pending Chat');

    h.advance(2000);
    await h.pool.reconcile();

    const rec = h.pool.getRec(2);
    assert(rec, 'Expected byTabId record for freshly created tab with empty url and pendingUrl to be preserved');
    assert.strictEqual(rec.intendedUrl, pendingChat, 'Expected intendedUrl to be retained when url is empty and pendingUrl is set');
    assert.strictEqual(h.events.filter((e) => e.kind === 'tab_opened').length, 0, 'Must not spawn duplicate tab_opened for tab already loading via pendingUrl');
    assert.strictEqual(h.tabs.filter((t) => !t.pinned).length, 1, 'Expected single passive tab for pendingChat');

    const summary = await h.pool.buildSummary();
    assert(summary.tabs.some((t) => t.intended_url === pendingChat), 'Expected buildSummary() to include tab matched via pendingUrl');
  }],
  ['captcha_sorry_continue_counted_in_mounted_no_duplicate_or_block', async function testCaptchaSorryContinueCountedInMounted() {
    const chatUrl = 'https://gemini.google.com/app/capchat000000001';
    const sorryUrl = `https://www.google.com/sorry/index?continue=${chatUrl}`;
    const h = createPoolHarness({
      maxTabs: 2,
      tabStaggerSec: 1,
      captchaGraceMs: 20000,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true },
        { id: 2, url: sorryUrl, pinned: false, title: 'https://www.google.com/sorry/index' }
      ]
    });
    h.leaseByTabId.set(1, 'lease-hub');
    h.reportHub([{ url: chatUrl, label: 'Flagged Captcha Chat', rank: 1, icons: ['flag'], priority: 2 }]);

    h.advance(2000);
    await h.pool.reconcile();

    assert.strictEqual(h.events.filter((e) => e.kind === 'tab_opened').length, 0, 'Must not spawn duplicate passive tab for /sorry/index?continue=<chatUrl>');
    const blocked = h.diags.filter((d) => d.kind === 'pool_open_blocked' && d.fields.reason === 'pool_full_no_victim');
    assert.strictEqual(blocked.length, 0, `Must not emit pool_open_blocked (pool_full_no_victim), got: ${JSON.stringify(blocked)}`);
  }],
  ['captcha_sorry_encoded_continue_counted_in_mounted', async function testCaptchaSorryEncodedContinueCountedInMounted() {
    const chatUrl = 'https://gemini.google.com/app/capenc0000000001';
    const sorryUrl = `https://www.google.com/sorry/index?continue=${encodeURIComponent(chatUrl)}&q=EhAo`;
    const h = createPoolHarness({
      maxTabs: 2,
      tabStaggerSec: 1,
      captchaGraceMs: 20000,
      initialTabs: [
        { id: 1, url: 'https://gemini.google.com/app', pinned: true },
        { id: 2, url: sorryUrl, pinned: false, title: 'https://www.google.com/sorry/index' }
      ]
    });
    h.leaseByTabId.set(1, 'lease-hub');
    h.reportHub([{ url: chatUrl, label: 'Flagged Encoded Captcha Chat', rank: 1, icons: ['flag'], priority: 2 }]);

    h.advance(2000);
    await h.pool.reconcile();

    assert.strictEqual(h.events.filter((e) => e.kind === 'tab_opened').length, 0, 'Must not spawn duplicate passive tab for percent-encoded /sorry/index?continue=<chatUrl>');
    const blocked = h.diags.filter((d) => d.kind === 'pool_open_blocked' && d.fields.reason === 'pool_full_no_victim');
    assert.strictEqual(blocked.length, 0, `Must not emit pool_open_blocked (pool_full_no_victim) for encoded continue, got: ${JSON.stringify(blocked)}`);
  }],
  ['redirect_bounce_retry_logs_true_landed_url', async function testRedirectBounceRetryLogsTrueLandedUrl() {
    const deadUrl = 'https://gemini.google.com/app/bouncelanded0001';
    const hubUrl = 'https://gemini.google.com/app';
    const h = createPoolHarness({
      maxTabs: 5,
      tabStaggerSec: 1,
      initialTabs: [
        { id: 1, url: hubUrl, pinned: true },
        { id: 2, url: deadUrl, pinned: false }
      ]
    });
    h.reportHub([]);
    h.reportTab(2, { url: deadUrl });
    await h.pool.reconcile();

    h.advance(1000);
    h.reportTab(2, { url: hubUrl });
    h.advance(4000);
    h.reportTab(2, { url: hubUrl });

    const retries = h.events.filter((e) => e.kind === 'tab_redirect_bounce_retried');
    assert.strictEqual(retries.length, 1, 'Expected 1 tab_redirect_bounce_retried event');
    assert.strictEqual(retries[0].fields.intended_url, deadUrl, 'intended_url should be target chat URL');
    assert.strictEqual(retries[0].fields.landed_url, hubUrl, 'landed_url should capture /app before markNavigating mutates r.url');
  }],
  ['redirect_bounce_retry_does_not_reset_before_dwell_or_appshell', async function testRedirectBounceRetryDoesNotResetBeforeDwellOrAppShell() {
    const deadUrl = 'https://gemini.google.com/app/bouncereset00001';
    const goodUrl = 'https://gemini.google.com/app/bouncesettle0001';
    const hubUrl = 'https://gemini.google.com/app';
    const h = createPoolHarness({
      maxTabs: 5,
      tabStaggerSec: 1,
      initialTabs: [
        { id: 1, url: hubUrl, pinned: true },
        { id: 2, url: deadUrl, pinned: false },
        { id: 3, url: goodUrl, pinned: false }
      ]
    });
    h.reportHub([]);
    h.reportTab(2, { url: deadUrl });
    h.reportTab(3, { url: goodUrl });
    await h.pool.reconcile();

    // Tab 2 bounces to /app -> 1st retry
    h.advance(1000);
    h.reportTab(2, { url: hubUrl });
    h.advance(4000);
    h.reportTab(2, { url: hubUrl });
    assert.strictEqual(h.events.filter((e) => e.kind === 'tab_redirect_bounce_retried').length, 1);

    // Intermediate report on deadUrl (new document) without app shell must NOT reset bounceRetries
    const tab2 = h.tabs.find((x) => x.id === 2);
    h.advance(500);
    tab2.url = deadUrl;
    h.pool.onContentReport(tab2, 'doc-2-retry', { url: deadUrl, hasAppShell: false, authRequired: false, isTaskChat: true, domState: 'IDLE' });
    assert.strictEqual(h.pool.getRec(2).bounceRetries, 1, 'bounceRetries must not reset before hasAppShell');

    // Intermediate report on deadUrl with app shell but before 3000ms dwell must NOT reset bounceRetries
    h.advance(1000);
    h.pool.onContentReport(tab2, 'doc-2-retry', { url: deadUrl, hasAppShell: true, authRequired: false, isTaskChat: true, domState: 'IDLE' });
    assert.strictEqual(h.pool.getRec(2).bounceRetries, 1, 'bounceRetries must not reset before REDIRECT_BOUNCE_DWELL_MS');

    // Second bounce back to /app -> must cool down instead of looping
    h.advance(500);
    tab2.url = hubUrl;
    h.pool.onContentReport(tab2, 'doc-2-retry', { url: hubUrl, hasAppShell: true, authRequired: false, isTaskChat: false, domState: 'IDLE' });
    h.advance(4000);
    h.pool.onContentReport(tab2, 'doc-2-retry', { url: hubUrl, hasAppShell: true, authRequired: false, isTaskChat: false, domState: 'IDLE' });
    assert.strictEqual(h.events.filter((e) => e.kind === 'tab_redirect_bounce_retried').length, 1, 'Must not retry a second time');
    const cooled = h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled');
    assert.strictEqual(cooled.length, 1, 'Expected tab_redirect_bounce_cooled after 1 failed bounce retry');
    assert.strictEqual(cooled[0].fields.intended_url, deadUrl);
    assert.strictEqual(cooled[0].fields.landed_url, hubUrl);

    // Tab 3 bounces once, then genuinely settles on goodUrl with hasAppShell for >= 3000ms -> resets bounceRetries to 0
    const tab3 = h.tabs.find((x) => x.id === 3);
    h.advance(1000);
    h.reportTab(3, { url: hubUrl });
    h.advance(4000);
    h.reportTab(3, { url: hubUrl });
    assert.strictEqual(h.pool.getRec(3).bounceRetries, 1);
    h.advance(3500);
    tab3.url = goodUrl;
    h.pool.onContentReport(tab3, 'doc-3-retry', { url: goodUrl, hasAppShell: true, authRequired: false, isTaskChat: true, domState: 'IDLE' });
    assert.strictEqual(h.pool.getRec(3).bounceRetries, 0, 'bounceRetries should reset once navigation settles with hasAppShell >= REDIRECT_BOUNCE_DWELL_MS');
  }]
]);
