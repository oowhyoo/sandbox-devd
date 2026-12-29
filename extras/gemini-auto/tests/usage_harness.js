'use strict';

const assert = require('assert');
const { createVirtualClock, createFakeChromeTabs, loadSwModule, runHarnessTests } = require('./sw_vm_common');

function setupUsage(onSendMessage, { captchaHalt = false, authState = 'AUTHENTICATED' } = {}) {
  const clock = createVirtualClock(1_000_000);
  const tabs = createFakeChromeTabs({ clock, onSendMessage });
  let dirtyCount = 0;
  let curCaptcha = captchaHalt;
  let curAuth = authState;
  const sw = loadSwModule('bg_usage.js', {
    clock,
    chrome: { tabs: tabs.api }
  });
  const ctx = {
    isCaptchaHalt: () => curCaptcha,
    getAuthState: () => curAuth,
    getAppOrigin: () => 'https://gemini.google.com',
    ensureTabInjected: async () => {},
    markDirty: () => { dirtyCount += 1; }
  };
  const ctl = sw.self.GautoUsage.createUsageController(ctx);
  return {
    clock, tabs, ctl,
    getDirtyCount: () => dirtyCount,
    setCaptchaHalt: (v) => { curCaptcha = Boolean(v); },
    setAuthState: (v) => { curAuth = v; }
  };
}

