'use strict';

const assert = require('assert');
const {
  createVirtualClock,
  createFakeChromeTabs,
  loadSwModule,
  runHarnessTests
} = require('./sw_vm_common');

function createPoolHarness({ maxTabs = 4, tabStaggerSec = 1, initialTabs = [] } = {}) {
  const clock = createVirtualClock(1_000_000);
  const tabFake = createFakeChromeTabs({ initialTabs, startId: 100, clock });
  const { tabs, sentMessages, closedTabIds, reloadedTabIds } = tabFake;
  const events = [];
  const diags = [];
  const historyTabIds = new Set();
  const leaseByTabId = new Map();

  const sandbox = loadSwModule('bg_pool.js', { clock, chrome: { tabs: tabFake.api } });

  const ctx = {
    getMode: () => 'guard',
    getMaxTabs: () => maxTabs,
    getAppOrigin: () => 'https://gemini.google.com',
    getTabStaggerSec: () => tabStaggerSec,
    getTotalApproved: () => 0,
    getLastActivitySec: () => clock.now() / 1000,
    noteActivity: () => {},
    markDirty: () => {},
    emitEvent: (kind, fields = {}) => events.push({ kind, fields, ts: clock.now() }),
    emitDiag: (kind, severity = 'warn', fields = {}) => diags.push({ kind, severity, fields, ts: clock.now() }),
    isLeased: (tabId) => leaseByTabId.has(tabId) || historyTabIds.has(tabId),
    isHistoryTab: (tabId) => historyTabIds.has(tabId),
    getLeaseIdForTab: (tabId) => leaseByTabId.get(tabId) || '',
    getActiveLeaseCount: () => leaseByTabId.size,
    getLeasedNormUrls: () => [],
    onLeaseReport: () => {},
    ensureTabInjected: async () => {}
  };

  const pool = sandbox.self.GautoPool.createPoolController(ctx);

  return {
    pool,
    tabs,
    events,
    diags,
    sentMessages,
    closedTabIds,
    reloadedTabIds,
    historyTabIds,
    leaseByTabId,
    now: clock.now,
    advance: clock.advance,
    reportHub(sidebarLinks, extra = {}) {
      const hub = tabs.find((t) => t.pinned);
      assert(hub, 'Expected a pinned hub tab');
      pool.onContentReport(hub, 'hub-doc', {
        url: 'https://gemini.google.com/app',
        title: 'Google Gemini',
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

  // Genuine redirect to /app with NO soft-sync in progress; stays on /app past grace window
  h.advance(1000);
  h.reportTab(2, { url: 'https://gemini.google.com/app' });
  h.advance(4000);
  h.reportTab(2, { url: 'https://gemini.google.com/app' });

  const bounces = h.events.filter((e) => e.kind === 'tab_redirect_bounce_cooled');
  assert.strictEqual(bounces.length, 1, 'Expected genuine persistent /app redirect to cool');
  assert.strictEqual(h.pool.getRec(2).intendedUrl, 'https://gemini.google.com/app');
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
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true },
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
  const chatUrl = 'https://gemini.google.com/app/7f1906e98b0ac0af';
  const h = createPoolHarness({
    maxTabs: 4,
    tabStaggerSec: 1,
    initialTabs: [
      { id: 1, url: 'https://gemini.google.com/app', pinned: true }
    ]
  });
  const idleLinks = [{ url: chatUrl, label: 'Active Chat', rank: 1, icons: ['more_vert'], priority: 0 }];
  h.reportHub(idleLinks);
  await h.pool.reconcile();

  // 1) Network disconnect on Hub tab triggers Hub reload on next reconcile (after min cooldown)
  h.advance(50000);
  assert.strictEqual(typeof h.pool.onNetworkError, 'function', 'Expected pool.onNetworkError seam');
  h.pool.onNetworkError(1, 'net::ERR_CONNECTION_CLOSED');
  await h.pool.reconcile();
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 1).length, 1, 'Expected Hub reload on ERR_CONNECTION_CLOSED');

  // Re-report Hub healthy after reload, then keep sidebar motionless for 3+ minutes -> idle heartbeat reload
  h.advance(1000);
  h.reportHub(idleLinks);
  h.advance(185000);
  h.reportHub(idleLinks);
  await h.pool.reconcile();
  assert.strictEqual(h.reloadedTabIds.filter((r) => r.tabId === 1).length, 2, 'Expected Hub heartbeat reload after 3min of motionless sidebar');
  assert(h.events.some((e) => e.kind === 'hub_heartbeat_refreshed'), 'Expected hub_heartbeat_refreshed event');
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

  // Attempt 1 (immediate since lastSyncTs === 0): SPA soft-sync, 0 hard reloads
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
  const hubDto = summary.tabs.find((t) => t.role === 'HUB');
  assert.strictEqual(typeof hubDto.last_delta_s, 'number', 'Hub summary must expose last_delta_s');
  assert.strictEqual(typeof hubDto.hub_refresh_s, 'number', 'Hub summary must expose hub_refresh_s');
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

  // Try 1 fires GAA_SOFT_SYNC_IF_NEEDED, which hops tab 2 to /app and strands there because passive sidebar is collapsed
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

  // Non-pinned tab cannot overwrite Hub signed_in_account
  h.reportTab(2, { url: 'https://gemini.google.com/app/chat0000000001', signedInAccount: 'Other Person' });
  assert.strictEqual((await h.pool.buildSummary()).signed_in_account, 'Alice Example');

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
  assert.strictEqual(h.tabs[0].pinned, true, 'Sole /app tab must be pinned as Hub');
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
  assert.strictEqual(h.pool.isCaptchaHalt(), false, 'First stale /sorry hub tab should auto-reopen and clear captchaHalt');
  assert(h.closedTabIds.includes(1), 'Stale /sorry hub tab should be closed');
  const newHub = h.tabs.find((t) => t.pinned && t.url === 'https://gemini.google.com/app');
  assert(newHub, 'Replacement pinned /app hub tab should be created');
  assert(
    h.events.some((e) => e.kind === 'captcha_tab_reopened' && e.fields.role === 'HUB' && e.fields.attempt === 1),
    'Expected captcha_tab_reopened event for HUB'
  );
}

async function testPersistentCaptchaHaltsAfterBoundedRetry() {
  const sorryUrl = 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app&q=live';
  const h = createPoolHarness({
    maxTabs: 6,
    initialTabs: [
      { id: 1, url: sorryUrl, pinned: true, title: 'https://gemini.google.com/app' }
    ]
  });
  // Attempt 1 closes and reopens
  await h.pool.reconcile();
  assert.strictEqual(h.pool.isCaptchaHalt(), false);
  const reopenTab = h.tabs.find((t) => t.pinned);
  assert(reopenTab);
  // Immediately lands on /sorry again -> within cooldown, must halt without infinite reopen loop
  h.advance(3000);
  h.reportTab(reopenTab.id, { url: sorryUrl, hasAppShell: false, captchaChallenge: true });
  await h.pool.reconcile();
  assert.strictEqual(h.pool.isCaptchaHalt(), true, 'Immediate /sorry bounce after reopen must trigger captchaHalt');
  assert.strictEqual(h.events.filter((e) => e.kind === 'captcha_tab_reopened').length, 1);
}

runHarnessTests([
  ['soft_sync_bounce_does_not_cool_or_duplicate', testSoftSyncBounceDoesNotCoolOrDuplicate],
  ['real_redirect_bounce_still_cools_after_grace', testRealRedirectBounceStillCoolsAfterGrace],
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
  ['persistent_captcha_halts_after_bounded_retry', testPersistentCaptchaHaltsAfterBoundedRetry]
]);
