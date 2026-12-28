'use strict';

const assert = require('assert');
const { createVirtualClock, createFakeChromeTabs, loadSwModule, runHarnessTests } = require('./sw_vm_common');

function makeHarness(initialTabs = []) {
  const clock = createVirtualClock(1_700_000_000_000);
  const fakeTabs = createFakeChromeTabs({ initialTabs, startId: 200, clock });
  const events = [];
  const frames = [];
  const chrome = { tabs: fakeTabs.api };
  const sandbox = loadSwModule('bg_tab_telemetry.js', { clock, chrome });

  const leasedTabs = new Map();
  const warmTabs = new Set();
  const historyTabs = new Set();
  const usageTabs = new Set();
  const poolRecs = new Map();
  let hubTabId = 0;
  let wsConnected = true;

  const ctx = {
    getAppOrigin: () => 'https://gemini.google.com',
    getExtVersion: () => '4.0.32',
    isWsConnected: () => wsConnected,
    emitEvent: (kind, fields) => events.push({ kind, fields }),
    sendTabTelemetry: (frame) => frames.push(frame),
    getLeaseIdForTab: (id) => leasedTabs.get(id) || '',
    isWarmTab: (id) => warmTabs.has(id),
    isHistoryOnlyTab: (id) => historyTabs.has(id),
    isUsageTab: (id) => usageTabs.has(id),
    getPoolRec: (id) => poolRecs.get(id) || null,
    getHubTabId: () => hubTabId
  };

  const tel = sandbox.self.GautoTabTelemetry.createTabTelemetry(ctx);
  return {
    clock, fakeTabs, events, frames, tel, mod: sandbox.self.GautoTabTelemetry,
    leasedTabs, warmTabs, historyTabs, usageTabs, poolRecs,
    setHubTabId: (id) => { hubTabId = id; },
    setWsConnected: (v) => { wsConnected = v; }
  };
}

