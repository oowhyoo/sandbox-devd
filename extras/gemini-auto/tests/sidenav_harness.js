'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { createVirtualClock, loadSwModule, runHarnessTests } = require('./sw_vm_common');

function createMemorySessionStorage(initial = {}) {
  const store = { ...initial };
  return {
    store,
    api: {
      async get(key) {
        if (typeof key === 'string') return { [key]: store[key] };
        return { ...store };
      },
      async set(obj) {
        Object.assign(store, obj);
      }
    }
  };
}

async function testSidenavBackoffPersistsAcrossSwRestartAndResetsOnSuccess() {
  const clock = createVirtualClock(1_000_000);
  const session = createMemorySessionStorage();
  const key = 'https://gemini.google.com/app';

  const sb1 = loadSwModule('bg_ui.js', { clock, chrome: { storage: { session: session.api } } });
  const b1 = sb1.self.GautoUI.createSidenavBackoff();
  await b1.rehydrate();

  assert.strictEqual(b1.getState(key, clock.now()).active, false);

  // Failure 1 -> 30s backoff
  const r1 = b1.recordResult(key, { ok: false, reason: 'no_menu_button' }, clock.now());
  assert.strictEqual(r1.failCount, 1);
  assert.strictEqual(r1.backoffUntilTs, clock.now() + 30000);
  assert.strictEqual(r1.active, true);

  // Simulated SW restart / tab reload 5s later: backoff MUST persist from chrome.storage.session
  clock.advance(5000);
  const sb2 = loadSwModule('bg_ui.js', { clock, chrome: { storage: { session: session.api } } });
  const b2 = sb2.self.GautoUI.createSidenavBackoff();
  await b2.rehydrate();
  const stAfterReload = b2.getState(key, clock.now());
  assert.strictEqual(stAfterReload.active, true, 'Backoff must persist across reload/SW restart');
  assert.strictEqual(stAfterReload.failCount, 1);

  // Expire first window -> Failure 2 -> 60s exponential backoff
  clock.advance(26000);
  assert.strictEqual(b2.getState(key, clock.now()).active, false);
  const r2 = b2.recordResult(key, { ok: false, reason: 'no_menu_button' }, clock.now());
  assert.strictEqual(r2.failCount, 2);
  assert.strictEqual(r2.backoffUntilTs, clock.now() + 60000);

  // Success resets state and clears persisted storage
  const rOk = b2.recordResult(key, { ok: true }, clock.now());
  assert.strictEqual(rOk.failCount, 0);
  assert.strictEqual(rOk.active, false);
  assert.strictEqual(Object.keys(session.store.gautoSidenavBackoffV1 || {}).length, 0);
}

