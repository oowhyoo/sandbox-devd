import pathlib
import subprocess
import unittest


class Norn106InjectThrottleTest(unittest.TestCase):
    def _run_node(self, script: str) -> None:
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")

    def test_ensure_tab_injected_fast_fail_and_throttle(self):
        tests_dir = pathlib.Path(__file__).resolve().parent
        ext_dir = tests_dir.parent / "extension"
        script = f"""
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const crypto = require('crypto');
const {{ createVirtualClock }} = require({str(tests_dir / 'sw_vm_common.js')!r});

const EXT_DIR = {str(ext_dir)!r};
const load = (f) => fs.readFileSync(path.join(EXT_DIR, f), 'utf8');

(async () => {{
  const clock = createVirtualClock(10_000_000);
  const wsFrames = [];
  const tabsById = new Map([
    [10, {{ id: 10, url: 'https://gemini.google.com/app' }}],
    [20, {{ id: 20, url: 'https://accounts.google.com/ServiceLogin?foo=bar' }}],
    [30, {{ id: 30, url: 'https://gemini.google.com/app/ok' }}],
    [40, {{ id: 40, url: 'https://gemini.google.com/app/restricted' }}],
    [50, {{ id: 50, url: 'https://gemini.google.com/app/transient' }}],
  ]);
  const execCalls = [];
  const sendCalls = [];

  class FakeWebSocket {{
    constructor() {{
      this.readyState = FakeWebSocket.OPEN;
      setImmediate(() => this.onopen && this.onopen());
    }}
    send(raw) {{ wsFrames.push(JSON.parse(raw)); }}
    close() {{ this.readyState = FakeWebSocket.CLOSED; }}
  }}
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.CLOSED = 3;

  const noopEvent = {{ addListener() {{}} }};
  const chrome = {{
    runtime: {{
      getManifest: () => ({{ version: '4.0.45' }}),
      onInstalled: noopEvent,
      onStartup: noopEvent,
      onMessage: noopEvent,
      getURL: (p) => p
    }},
    storage: {{
      managed: {{ async get() {{ return {{ role: 'server', bridgeUrl: 'ws://127.0.0.1:9223/ws' }}; }} }},
      local: {{ async get(d) {{ return {{ ...(d || {{}}) }}; }}, async set() {{}} }},
      session: {{ async get(d) {{ return {{ ...(d || {{}}) }}; }}, async set() {{}} }},
      onChanged: noopEvent
    }},
    tabs: {{
      async get(id) {{
        const t = tabsById.get(id);
        if (!t) throw new Error(`No tab with id: ${{id}}.`);
        return {{ ...t }};
      }},
      async query() {{ return [...tabsById.values()].map((t) => ({{ ...t }})); }},
      async sendMessage(id, msg) {{
        sendCalls.push({{ id, msg }});
        if (id === 30) return {{ report: {{ tabId: 30 }} }};
        throw new Error('Could not establish connection. Receiving end does not exist.');
      }},
      onUpdated: noopEvent,
      onRemoved: noopEvent,
      onCreated: noopEvent,
      onActivated: noopEvent
    }},
    scripting: {{
      async executeScript(args) {{
        const tid = args?.target?.tabId;
        execCalls.push(tid);
        if (tid === 40) throw new Error('Cannot access contents of url "https://gemini.google.com/app/restricted". Extension manifest must request permission to access the respective host.');
        if (tid === 50) throw new Error('Frame with ID 0 was removed temporarily.');
        return [];
      }},
      async registerContentScripts() {{}},
      async unregisterContentScripts() {{}}
    }},
    action: {{ async setBadgeText() {{}}, async setBadgeBackgroundColor() {{}}, async setTitle() {{}} }},
    alarms: {{ create() {{}}, onAlarm: noopEvent }},
    webRequest: {{ onBeforeRequest: noopEvent, onCompleted: noopEvent, onErrorOccurred: noopEvent }},
    notifications: {{ onClicked: noopEvent, create() {{}} }},
    debugger: {{ onEvent: noopEvent, onDetach: noopEvent, async attach() {{}}, async detach() {{}}, async sendCommand() {{ return {{}}; }} }}
  }};

  let capturedCtx = null;
  const selfObj = {{}};
  const sandbox = {{
    console,
    Date: clock.FakeDate,
    URL,
    Set,
    Map,
    Math,
    Number,
    Boolean,
    String,
    Array,
    Object,
    Promise,
    Error,
    RegExp,
    JSON,
    Uint8Array,
    crypto: crypto.webcrypto,
    setTimeout: () => 1,
    clearTimeout: () => {{}},
    setInterval: () => 1,
    clearInterval: () => {{}},
    WebSocket: FakeWebSocket,
    chrome,
    self: selfObj,
    importScripts(...files) {{
      for (const f of files) vm.runInContext(load(f), vmCtx, {{ filename: f }});
    }}
  }};
  sandbox.globalThis = sandbox;
  const vmCtx = vm.createContext(sandbox);
  const origImport = sandbox.importScripts;
  sandbox.importScripts = (...files) => {{
    origImport(...files);
    const origLease = selfObj.GautoLease.createLeaseController;
    selfObj.GautoLease.createLeaseController = (ctx, ui) => {{
      capturedCtx = ctx;
      return origLease(ctx, ui);
    }};
  }};
  vm.runInContext(load('background.js'), vmCtx, {{ filename: 'background.js' }});
  for (let i = 0; i < 15; i++) await Promise.resolve();
  assert(capturedCtx && typeof capturedCtx.ensureTabInjected === 'function', 'Must capture ctx.ensureTabInjected');

  const diags = () => wsFrames.filter((f) => f.type === 'DIAG' && f.kind === 'ext_inject_failed');

  // 1. Already injected tab -> ok:true, terminal:false, no executeScript
  const rOk = await capturedCtx.ensureTabInjected(30);
  assert.strictEqual(rOk.ok, true); assert.strictEqual(rOk.terminal, false); assert.strictEqual(rOk.reason, '');
  assert.strictEqual(execCalls.length, 0);

  // 2. Non-appOrigin tab -> fast terminal fail without executeScript, throttled within 30s
  const rNon1 = await capturedCtx.ensureTabInjected(20);
  const rNon2 = await capturedCtx.ensureTabInjected(20);
  assert.strictEqual(rNon1.ok, false);
  assert.strictEqual(rNon1.terminal, true);
  assert.strictEqual(rNon1.reason, 'non_app_origin');
  assert.deepStrictEqual(rNon2, rNon1);
  assert.strictEqual(execCalls.length, 0, 'Must not call executeScript on non-appOrigin tab');
  assert.strictEqual(diags().length, 1, 'Duplicate ext_inject_failed within 30s must be throttled');
  assert.strictEqual(diags()[0].fields.error_kind, 'non_app_origin');

  // After 31s -> emits again
  clock.advance(31_000);
  await capturedCtx.ensureTabInjected(20);
  assert.strictEqual(diags().length, 2, 'ext_inject_failed must re-emit after throttle window');

  // 3. Closed tab -> fast terminal fail, independent throttle key
  const rClosed1 = await capturedCtx.ensureTabInjected(999);
  const rClosed2 = await capturedCtx.ensureTabInjected(999);
  assert.strictEqual(rClosed1.ok, false);
  assert.strictEqual(rClosed1.terminal, true);
  assert.strictEqual(rClosed1.reason, 'tab_closed');
  assert.deepStrictEqual(rClosed2, rClosed1);
  assert.strictEqual(diags().length, 3, 'Closed tab emits once and throttles duplicate');
  assert.strictEqual(diags()[2].fields.error_kind, 'tab_closed');

  // 4. Cannot access contents of url -> terminal fail, throttled
  const rRestr1 = await capturedCtx.ensureTabInjected(40);
  const rRestr2 = await capturedCtx.ensureTabInjected(40);
  assert.strictEqual(rRestr1.ok, false);
  assert.strictEqual(rRestr1.terminal, true);
  assert.strictEqual(rRestr1.reason, 'cannot_access_url');
  assert.deepStrictEqual(rRestr2, rRestr1);
  assert.strictEqual(diags().length, 4);

  // 5. Transient inject error -> terminal:false
  const rTrans = await capturedCtx.ensureTabInjected(50);
  assert.strictEqual(rTrans.ok, false);
  assert.strictEqual(rTrans.terminal, false);
  assert.strictEqual(rTrans.reason, 'inject_failed');
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
        self._run_node(script)

    def test_send_tab_msg_aborts_immediately_on_terminal_inject_failure(self):
        tests_dir = pathlib.Path(__file__).resolve().parent
        script = f"""