runHarnessTests([
  ['classifyUrlKind and sanitizeHost strip paths and query strings', async () => {
    const h = makeHarness();
    assert.strictEqual(h.mod.classifyUrlKind('https://gemini.google.com/app/abc12345'), 'chat');
    assert.strictEqual(h.mod.classifyUrlKind('https://gemini.google.com/app'), 'hub');
    assert.strictEqual(h.mod.classifyUrlKind('about:blank'), 'blank');
    assert.strictEqual(h.mod.classifyUrlKind('chrome://newtab/'), 'blank');
    assert.strictEqual(h.mod.classifyUrlKind('https://accounts.google.com/v3/signin?foo=secret'), 'auth');
    assert.strictEqual(h.mod.classifyUrlKind('https://example.com/page'), 'other');
    assert.strictEqual(h.mod.sanitizeHost('https://accounts.google.com/v3/signin?foo=secret'), 'accounts.google.com');
    assert.strictEqual(h.mod.sanitizeHost('chrome://newtab/?x=1'), 'chrome://newtab');
    assert.strictEqual(h.mod.sanitizeHost('about:blank#hash'), 'about:blank');
  }],

  ['noteCreated and noteClosed emit unified lifecycle fields and deduplicate onRemoved', async () => {
    const h = makeHarness();
    h.tel.noteCreated(10, {
      eventKind: 'tab_opened', role: 'PASSIVE', origin: 'pool_open',
      url: 'https://gemini.google.com/app/chat9999', extraFields: { url: 'https://gemini.google.com/app/chat9999' }
    });
    assert.strictEqual(h.events.length, 1);
    assert.strictEqual(h.events[0].kind, 'tab_opened');
    assert.strictEqual(h.events[0].fields.tab_id, 10);
    assert.strictEqual(h.events[0].fields.role, 'PASSIVE');
    assert.strictEqual(h.events[0].fields.origin, 'pool_open');
    assert.strictEqual(h.events[0].fields.url_kind, 'chat');

    h.clock.advance(125_000);
    h.tel.noteClosed(10, {
      eventKind: 'idle_passive_tab_closed', closeReason: 'idle_passive', role: 'PASSIVE',
      url: 'https://gemini.google.com/app/chat9999'
    });
    assert.strictEqual(h.events.length, 2);
    const closed = h.events[1].fields;
    assert.strictEqual(closed.tab_id, 10);
    assert.strictEqual(closed.role, 'PASSIVE');
    assert.strictEqual(closed.age_s, 125);
    assert.strictEqual(closed.idle_s, 125);
    assert.strictEqual(closed.had_chat, true);
    assert.strictEqual(closed.close_reason, 'idle_passive');

    // onRemoved after noteClosed must NOT double-emit external_tab_closed
    const emitted = h.tel.onTabRemoved(10);
    assert.strictEqual(emitted, false);
    assert.strictEqual(h.events.length, 2);
  }],

  ['onRemoved emits external_tab_closed fallback for externally closed tabs', async () => {
    const h = makeHarness();
    h.tel.noteTransition(22, { role: 'BLANK', origin: 'external', url: 'about:blank' });
    h.clock.advance(45_000);
    const emitted = h.tel.onTabRemoved(22);
    assert.strictEqual(emitted, true);
    assert.strictEqual(h.events.length, 1);
    assert.strictEqual(h.events[0].kind, 'external_tab_closed');
    assert.strictEqual(h.events[0].fields.tab_id, 22);
    assert.strictEqual(h.events[0].fields.role, 'BLANK');
    assert.strictEqual(h.events[0].fields.age_s, 45);
    assert.strictEqual(h.events[0].fields.had_chat, false);
    assert.strictEqual(h.events[0].fields.close_reason, 'external_closed');
  }],

  ['buildSnapshot counts all roles, unmanaged hosts, empty_count, idle, and discarded', async () => {
    const h = makeHarness([
      { id: 1, url: 'https://gemini.google.com/app/chat1111', active: false },
      { id: 2, url: 'https://gemini.google.com/app', active: false },
      { id: 3, url: 'https://gemini.google.com/app/chat2222', active: false, discarded: true },
      { id: 4, url: 'https://gemini.google.com/app', active: false },
      { id: 5, url: 'https://gemini.google.com/usage', active: false },
      { id: 6, url: 'https://gemini.google.com/app', active: false },
      { id: 7, url: 'about:blank', active: false },
      { id: 8, url: 'https://accounts.google.com/v3/signin?secret=xyz', active: false }
    ]);
    h.leasedTabs.set(1, 'ls_1');
    h.warmTabs.add(2);
    h.historyTabs.add(4);
    h.usageTabs.add(5);
    // Prime metadata, then advance 200s so tabs become idle > 180s
    await h.tel.buildSnapshot(h.clock.now());
    h.clock.advance(200_000);
    const snap = await h.tel.buildSnapshot(h.clock.now());
    assert.strictEqual(snap.total, 8);
    assert.strictEqual(snap.managed, 6);
    assert.strictEqual(snap.unmanaged, 2);
    assert.strictEqual(snap.by_role.leased, 1);
    assert.strictEqual(snap.by_role.warm, 1);
    assert.strictEqual(snap.by_role.passive, 1);
    assert.strictEqual(snap.by_role.history, 1);
    assert.strictEqual(snap.by_role.usage, 1);
    assert.strictEqual(snap.by_role.orphan_hub, 1);
    assert.strictEqual(snap.by_role.blank, 1);
    assert.strictEqual(snap.by_role.auth, 1);
    assert.strictEqual(snap.empty_count, 6);
    assert.strictEqual(snap.discarded, 1);
    assert.strictEqual(snap.idle_over_60s, 8);
    assert.strictEqual(snap.idle_over_180s, 8);
    assert.strictEqual(snap.max_idle_s, 200);
    assert.deepStrictEqual({ ...snap.unmanaged_hosts }, { 'about:blank': 1, 'accounts.google.com': 1 });
  }],

  ['maybeSample enforces 60s periodic cadence and 10s tab_delta cooldown', async () => {
    const h = makeHarness([{ id: 1, url: 'about:blank' }]);
    const first = await h.tel.maybeSample(h.clock.now());
    assert.strictEqual(first.reason, 'periodic');
    assert.strictEqual(h.frames.length, 1);

    // 5s later with a new tab -> throttled by 10s delta cooldown
    h.clock.advance(5_000);
    await h.fakeTabs.api.create({ url: 'about:blank' });
    const throttled = await h.tel.maybeSample(h.clock.now());
    assert.strictEqual(throttled, null);
    assert.strictEqual(h.frames.length, 1);

    // 6s later (11s since start) -> tab_delta fires
    h.clock.advance(6_000);
    const delta = await h.tel.maybeSample(h.clock.now());
    assert.strictEqual(delta.reason, 'tab_delta');
    assert.strictEqual(h.frames.length, 2);
    assert.strictEqual(h.frames[1].tabs.total, 2);

    // 55s later (66s since start) -> next periodic fires
    h.clock.advance(55_000);
    const nextPeriodic = await h.tel.maybeSample(h.clock.now());
    assert.strictEqual(nextPeriodic.reason, 'periodic');
    assert.strictEqual(h.frames.length, 3);
  }]
]);