function loadContentMainHarness({ clock, persistedBackoff = null, sidenavOpen = false, hasMenuBtn = false, pathname = '/app', href = 'https://gemini.google.com/app', passiveGuard = true, mode = 'guard', stopReason = null } = {}) {
  const sent = [];
  const reflexConfigs = [];
  const scheduledTimers = [];
  let nextTimerId = 1;
  let storageCb = null;

  const win = {
    location: { pathname, href, origin: 'https://gemini.google.com' },
    dispatchEvent() {},
    addEventListener() {},
    removeEventListener() {},
    CustomEvent: class CustomEvent { constructor(t, o) { this.type = t; this.detail = o?.detail; } },
    __GeminiReflexCore: {
      isSidenavOpen: () => sidenavOpen,
      findSidenavAnchor: () => ({ tagName: 'BARD-SIDENAV' }),
      dispatchHoverReveal: () => {},
      findSidenavMenuBtn: () => (hasMenuBtn ? { click() {} } : null),
      hasComposerStopButton: () => false,
      hasPendingElement: () => false,
      findConfirmCandidates: () => ({ anyPending: false }),
      classifyDomActivity: () => ({ domState: 'IDLE', hasStopButton: false, hasThinking: false, hasPendingCard: false }),
      isElementVisible: () => false,
      createPhaseTracker: () => ({ onDomSample() {}, onStreamStart() {}, onStreamEnd() {}, tick: () => ({ phase: 'IDLE' }), getPhase: () => 'IDLE', reset() {} }),
      mount: () => ({ setConfig(c) { reflexConfigs.push(c); }, getState: () => ({ enabled: true, loopPaused: false }), scanNow: () => ({ anyPending: false, triggered: 0 }), destroy() {} })
    }
  };
  win.top = win;

  const doc = {
    readyState: 'complete',
    hidden: false,
    title: 'Google Gemini',
    querySelector: (sel) => {
      if (sel.includes('ServiceLogin')) return null;
      if (sel.includes('SignOutOptions') || sel.includes('input-container') || sel.includes('bard-sidenav') || sel.includes('chat-app')) return { tagName: 'DIV', getAttribute: () => '' };
      return null;
    },
    querySelectorAll: () => [],
    addEventListener() {},
    removeEventListener() {}
  };

  const sandbox = {
    window: win,
    self: win,
    document: doc,
    location: win.location,
    Date: clock.FakeDate,
    URL,
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      scheduledTimers.push({ id, fn, runAt: clock.now() + Number(ms || 0), cleared: false });
      return id;
    },
    clearTimeout(id) {
      const t = scheduledTimers.find((x) => x.id === id);
      if (t) t.cleared = true;
    },
    chrome: {
      runtime: {
        id: 'ext-test',
        onMessage: { addListener() {}, removeListener() {} },
        sendMessage: async (msg) => {
          sent.push({ msg, ts: clock.now() });
          if (msg.type === 'GAUTO_STATE_REPORT') {
            return { ok: true, sidenavBackoff: persistedBackoff };
          }
          if (msg.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV') {
            return { ok: false, reason: 'no_menu_button', failCount: 1, backoffUntilTs: clock.now() + 30000 };
          }
          return { ok: true };
        }
      },
      storage: {
        local: {
          get(_defaults, cb) { storageCb = cb; }
        },
        onChanged: { addListener() {}, removeListener() {} }
      }
    },
    console
  };

  const code = fs.readFileSync(path.join(__dirname, '..', 'extension', 'content_main.js'), 'utf8');
  vm.runInNewContext(code, sandbox, { filename: 'content_main.js' });

  async function flushDueTimers() {
    while (true) {
      const due = scheduledTimers.filter((t) => !t.cleared && t.runAt <= clock.now()).sort((a, b) => a.runAt - b.runAt);
      if (due.length === 0) break;
      const next = due[0];
      next.cleared = true;
      next.fn();
      await Promise.resolve();
    }
  }

  return {
    sent,
    reflexConfigs,
    triggerInit() {
      storageCb({ settings: { enabled: true }, gaaServerState: { active: true, mode, stopReason, passiveGuard } });
    },
    flushDueTimers,
    setSidenavOpen(v) { sidenavOpen = v; }
  };
}

