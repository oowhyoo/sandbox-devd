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

function loadContentMainHarness({ clock, persistedBackoff = null, sidenavOpen = false, hasMenuBtn = false }) {
  const sent = [];
  const scheduledTimers = [];
  let nextTimerId = 1;
  let storageCb = null;

  const win = {
    location: { pathname: '/app', href: 'https://gemini.google.com/app', origin: 'https://gemini.google.com' },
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
      mount: () => ({ setConfig() {}, getState: () => ({ enabled: true, loopPaused: false }), scanNow: () => ({ anyPending: false, triggered: 0 }), destroy() {} })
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
    triggerInit() {
      storageCb({ settings: { enabled: true }, gaaServerState: { active: true, mode: 'guard' } });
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

runHarnessTests([
  ['sidenav_backoff_persists_across_sw_restart_and_resets_on_success', testSidenavBackoffPersistsAcrossSwRestartAndResetsOnSuccess],
  ['content_main_post_reload_grace_window_suppresses_early_no_menu_button', testContentMainPostReloadGraceWindowSuppressesEarlyNoMenuButton],
  ['content_main_respects_persisted_backoff_synced_from_sw_after_reload', testContentMainRespectsPersistedBackoffSyncedFromSwAfterReload]
]);