const assert = require('assert');
const {{ createVirtualClock, createFakeChromeTabs, loadSwModule }} = require({str(tests_dir / 'sw_vm_common.js')!r});

(async () => {{
  const clock = createVirtualClock(3_000_000);
  clock.setTimeout = (fn, ms) => {{ setImmediate(() => {{ clock.advance(ms || 160); fn(); }}); return 1; }};
  let sendCount = 0;
  let injectCount = 0;
  const tabFake = createFakeChromeTabs({{
    initialTabs: [
      {{ id: 1, url: 'https://gemini.google.com/app', title: 'Hub', pinned: true }},
      {{ id: 42, url: 'https://gemini.google.com/app/canon123', title: 'Chat', pinned: false }}
    ],
    clock,
    onSendMessage: async () => {{
      sendCount += 1;
      throw new Error('Could not establish connection.');
    }}
  }});
  const chrome = {{
    storage: {{ session: {{ async get(d) {{ return {{ ...d, gautoLeases: {{}} }}; }}, async set() {{}} }} }},
    tabs: tabFake.api,
    debugger: {{ async attach() {{}}, async sendCommand() {{ return {{}}; }}, async detach() {{}} }}
  }};
  const sandbox = loadSwModule(['bg_lease_guard.js', 'bg_lease.js'], {{ clock, chrome }});
  const ctx = {{
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => 1,
    isCaptchaHalt: () => false,
    getAuthState: () => 'OK',
    isTabCaptchaConfirmed: () => false,
    getPoolRec: () => ({{ url: 'https://gemini.google.com/app/canon123', title: 'Chat', turnSeq: 0, phase: 'COMPLETED', respCount: 1, activeStreams: new Set() }}),
    onContentReport: () => {{}},
    emitEvent: () => {{}},
    emitDiag: () => {{}},
    markDirty: () => {{}},
    ensureTabInjected: async () => {{
      injectCount += 1;
      return {{ ok: false, terminal: true, reason: 'tab_closed' }};
    }}
  }};
  const leaseCtl = sandbox.self.GautoLease.createLeaseController(ctx, {{ enqueue: (_p, fn) => Promise.resolve().then(fn) }});
  await leaseCtl.handleRpc('read_lease', {{ lease_id: 'missing' }}).catch(() => {{}});
  // Trigger sendTabMsg via readHubBaselineMode inside create_lease (or attach_lease)
  sendCount = 0;
  injectCount = 0;
  await leaseCtl.handleRpc('attach_lease', {{ chat_url: 'https://gemini.google.com/app/canon123' }}).catch(() => {{}});
  assert.strictEqual(injectCount, 1, `Expected 1 ensureTabInjected call on terminal fail, got ${{injectCount}}`);
  assert.strictEqual(sendCount, 1, `Expected 1 sendMessage attempt before fast-fail, got ${{sendCount}}`);
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
        self._run_node(script)

    def test_send_history_msg_aborts_immediately_on_terminal_inject_failure(self):
        tests_dir = pathlib.Path(__file__).resolve().parent
        script = f"""
const assert = require('assert');
const {{ createVirtualClock, createFakeChromeTabs, loadSwModule }} = require({str(tests_dir / 'sw_vm_common.js')!r});

(async () => {{
  const clock = createVirtualClock(3_000_000);
  clock.setTimeout = (fn, ms) => {{ setImmediate(() => {{ clock.advance(ms || 160); fn(); }}); return 1; }};
  let sendCount = 0;
  let injectCount = 0;
  let injectReason = 'tab_closed';
  const tabFake = createFakeChromeTabs({{
    initialTabs: [{{ id: 1, url: 'https://gemini.google.com/app', pinned: true }}],
    startId: 300,
    clock,
    onSendMessage: async () => {{
      sendCount += 1;
      throw new Error('Could not establish connection.');
    }}
  }});
  const sandbox = loadSwModule('bg_history.js', {{ clock, chrome: {{ tabs: tabFake.api }} }});
  const ctx = {{
    getAppOrigin: () => 'https://gemini.google.com',
    getHubTabId: () => 1,
    isCaptchaHalt: () => false,
    getAuthState: () => 'OK',
    isLeased: () => false,
    getLeasedNormUrls: () => [],
    getPoolRec: () => null,
    ensureTabInjected: async () => {{
      injectCount += 1;
      return {{ ok: false, terminal: true, reason: injectReason }};
    }}
  }};
  const historyCtl = sandbox.self.GautoHistory.createHistoryController(ctx, {{ enqueue: (_p, fn) => Promise.resolve().then(fn) }});

  let err1 = null;
  try {{
    await historyCtl.handleRpc('history_list', {{}});
  }} catch (e) {{
    err1 = e;
  }}
  assert(err1 && err1.code === 'ERR_HISTORY_TAB_CLOSED', `Expected ERR_HISTORY_TAB_CLOSED, got ${{err1}}`);
  assert.strictEqual(sendCount, 1, `Expected 1 sendMessage attempt, got ${{sendCount}}`);
  // ensureHistoryTab calls ensureTabInjected once + sendHistoryMsg calls it once on sendMessage failure
  assert.strictEqual(injectCount, 2, `Expected 2 ensureTabInjected calls (setup + catch), got ${{injectCount}}`);

  sendCount = 0;
  injectCount = 0;
  injectReason = 'non_app_origin';
  let err2 = null;
  try {{
    await historyCtl.handleRpc('history_list', {{}});
  }} catch (e) {{
    err2 = e;
  }}
  assert(err2 && err2.code === 'ERR_HISTORY_INJECT_FAILED', `Expected ERR_HISTORY_INJECT_FAILED, got ${{err2}}`);
  assert.strictEqual(sendCount, 1, `Expected 1 sendMessage attempt, got ${{sendCount}}`);
  assert.strictEqual(injectCount, 2, `Expected 2 ensureTabInjected calls (setup + catch), got ${{injectCount}}`);
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
        self._run_node(script)


if __name__ == "__main__":
    unittest.main()