async function testContentMainPostReloadGraceWindowSuppressesEarlyNoMenuButton() {
  const clock = createVirtualClock(2_000_000);
  const h = loadContentMainHarness({ clock, sidenavOpen: false, hasMenuBtn: false });
  h.triggerInit();
  await Promise.resolve();

  // At t=+3s (classic live storm lag 2.3s-3.8s), MUST NOT fire GAUTO_TRUSTED_EXPAND_SIDENAV
  clock.advance(3000);
  await h.flushDueTimers();
  assert.strictEqual(
    h.sent.filter((m) => m.msg.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV').length,
    0,
    'Must suppress trusted sidenav expand during 12s post-reload grace window'
  );

  // After 12.5s grace window expires, if sidenav is still closed, it SHOULD attempt once
  clock.advance(10000);
  await h.flushDueTimers();
  assert.strictEqual(
    h.sent.filter((m) => m.msg.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV').length,
    1,
    'Must attempt sidenav expand once post-reload grace window elapses'
  );
}

async function testContentMainRespectsPersistedBackoffSyncedFromSwAfterReload() {
  const clock = createVirtualClock(3_000_000);
  const h = loadContentMainHarness({
    clock,
    persistedBackoff: { failCount: 2, backoffUntilTs: clock.now() + 60000, active: true },
    sidenavOpen: false,
    hasMenuBtn: false
  });
  h.triggerInit();
  await Promise.resolve();
  await Promise.resolve();

  // Even after the 12s grace window elapses, persisted 60s SW backoff must still suppress expand
  clock.advance(15000);
  await h.flushDueTimers();
  assert.strictEqual(
    h.sent.filter((m) => m.msg.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV').length,
    0,
    'Persisted SW backoff synced via GAUTO_STATE_REPORT must suppress expand after reload'
  );
}

async function testContentMainWorkerOnlySuppressesSidenavExpand() {
  const clock = createVirtualClock(4_000_000);
  const h = loadContentMainHarness({ clock, sidenavOpen: false, hasMenuBtn: false, passiveGuard: false });
  h.triggerInit();
  await Promise.resolve();
  clock.advance(20000);
  await h.flushDueTimers();
  assert.strictEqual(
    h.sent.filter((m) => m.msg.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV').length,
    0,
    'Worker-only mode (passiveGuard=false) must never trigger sidenav expansion'
  );
  const reports = h.sent.filter((m) => m.msg.type === 'GAUTO_STATE_REPORT');
  assert(reports.length > 0 && reports.every((r) => Array.isArray(r.msg.report?.sidebarLinks) && r.msg.report.sidebarLinks.length === 0));
}

async function testContentMainCaptchaStandbyKeepsHealthyTabGuardEnabled() {
  const clock = createVirtualClock(5_000_000);
  const healthy = loadContentMainHarness({
    clock,
    pathname: '/app/healthy00000001',
    href: 'https://gemini.google.com/app/healthy00000001',
    passiveGuard: false,
    mode: 'standby',
    stopReason: 'captcha_challenge'
  });
  healthy.triggerInit();
  await Promise.resolve();
  assert(healthy.reflexConfigs.length > 0);
  assert.strictEqual(
    healthy.reflexConfigs[healthy.reflexConfigs.length - 1].enabled,
    true,
    'Healthy tab must keep reflex guard ENABLED during standby(captcha_challenge)'
  );

  const sorry = loadContentMainHarness({
    clock,
    pathname: '/sorry/index',
    href: 'https://www.google.com/sorry/index?continue=https://gemini.google.com/app',
    passiveGuard: false,
    mode: 'standby',
    stopReason: 'captcha_challenge'
  });
  sorry.triggerInit();
  await Promise.resolve();
  assert(sorry.reflexConfigs.length > 0);
  assert.strictEqual(
    sorry.reflexConfigs[sorry.reflexConfigs.length - 1].enabled,
    false,
    'CAPTCHA-challenged /sorry tab must keep reflex guard DISABLED'
  );
}

async function testSidenavExpandDiagSuppressesTransientFirstNoMenuButton() {
  const clock = createVirtualClock(6_000_000);
  const session = createMemorySessionStorage();
  const sb = loadSwModule('bg_ui.js', { clock, chrome: { storage: { session: session.api } } });
  const { createSidenavBackoff, shouldEmitSidenavExpandDiag } = sb.self.GautoUI;
  assert.strictEqual(typeof shouldEmitSidenavExpandDiag, 'function', 'Expected GautoUI.shouldEmitSidenavExpandDiag');

  const backoff = createSidenavBackoff();
  await backoff.rehydrate();
  const key = 'https://gemini.google.com/app';

  // Fail #1 with no_menu_button -> transient hydration false positive, MUST be suppressed
  const r1 = backoff.recordResult(key, { ok: false, reason: 'no_menu_button' }, clock.now());
  assert.strictEqual(r1.failCount, 1);
  assert.strictEqual(
    shouldEmitSidenavExpandDiag({ ok: false, reason: 'no_menu_button' }, r1),
    false,
    'fail_count=1 no_menu_button must suppress sidenav_expand_failed warn'
  );

  // Fail #2 with no_menu_button -> persistent failure, MUST emit warn
  clock.advance(31000);
  const r2 = backoff.recordResult(key, { ok: false, reason: 'no_menu_button' }, clock.now());
  assert.strictEqual(r2.failCount, 2);
  assert.strictEqual(
    shouldEmitSidenavExpandDiag({ ok: false, reason: 'no_menu_button' }, r2),
    true,
    'fail_count>=2 no_menu_button must emit sidenav_expand_failed warn'
  );

  // Other failure reasons emit immediately on fail_count=1
  const rOther = backoff.recordResult(key + '/other', { ok: false, reason: 'expand_unverified' }, clock.now());
  assert.strictEqual(rOther.failCount, 1);
  assert.strictEqual(
    shouldEmitSidenavExpandDiag({ ok: false, reason: 'expand_unverified' }, rOther),
    true,
    'non-no_menu_button failures must emit immediately on fail_count=1'
  );

  // not_hub_or_history_tab and ok=true never emit
  assert.strictEqual(shouldEmitSidenavExpandDiag({ ok: false, reason: 'not_hub_or_history_tab' }, { failCount: 5 }), false);
  assert.strictEqual(shouldEmitSidenavExpandDiag({ ok: true }, { failCount: 0 }), false);

  // Verify background.js wires the predicate into GAUTO_TRUSTED_EXPAND_SIDENAV
  const bgSrc = fs.readFileSync(path.join(__dirname, '..', 'extension', 'background.js'), 'utf8');
  assert(bgSrc.includes('shouldEmitSidenavExpandDiag(res, nextBackoff)'), 'background.js must gate sidenav_expand_failed via shouldEmitSidenavExpandDiag');
}

async function testWarmAndUsageTabsSkipTrustedSidenavExpandWithoutDiag() {
  const clock = createVirtualClock(7_000_000);
  const session = createMemorySessionStorage();
  const runtimeListeners = [];
  const wsFrames = [];
  let expandCalls = 0;

  const loadExtScript = (f) => fs.readFileSync(path.join(__dirname, '..', 'extension', f), 'utf8');
  class FakeWebSocket {
    constructor() {
      this.readyState = 1;
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
    }
    send(raw) {
      try { wsFrames.push(JSON.parse(raw)); } catch (_) {}
    }
    close() { this.readyState = 3; }
  }
  FakeWebSocket.OPEN = 1;

  const bgSelf = {};
  const bgChrome = {
    runtime: {
      id: 'ext-test',
      getManifest: () => ({ version: '4.0.35' }),
      onMessage: { addListener: (fn) => runtimeListeners.push(fn) },
      onInstalled: { addListener: () => {} },
      onStartup: { addListener: () => {} }
    },
    storage: {
      managed: { get: async () => ({ role: 'server', bridgeUrl: 'ws://127.0.0.1:9223/ws' }) },
      local: { get: async () => ({}), set: async () => {} },
      session: session.api,
      onChanged: { addListener: () => {} }
    },
    action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {} },
    alarms: { create: () => {}, onAlarm: { addListener: () => {} } },
    notifications: { create: async () => {}, getAll: async () => ({}), clear: async () => true, onClicked: { addListener: () => {} } },
    windows: { update: async () => ({}) },
    tabs: {
      query: async () => [],
      get: async () => null,
      update: async () => ({}),
      sendMessage: async () => undefined,
      onUpdated: { addListener: () => {} },
      onRemoved: { addListener: () => {} }
    },
    scripting: { executeScript: async () => {}, registerContentScripts: async () => {}, unregisterContentScripts: async () => {} },
    webRequest: {
      onBeforeRequest: { addListener: () => {} },
      onCompleted: { addListener: () => {} },
      onErrorOccurred: { addListener: () => {} }
    },
    debugger: { attach: async () => {}, detach: async () => {}, sendCommand: async () => ({}), onDetach: { addListener: () => {} } }
  };

  const bgCtx = vm.createContext({
    self: bgSelf,
    chrome: bgChrome,
    Date: clock.FakeDate,
    console,
    URL,
    WebSocket: FakeWebSocket,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    importScripts: (...files) => {
      for (const f of files) {
        vm.runInContext(loadExtScript(f), bgCtx, { filename: f });
      }
      const origCreateUI = bgSelf.GautoUI.createForegroundUI;
      bgSelf.GautoUI.createForegroundUI = () => {
        const ui = origCreateUI();
        ui.performTrustedSidenavExpand = async () => {
          expandCalls += 1;
          return { ok: false, reason: 'expand_unverified' };
        };
        return ui;
      };
      const origCreateWarm = bgSelf.GautoWarm.createWarmController;
      bgSelf.GautoWarm.createWarmController = (ctx) => {
        const wc = origCreateWarm(ctx);
        wc.isWarmTab = (tid) => tid === 101;
        return wc;
      };
      const origCreateUsage = bgSelf.GautoUsage.createUsageController;
      bgSelf.GautoUsage.createUsageController = (ctx) => {
        const uc = origCreateUsage(ctx);
        uc.isUsageTab = (tid) => tid === 102;
        return uc;
      };
      const origCreatePool = bgSelf.GautoPool.createPoolController;
      bgSelf.GautoPool.createPoolController = (ctx) => {
        const pc = origCreatePool(ctx);
        pc.getRec = (tid) => {
          if (tid === 101 || tid === 102) return { tabId: tid, hasAppShell: true };
          if (tid === 103) return { tabId: tid, hasAppShell: true, role: 'WARM' };
          if (tid === 104) return { tabId: tid, hasAppShell: true, role: 'USAGE' };
          return null;
        };
        return pc;
      };
    }
  });
  bgSelf.chrome = bgChrome;
  vm.runInContext(loadExtScript('background.js'), bgCtx, { filename: 'background.js' });

  // Wait for syncManagedConfig() to flip serverRole=true and connect FakeWebSocket
  for (let i = 0; i < 10; i++) await Promise.resolve();
  assert(runtimeListeners.length > 0, 'background.js must register runtime.onMessage listener');

  const sendToBg = (msg, sender) => new Promise((resolve) => {
    runtimeListeners[0](msg, sender, resolve);
  });

  for (const [tid, label] of [[101, 'WARM(isWarmTab)'], [102, 'USAGE(isUsageTab)'], [103, 'WARM(pool.role)'], [104, 'USAGE(pool.role)']]) {
    const resp = await sendToBg(
      { type: 'GAUTO_TRUSTED_EXPAND_SIDENAV' },
      { tab: { id: tid, url: 'https://gemini.google.com/app' } }
    );
    assert.deepStrictEqual({ ...resp }, { ok: false, reason: 'warm_tab_skip' }, `${label} tab must return warm_tab_skip`);
  }

  assert.strictEqual(expandCalls, 0, 'WARM/USAGE tabs must never invoke performTrustedSidenavExpand');
  assert.strictEqual(
    wsFrames.filter((f) => f.type === 'DIAG' && f.kind === 'sidenav_expand_failed').length,
    0,
    'WARM/USAGE tabs must never emit sidenav_expand_failed'
  );
  assert.strictEqual(
    Object.keys(session.store.gautoSidenavBackoffV1 || {}).length,
    0,
    'WARM/USAGE tabs must never update sidenavBackoff'
  );
}

runHarnessTests([
  ['sidenav_backoff_persists_across_sw_restart_and_resets_on_success', testSidenavBackoffPersistsAcrossSwRestartAndResetsOnSuccess],
  ['content_main_post_reload_grace_window_suppresses_early_no_menu_button', testContentMainPostReloadGraceWindowSuppressesEarlyNoMenuButton],
  ['content_main_respects_persisted_backoff_synced_from_sw_after_reload', testContentMainRespectsPersistedBackoffSyncedFromSwAfterReload],
  ['content_main_worker_only_suppresses_sidenav_expand', testContentMainWorkerOnlySuppressesSidenavExpand],
  ['content_main_captcha_standby_keeps_healthy_tab_guard_enabled', testContentMainCaptchaStandbyKeepsHealthyTabGuardEnabled],
  ['sidenav_expand_diag_suppresses_transient_first_no_menu_button', testSidenavExpandDiagSuppressesTransientFirstNoMenuButton],
  ['warm_and_usage_tabs_skip_trusted_sidenav_expand_without_diag', testWarmAndUsageTabsSkipTrustedSidenavExpandWithoutDiag]
]);
