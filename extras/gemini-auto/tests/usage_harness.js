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
  }]
]);