runHarnessTests([
  ['initial valid fetch caches usage and marks dirty', async () => {
    const env = setupUsage(() => ({
      ok: true,
      ready: true,
      usage: { plan: 'Pro', current_pct: 42, weekly_pct: 68 }
    }));
    const out = await env.ctl.handleRpc('get_usage', { force: true });
    assert.strictEqual(out.httpStatus, 200);
    assert.strictEqual(out.data.cached, false);
    assert.strictEqual(out.data.usage.current_pct, 42);
    assert.strictEqual(out.data.usage.weekly_pct, 68);
    assert.strictEqual(env.getDirtyCount(), 1);
    assert.strictEqual(env.tabs.closedTabIds.length, 1);
  }],

  ['cache hit within max_age_sec skips tab creation', async () => {
    let calls = 0;
    const env = setupUsage(() => {
      calls += 1;
      return { ok: true, ready: true, usage: { current_pct: 15, weekly_pct: 30 } };
    });
    await env.ctl.handleRpc('get_usage', { force: true });
    env.clock.advance(10_000);
    const out = await env.ctl.handleRpc('get_usage', { max_age_sec: 60 });
    assert.strictEqual(calls, 1);
    assert.strictEqual(out.data.cached, true);
    assert.strictEqual(out.data.usage.current_pct, 15);
  }],

  ['ready===false timeout preserves last valid cached usage without markDirty', async () => {
    let mode = 'valid';
    const env = setupUsage(() => {
      if (mode === 'valid') {
        return { ok: true, ready: true, usage: { plan: 'Pro', current_pct: 52, weekly_pct: 69 } };
      }
      // Advance clock so pollUsageSnapshot hits its deadline cleanly.
      env.clock.advance(13_000);
      return { ok: true, ready: false, usage: null };
    });
    const first = await env.ctl.handleRpc('get_usage', { force: true });
    const firstFetchedAt = first.data.usage.fetched_at;
    mode = 'timeout';
    env.clock.advance(5_000);
    const second = await env.ctl.handleRpc('get_usage', { force: true });
    assert.strictEqual(second.httpStatus, 200);
    assert.strictEqual(second.data.ok, true);
    assert.strictEqual(second.data.cached, true);
    assert.strictEqual(second.data.stale, true);
    assert.strictEqual(second.data.reason, 'usage_not_ready_timeout');
    assert.strictEqual(second.data.usage.current_pct, 52);
    assert.strictEqual(second.data.usage.weekly_pct, 69);
    assert.strictEqual(second.data.usage.fetched_at, firstFetchedAt);
    assert.strictEqual(env.ctl.getCachedUsage().current_pct, 52);
    assert.strictEqual(env.getDirtyCount(), 1);
  }],

  ['ready===false timeout with no prior cache throws ERR_USAGE_EXTRACT_FAILED', async () => {
    const env = setupUsage(() => {
      env.clock.advance(13_000);
      return { ok: true, ready: false, usage: null };
    });
    await assert.rejects(
      () => env.ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 502 && err.code === 'ERR_USAGE_EXTRACT_FAILED'
    );
    assert.strictEqual(env.ctl.getCachedUsage(), null);
    assert.strictEqual(env.getDirtyCount(), 0);
  }],

  ['hard extract error preserves existing cached usage', async () => {
    let mode = 'valid';
    const env = setupUsage(() => {
      if (mode === 'valid') {
        return { ok: true, ready: true, usage: { current_pct: 25, weekly_pct: 40 } };
      }
      env.clock.advance(13_000);
      return { ok: false, ready: false, reason: 'not_usage_page' };
    });
    await env.ctl.handleRpc('get_usage', { force: true });
    mode = 'error';
    await assert.rejects(
      () => env.ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 502 && err.code === 'ERR_USAGE_EXTRACT_FAILED' && /not_usage_page/.test(err.message)
    );
    assert.strictEqual(env.ctl.getCachedUsage().current_pct, 25);
    assert.strictEqual(env.getDirtyCount(), 1);
  }],

  ['usage probe pauses immediately when captcha or auth_required active', async () => {
    const env = setupUsage(() => ({ ok: true, ready: true, usage: { current_pct: 10 } }), { captchaHalt: true });
    await assert.rejects(
      () => env.ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 429 && err.code === 'ERR_CAPTCHA_CHALLENGE'
    );
    assert.strictEqual(env.tabs.tabs.length, 0, 'Must not open /usage tab while captcha active');

    env.setCaptchaHalt(false);
    env.setAuthState('AUTH_REQUIRED');
    await assert.rejects(
      () => env.ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 401 && err.code === 'ERR_AUTH_REQUIRED'
    );
    assert.strictEqual(env.tabs.tabs.length, 0, 'Must not open /usage tab while auth_required');
  }],

  ['usage probe aborts mid-poll if challenge activates', async () => {
    const env = setupUsage(() => {
      env.setCaptchaHalt(true);
      return { ok: true, ready: false };
    });
    await assert.rejects(
      () => env.ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 429 && err.code === 'ERR_CAPTCHA_CHALLENGE'
    );
    assert.strictEqual(env.tabs.closedTabIds.length, 1, 'Temporary /usage tab must be closed on abort');
  }],

  ['concurrent call before 45s busy TTL throws ERR_USAGE_BUSY', async () => {
    let releaseFirst;
    const firstHold = new Promise((resolve) => { releaseFirst = resolve; });
    const env = setupUsage(async () => {
      await firstHold;
      return { ok: true, ready: true, usage: { current_pct: 10, weekly_pct: 20 } };
    });
    // Use real-ish delayed timers so timeout does not race the held promise.
    const realClock = createVirtualClock(1_000_000);
    const timers = new Map();
    let tid = 0;
    realClock.setTimeout = (fn, ms) => {
      const id = ++tid;
      const h = global.setTimeout(() => { timers.delete(id); fn(); }, Math.min(ms, 200));
      timers.set(id, h);
      return id;
    };
    realClock.clearTimeout = (id) => {
      const h = timers.get(id);
      if (h) { global.clearTimeout(h); timers.delete(id); }
    };
    const sw = loadSwModule('bg_usage.js', { clock: realClock, chrome: { tabs: env.tabs.api } });
    const ctl = sw.self.GautoUsage.createUsageController({
      isCaptchaHalt: () => false,
      getAuthState: () => 'AUTHENTICATED',
      getAppOrigin: () => 'https://gemini.google.com',
      ensureTabInjected: async () => {},
      markDirty: () => {}
    });
    const p1 = ctl.handleRpc('get_usage', { force: true });
    await new Promise((r) => setImmediate(r));
    realClock.advance(20_000);
    await assert.rejects(
      () => ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 409 && err.code === 'ERR_USAGE_BUSY'
    );
    releaseFirst();
    const out = await p1;
    assert.strictEqual(out.httpStatus, 200);
  }],

  ['45s busy TTL watchdog force-closes stale usageTabId and orphan /usage tabs and retries', async () => {
    const clock = createVirtualClock(1_000_000);
    const timers = new Map();
    let nextTimerId = 0;
    clock.setTimeout = (fn, ms) => {
      const id = ++nextTimerId;
      // Only fire short sleep timers immediately; hold long API timeouts unless never-resolving test wants them.
      if (ms <= 500) {
        const h = setImmediate(() => { timers.delete(id); fn(); });
        timers.set(id, { kind: 'imm', h });
      }
      return id;
    };
    clock.clearTimeout = (id) => {
      const entry = timers.get(id);
      if (entry) {
        if (entry.kind === 'imm') clearImmediate(entry.h);
        timers.delete(id);
      }
    };
    let sendCount = 0;
    const tabs = createFakeChromeTabs({
      clock,
      initialTabs: [
        { id: 50, url: 'https://gemini.google.com/app/keep-me' },
        { id: 51, url: 'https://gemini.google.com/usage' },
        { id: 52, url: 'https://gemini.google.com/usage?stale=1' },
        { id: 53, url: 'https://gemini.google.com/usage-settings' }
      ],
      onSendMessage: () => {
        sendCount += 1;
        if (sendCount === 1) return new Promise(() => {}); // permanently wedged first call
        return { ok: true, ready: true, usage: { plan: 'Pro', current_pct: 33, weekly_pct: 44 } };
      }
    });
    const events = [];
    const sw = loadSwModule('bg_usage.js', { clock, chrome: { tabs: tabs.api } });
    const ctl = sw.self.GautoUsage.createUsageController({
      isCaptchaHalt: () => false,
      getAuthState: () => 'AUTHENTICATED',
      getAppOrigin: () => 'https://gemini.google.com',
      ensureTabInjected: async () => {},
      markDirty: () => {},
      emitEvent: (kind, payload) => events.push({ kind, ...payload })
    });
    // Start first call that hangs forever inside sendMessage (tab id 100).
    ctl.handleRpc('get_usage', { force: true }).catch(() => {});
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(ctl.isUsageTab(100), true);

    // Advance past 45s TTL; next call must force-close 100, 51, 52 (not 50 or 53) and succeed.
    clock.advance(46_000);
    const out = await ctl.handleRpc('get_usage', { force: true });
    assert.strictEqual(out.httpStatus, 200);
    assert.strictEqual(out.data.usage.current_pct, 33);
    assert.ok(tabs.closedTabIds.includes(100), 'stale usageTabId 100 must be force-closed');
    assert.ok(tabs.closedTabIds.includes(51), 'orphan /usage tab 51 must be force-closed');
    assert.ok(tabs.closedTabIds.includes(52), 'orphan /usage?stale=1 tab 52 must be force-closed');
    assert.ok(!tabs.closedTabIds.includes(50), 'non-usage /app tab 50 must remain open');
    assert.ok(!tabs.closedTabIds.includes(53), 'non-usage /usage-settings tab 53 must remain open');
    assert.ok(events.some((e) => e.kind === 'usage_busy_ttl_reset'), 'should emit usage_busy_ttl_reset event');
  }],

  ['hung chrome.tabs.create times out cleanly and resets busy', async () => {
    const clock = createVirtualClock(1_000_000);
    const tabs = createFakeChromeTabs({ clock, onSendMessage: () => ({ ok: true, ready: true, usage: { current_pct: 5 } }) });
    let createCalls = 0;
    const origCreate = tabs.api.create.bind(tabs.api);
    tabs.api.create = (opts) => {
      createCalls += 1;
      if (createCalls === 1) return new Promise(() => {}); // hung create
      return origCreate(opts);
    };
    const sw = loadSwModule('bg_usage.js', { clock, chrome: { tabs: tabs.api } });
    const ctl = sw.self.GautoUsage.createUsageController({
      isCaptchaHalt: () => false,
      getAuthState: () => 'AUTHENTICATED',
      getAppOrigin: () => 'https://gemini.google.com',
      ensureTabInjected: async () => {},
      markDirty: () => {}
    });
    await assert.rejects(
      () => ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 504 && /TIMEOUT/.test(err.code)
    );
    const retry = await ctl.handleRpc('get_usage', { force: true });
    assert.strictEqual(retry.httpStatus, 200);
    assert.strictEqual(retry.data.usage.current_pct, 5);
  }],

  ['hung chrome.tabs.remove in finally times out cleanly and resets busy', async () => {
    const clock = createVirtualClock(1_000_000);
    const tabs = createFakeChromeTabs({ clock, onSendMessage: () => ({ ok: true, ready: true, usage: { current_pct: 7 } }) });
    let removeCalls = 0;
    const origRemove = tabs.api.remove.bind(tabs.api);
    tabs.api.remove = (id) => {
      removeCalls += 1;
      if (removeCalls === 1) return new Promise(() => {}); // hung remove in finally
      return origRemove(id);
    };
    const sw = loadSwModule('bg_usage.js', { clock, chrome: { tabs: tabs.api } });
    const ctl = sw.self.GautoUsage.createUsageController({
      isCaptchaHalt: () => false,
      getAuthState: () => 'AUTHENTICATED',
      getAppOrigin: () => 'https://gemini.google.com',
      ensureTabInjected: async () => {},
      markDirty: () => {}
    });
    const first = await ctl.handleRpc('get_usage', { force: true });
    assert.strictEqual(first.httpStatus, 200);
    const second = await ctl.handleRpc('get_usage', { force: true });
    assert.strictEqual(second.httpStatus, 200);
    assert.strictEqual(second.data.usage.current_pct, 7);
  }],

  ['hung ensureTabInjected times out cleanly and closes tab', async () => {
    const clock = createVirtualClock(1_000_000);
    const tabs = createFakeChromeTabs({ clock, onSendMessage: () => ({ ok: true, ready: true, usage: { current_pct: 9 } }) });
    const sw = loadSwModule('bg_usage.js', { clock, chrome: { tabs: tabs.api } });
    const ctl = sw.self.GautoUsage.createUsageController({
      isCaptchaHalt: () => false,
      getAuthState: () => 'AUTHENTICATED',
      getAppOrigin: () => 'https://gemini.google.com',
      ensureTabInjected: () => new Promise(() => {}), // hung inject
      markDirty: () => {}
    });
    await assert.rejects(
      () => ctl.handleRpc('get_usage', { force: true }),
      (err) => err.httpStatus === 504 && /TIMEOUT/.test(err.code)
    );
    assert.strictEqual(tabs.closedTabIds.length, 1, 'usage tab must be closed when inject hangs');
  }]
]);
