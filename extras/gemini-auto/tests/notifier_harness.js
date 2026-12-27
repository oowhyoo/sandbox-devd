'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const EXT_DIR = path.join(__dirname, '..', 'extension');

function loadScript(filename) {
  return fs.readFileSync(path.join(EXT_DIR, filename), 'utf8');
}

class FakeElement {
  constructor(tag, attrs = {}, text = '') {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.dataset = {};
    this.style = { display: 'block', visibility: 'visible', opacity: '1', pointerEvents: 'auto' };
    this.children = [];
    this.parentElement = null;
    this._text = text;
    this.isConnected = false;
    this.disabled = Boolean(attrs.disabled);
    this.listeners = new Map();
    this.classList = {
      contains: (c) => (this.attrs.class || '').split(/\s+/).includes(c),
      toggle: () => {}
    };
  }
  get id() { return this.attrs.id || ''; }
  set id(v) { this.attrs.id = String(v); }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) {
    this._text = String(v);
    this.children = [];
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  appendChild(child) {
    child.parentElement = this;
    const markConn = (el, v) => { el.isConnected = v; for (const c of el.children) markConn(c, v); };
    markConn(child, this.isConnected);
    this.children.push(child);
    return child;
  }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.parentElement = null;
    const markConn = (el) => { el.isConnected = false; for (const c of el.children) markConn(c); };
    markConn(this);
  }
  getBoundingClientRect() { return { width: 100, height: 24, left: 10, top: 10 }; }
  scrollIntoView() {}
  click() { (this.listeners.get('click') || []).forEach((fn) => fn()); }
  addEventListener(ev, fn) {
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }
  matches(sel) {
    return sel.split(',').map((s) => s.trim()).filter(Boolean).some((part) => matchSimpleChain(this, part));
  }
  closest(sel) {
    for (let cur = this; cur; cur = cur.parentElement) {
      if (cur.matches(sel)) return cur;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (el) => {
      for (const c of el.children) {
        if (sel === '*' || c.matches(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

function matchSingleSelector(el, token) {
  if (!el || el.nodeType !== 1) return false;
  let rem = token.trim();
  if (!rem) return false;
  if (rem === '*') return true;
  // Handle :not(...)
  const notMatches = [];
  rem = rem.replace(/:not\(([^)]+)\)/g, (_m, inner) => { notMatches.push(inner); return ''; });
  for (const neg of notMatches) {
    if (matchSingleSelector(el, neg)) return false;
  }
  // Handle [attr="val"] or [attr]
  const attrRe = /\[([^\]=*~^$|]+)(?:([*^$|~]?=)"?([^"\]]*)"?)?\]/g;
  let m;
  while ((m = attrRe.exec(rem)) !== null) {
    const [, k, op, v] = m;
    const actual = el.getAttribute(k);
    if (!op) { if (actual === null) return false; }
    else if (op === '=') { if (actual !== v) return false; }
    else if (op === '*=') { if (actual === null || !actual.includes(v)) return false; }
    else if (op === '$=') { if (actual === null || !actual.endsWith(v)) return false; }
  }
  rem = rem.replace(attrRe, '');
  const classes = [];
  rem = rem.replace(/\.([a-zA-Z0-9_-]+)/g, (_m, cls) => { classes.push(cls); return ''; });
  let idReq = null;
  rem = rem.replace(/#([a-zA-Z0-9_-]+)/g, (_m, idv) => { idReq = idv; return ''; });
  const tag = rem.trim().toUpperCase();
  if (tag && el.tagName !== tag) return false;
  if (idReq && el.id !== idReq) return false;
  for (const cls of classes) {
    if (!el.classList.contains(cls)) return false;
  }
  return true;
}

function matchSimpleChain(el, chain) {
  const parts = chain.trim().split(/\s+/);
  if (!matchSingleSelector(el, parts[parts.length - 1])) return false;
  let cur = el.parentElement;
  for (let i = parts.length - 2; i >= 0; i--) {
    let found = false;
    while (cur) {
      if (matchSingleSelector(cur, parts[i])) { found = true; cur = cur.parentElement; break; }
      cur = cur.parentElement;
    }
    if (!found) return false;
  }
  return true;
}

class VirtualClock {
  constructor(startMs = 100000) {
    this.nowMs = startMs;
    this.nextId = 1;
    this.timers = new Map();
  }
  now() { return this.nowMs; }
  schedule(fn, delayMs, repeat, getThrottleMinMs) {
    const id = this.nextId++;
    const eff = Math.max(0, Number(delayMs) || 0);
    const minStep = getThrottleMinMs ? getThrottleMinMs() : 0;
    const due = this.nowMs + Math.max(eff, minStep);
    this.timers.set(id, { id, fn, delayMs: eff, repeat, due, getThrottleMinMs });
    return id;
  }
  clear(id) { this.timers.delete(id); }
  async advance(ms) {
    const target = this.nowMs + ms;
    while (true) {
      let earliest = null;
      for (const t of this.timers.values()) {
        if (t.due <= target && (!earliest || t.due < earliest.due)) earliest = t;
      }
      if (!earliest) break;
      this.nowMs = earliest.due;
      if (earliest.repeat) {
        const minStep = earliest.getThrottleMinMs ? earliest.getThrottleMinMs() : 0;
        earliest.due = this.nowMs + Math.max(earliest.delayMs, minStep);
      } else {
        this.timers.delete(earliest.id);
      }
      try { earliest.fn(); } catch (err) { throw err; }
      await new Promise((r) => setImmediate(r));
    }
    this.nowMs = target;
    await new Promise((r) => setImmediate(r));
  }
}

function createHarness({ tabId = 101, windowId = 7, url = 'https://gemini.google.com/app/chat1', hidden = false, bgThrottleMs = 0 } = {}) {
  const clock = new VirtualClock(100000);
  const storageLocal = { settings: { enabled: true, delayMs: 200, onlyCommandCards: false, useTrustedFallback: true, preventDiscard: true, notifyOnComplete: true, notifyMinSec: 5 } };
  const storageListeners = [];
  const bgMsgListeners = [];
  const tabMsgListeners = [];
  const webReqBefore = [];
  const webReqCompleted = [];
  const webReqError = [];
  const notifClickedListeners = [];
  const tabUpdatedListeners = [];
  const tabRemovedListeners = [];

  const notifications = new Map();
  const createdNotifications = [];
  const windowUpdates = [];
  const tabUpdates = [];

  let tabState = { id: tabId, windowId, url, title: 'Gemini Chat', active: !hidden, autoDiscardable: true };

  // Build Background SW context
  const bgChrome = {
    runtime: {
      id: 'ext-test-id',
      onMessage: { addListener: (fn) => bgMsgListeners.push(fn) },
      reload: () => {}
    },
    storage: {
      local: {
        get: (defaults, cb) => {
          const out = {};
          for (const k of Object.keys(defaults)) out[k] = storageLocal[k] !== undefined ? storageLocal[k] : defaults[k];
          if (cb) { cb(out); return; }
          return Promise.resolve(out);
        },
        set: (patch) => {
          const changes = {};
          for (const [k, v] of Object.entries(patch)) {
            changes[k] = { oldValue: storageLocal[k], newValue: v };
            storageLocal[k] = v;
          }
          for (const fn of storageListeners) fn(changes, 'local');
          return Promise.resolve();
        }
      },
      managed: { get: () => Promise.resolve({}) },
      session: { get: () => Promise.resolve({}), set: () => Promise.resolve() },
      onChanged: { addListener: (fn) => storageListeners.push(fn) }
    },
    action: {
      setBadgeText: () => Promise.resolve(),
      setBadgeBackgroundColor: () => Promise.resolve()
    },
    alarms: {
      create: () => {},
      onAlarm: { addListener: () => {} }
    },
    notifications: {
      create: (id, opts) => {
        notifications.set(id, opts);
        createdNotifications.push({ id, opts, ts: clock.now() });
        return Promise.resolve(id);
      },
      getAll: () => Promise.resolve(Object.fromEntries(notifications.entries())),
      clear: (id) => { notifications.delete(id); return Promise.resolve(true); },
      onClicked: { addListener: (fn) => notifClickedListeners.push(fn) }
    },
    windows: {
      update: (wid, patch) => { windowUpdates.push({ wid, patch, ts: clock.now() }); return Promise.resolve({}); }
    },
    tabs: {
      query: () => Promise.resolve([tabState]),
      get: (id) => Promise.resolve(id === tabId ? tabState : null),
      update: (id, patch) => { tabUpdates.push({ id, patch, ts: clock.now() }); if (patch.active) tabState.active = true; return Promise.resolve(tabState); },
      sendMessage: (id, msg) => {
        if (id !== tabId) return Promise.reject(new Error('no tab'));
        return new Promise((resolve) => {
          let responded = false;
          for (const fn of tabMsgListeners) {
            fn(msg, { tab: tabState }, (resp) => { if (!responded) { responded = true; resolve(resp); } });
          }
          if (!responded) resolve(undefined);
        });
      },
      onUpdated: { addListener: (fn) => tabUpdatedListeners.push(fn) },
      onRemoved: { addListener: (fn) => tabRemovedListeners.push(fn) }
    },
    scripting: { executeScript: () => Promise.resolve(), registerContentScripts: () => Promise.resolve(), unregisterContentScripts: () => Promise.resolve() },
    webRequest: {
      onBeforeRequest: { addListener: (fn) => webReqBefore.push(fn) },
      onCompleted: { addListener: (fn) => webReqCompleted.push(fn) },
      onErrorOccurred: { addListener: (fn) => webReqError.push(fn) }
    }
  };

  const bgSelf = {};
  const FakeDate = class extends Date {
    constructor(...args) { super(...(args.length ? args : [clock.now()])); }
    static now() { return clock.now(); }
  };
  const bgCtx = vm.createContext({
    self: bgSelf,
    chrome: bgChrome,
    Date: FakeDate,
    console,
    URL,
    setTimeout: (fn, ms) => clock.schedule(fn, ms, false, null),
    clearTimeout: (id) => clock.clear(id),
    setInterval: (fn, ms) => clock.schedule(fn, ms, true, null),
    clearInterval: (id) => clock.clear(id),
    importScripts: (...files) => {
      for (const f of files) vm.runInContext(loadScript(f), bgCtx, { filename: f });
    }
  });
  bgSelf.chrome = bgChrome;
  vm.runInContext(loadScript('background.js'), bgCtx, { filename: 'background.js' });

  // Build Content Script DOM + Window context
  const docEl = new FakeElement('html');
  docEl.isConnected = true;
  const head = new FakeElement('head');
  const body = new FakeElement('body');
  docEl.appendChild(head);
  docEl.appendChild(body);
  const appRoot = new FakeElement('chat-app');
  body.appendChild(appRoot);

  let docHidden = hidden;
  let docFocused = !hidden;
  let curTitle = 'Gemini Chat';
  const winListeners = new Map();
  const docListeners = new Map();
  const observers = [];

  const document = {
    documentElement: docEl,
    head,
    body,
    readyState: 'complete',
    get hidden() { return docHidden; },
    get title() { return curTitle; },
    set title(v) { curTitle = String(v); tabState.title = curTitle; },
    hasFocus: () => docFocused,
    querySelector: (s) => docEl.querySelector(s),
    querySelectorAll: (s) => docEl.querySelectorAll(s),
    getElementById: (id) => docEl.querySelector(`#${id}`),
    createElement: (tag) => new FakeElement(tag),
    addEventListener: (ev, fn) => { if (!docListeners.has(ev)) docListeners.set(ev, []); docListeners.get(ev).push(fn); }
  };

  class FakeMutationObserver {
    constructor(cb) { this.cb = cb; this.active = false; observers.push(this); }
    observe() { this.active = true; }
    disconnect() { this.active = false; }
  }

  const contentChrome = {
    runtime: {
      id: 'ext-test-id',
      lastError: null,
      sendMessage: (msg, cb) => {
        const p = new Promise((resolve) => {
          let done = false;
          const finish = (r) => { if (!done) { done = true; if (cb) cb(r); resolve(r); } };
          for (const fn of bgMsgListeners) {
            fn(msg, { tab: tabState, documentId: 'doc-1' }, finish);
          }
          setImmediate(() => finish(undefined));
        });
        return p;
      },
      onMessage: { addListener: (fn) => tabMsgListeners.push(fn), removeListener: () => {} }
    },
    storage: bgChrome.storage
  };

  const getTabThrottle = () => (docHidden ? bgThrottleMs : 0);

  const locationObj = {
    _url: new URL(url),
    get href() { return this._url.href; },
    get pathname() { return this._url.pathname; },
    get origin() { return this._url.origin; }
  };

  const win = {
    document,
    location: locationObj,
    chrome: contentChrome,
    Date: FakeDate,
    URL,
    console,
    performance: { now: () => clock.now() },
    MutationObserver: FakeMutationObserver,
    CustomEvent: class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
    PointerEvent: class { constructor(type) { this.type = type; } },
    MouseEvent: class { constructor(type) { this.type = type; } },
    getComputedStyle: (el) => el.style || { display: 'block', visibility: 'visible', opacity: '1', pointerEvents: 'auto' },
    setTimeout: (fn, ms) => clock.schedule(fn, ms, false, getTabThrottle),
    clearTimeout: (id) => clock.clear(id),
    setInterval: (fn, ms) => clock.schedule(fn, ms, true, getTabThrottle),
    clearInterval: (id) => clock.clear(id),
    addEventListener: (ev, fn) => { if (!winListeners.has(ev)) winListeners.set(ev, []); winListeners.get(ev).push(fn); },
    removeEventListener: () => {},
    dispatchEvent: (ev) => { (winListeners.get(ev.type) || []).forEach((fn) => fn(ev)); }
  };
  win.window = win;
  win.top = win;
  const contentCtx = vm.createContext(win);
  vm.runInContext(loadScript('reflex_core.js'), contentCtx, { filename: 'reflex_core.js' });
  vm.runInContext(loadScript('content_main.js'), contentCtx, { filename: 'content_main.js' });
  vm.runInContext(loadScript('notifier.js'), contentCtx, { filename: 'notifier.js' });

  function notifyMutation(target = appRoot, added = [], removed = []) {
    for (const o of observers) {
      if (o.active) o.cb([{ type: 'childList', target, addedNodes: added, removedNodes: removed }]);
    }
  }

  return {
    clock, appRoot, body, document, win,
    createdNotifications, windowUpdates, tabUpdates,
    emitStreamStart(reqId = 'req-1') {
      for (const fn of webReqBefore) fn({ tabId, requestId: reqId, url: 'https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate' });
    },
    emitStreamEnd(reqId = 'req-1') {
      for (const fn of webReqCompleted) fn({ tabId, requestId: reqId, url: 'https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate' });
    },
    clickNotification(notifId) {
      for (const fn of notifClickedListeners) fn(notifId);
    },
    notifyMutation,
    addStopButton() {
      const wrap = new FakeElement('gem-icon-button', { class: 'send-button stop' });
      const btn = new FakeElement('button');
      wrap.appendChild(btn);
      appRoot.appendChild(wrap);
      notifyMutation(appRoot, [wrap]);
      return wrap;
    },
    addGlobalSpinner() {
      const sp = new FakeElement('mat-progress-spinner');
      appRoot.appendChild(sp);
      notifyMutation(appRoot, [sp]);
      return sp;
    },
    addModelResponse(text) {
      const mr = new FakeElement('model-response', {}, text);
      appRoot.appendChild(mr);
      notifyMutation(appRoot, [mr]);
      return mr;
    }
  };
}

async function runTests() {
  const results = [];
  async function test(name, fn) {
    try {
      await fn();
      results.push({ name, pass: true });
      console.log(`PASS: ${name}`);
    } catch (err) {
      results.push({ name, pass: false, err: err.message });
      console.log(`FAIL: ${name}\n  -> ${err.message}`);
    }
  }

  // Test 1: Newly opened page with global loading spinner + history hydration must NOT alert
  await test('T1_no_false_alert_on_new_page_load_spinner', async () => {
    const h = createHarness({ hidden: false });
    await h.clock.advance(100);
    const sp = h.addGlobalSpinner();
    await h.clock.advance(1000);
    h.addModelResponse('Old conversation message loaded from history');
    await h.clock.advance(1200);
    sp.remove();
    h.notifyMutation();
    await h.clock.advance(15000);
    assert.strictEqual(h.createdNotifications.length, 0, `Expected 0 alerts on page load, got ${h.createdNotifications.length}`);
  });

  // Test 2: Background tab throttled to 60s must STILL notify within 3s of task completion
  await test('T2_timely_alert_in_throttled_background_tab', async () => {
    const h = createHarness({ hidden: true, bgThrottleMs: 60000 });
    await h.clock.advance(100);
    h.emitStreamStart('req-1');
    const stop = h.addStopButton();
    const mr = h.addModelResponse('Streaming answer...');
    await h.clock.advance(5000);
    mr.textContent = 'Streaming answer... final text.';
    stop.remove();
    h.emitStreamEnd('req-1');
    h.notifyMutation();
    const completedAt = h.clock.now();
    await h.clock.advance(3000);
    assert.strictEqual(h.createdNotifications.length, 1, `Expected alert within 3s in background tab, got ${h.createdNotifications.length}`);
    const delay = h.createdNotifications[0].ts - completedAt;
    assert.ok(delay <= 3000, `Expected delay <= 3000ms, got ${delay}ms`);
  });

  // Test 3: Post-approve blank gap does NOT false-alert, and once next turn finishes it alerts within 3s (not 14s)
  await test('T3_post_approve_gap_protected_and_fast_final_alert', async () => {
    const h = createHarness({ hidden: true, bgThrottleMs: 60000 });
    await h.clock.advance(100);
    h.emitStreamStart('req-1');
    const stop1 = h.addStopButton();
    await h.clock.advance(4000);
    stop1.remove();
    h.emitStreamEnd('req-1');
    h.win.dispatchEvent(new h.win.CustomEvent('gaa:approved', { detail: { ts: h.clock.now() } }));
    h.win.chrome.runtime.sendMessage({ type: 'GAA_RECORD_CLICK', buttonText: 'Allow', mode: 'DOM' });
    // 2.5s blank gap after clicking approve
    await h.clock.advance(2500);
    assert.strictEqual(h.createdNotifications.length, 0, 'Should NOT prematurely alert during post-approve blank gap');
    // Next turn starts and finishes quickly
    h.emitStreamStart('req-2');
    const stop2 = h.addStopButton();
    await h.clock.advance(1500);
    stop2.remove();
    h.emitStreamEnd('req-2');
    const finalDoneAt = h.clock.now();
    await h.clock.advance(3000);
    assert.strictEqual(h.createdNotifications.length, 1, `Expected final alert within 3s after second turn ended, got ${h.createdNotifications.length}`);
    const delay = h.createdNotifications[0].ts - finalDoneAt;
    assert.ok(delay <= 3000, `Expected delay <= 3000ms, got ${delay}ms`);
  });

  // Test 4: Foreground tab still gets full alert (toast + title + silent desktop notification)
  await test('T4_foreground_keeps_full_alert_and_silent', async () => {
    const h = createHarness({ hidden: false });
    await h.clock.advance(100);
    h.emitStreamStart('req-1');
    const stop = h.addStopButton();
    await h.clock.advance(4000);
    stop.remove();
    h.emitStreamEnd('req-1');
    await h.clock.advance(3000);
    assert.strictEqual(h.createdNotifications.length, 1, 'Expected desktop notification even in foreground');
    assert.strictEqual(h.createdNotifications[0].opts.silent, true, 'Notification must remain silent');
    assert.ok(h.document.getElementById('gaa-task-alert-toast'), 'Expected in-page toast in foreground');
    assert.ok(h.document.title.includes('任务完成'), `Expected animated title, got: ${h.document.title}`);
  });

  // Test 5: Clicking desktop notification focuses window & activates tab
  await test('T5_notification_click_focuses_window_and_tab', async () => {
    const h = createHarness({ tabId: 101, windowId: 7, hidden: true, bgThrottleMs: 60000 });
    await h.clock.advance(100);
    h.emitStreamStart('req-1');
    const stop = h.addStopButton();
    await h.clock.advance(4000);
    stop.remove();
    h.emitStreamEnd('req-1');
    await h.clock.advance(3000);
    assert.strictEqual(h.createdNotifications.length, 1, 'Expected 1 notification before click');
    h.clickNotification(h.createdNotifications[0].id);
    await h.clock.advance(100);
    assert.ok(h.windowUpdates.some((w) => w.wid === 7 && w.patch.focused === true), 'Expected chrome.windows.update(7, { focused: true })');
    assert.ok(h.tabUpdates.some((t) => t.id === 101 && t.patch.active === true), 'Expected chrome.tabs.update(101, { active: true })');
  });

  // Test 6: selftest.py createPhaseTracker compatibility
  await test('T6_selftest_phase_tracker_compat', async () => {
    const h = createHarness({ hidden: false });
    const core = h.win.__GeminiReflexCore;
    const host = h.addModelResponse('Hello');
    const tr = core.createPhaseTracker({ settleMs: 4000, responseQuietMs: 1000 });
    const p0 = tr.tick(1000).phase;
    const mt = new FakeElement('thinking-dots-animation');
    host.appendChild(mt);
    const p1 = tr.tick(2000).phase;
    mt.remove();
    tr.tick(3000);
    const p2 = tr.tick(4500).phase;
    const p3 = tr.tick(9000).phase;
    assert.deepStrictEqual([p0, p1, p2, p3], ['IDLE', 'RUNNING', 'SETTLING', 'COMPLETED']);
  });

  // Test 7: Short <3s Q&A does not spam alerts
  await test('T7_short_qa_under_3s_no_alert', async () => {
    const h = createHarness({ hidden: false });
    await h.clock.advance(100);
    h.emitStreamStart('req-short');
    const stop = h.addStopButton();
    await h.clock.advance(1200);
    stop.remove();
    h.emitStreamEnd('req-short');
    await h.clock.advance(5000);
    assert.strictEqual(h.createdNotifications.length, 0, 'Short 1.2s Q&A should not trigger alert');
  });

  // Test 8: Route switch cancels in-flight settle timer
  await test('T8_route_switch_cancels_inflight_settle', async () => {
    const h = createHarness({ hidden: false });
    await h.clock.advance(100);
    h.emitStreamStart('req-1');
    const stop = h.addStopButton();
    await h.clock.advance(4000);
    stop.remove();
    h.emitStreamEnd('req-1');
    await h.clock.advance(1000);
    // Navigate to another chat before 2s settle finishes
    h.win.location._url = new URL('https://gemini.google.com/app/chat2');
    h.notifyMutation();
    await h.clock.advance(5000);
    assert.strictEqual(h.createdNotifications.length, 0, 'Route change during settle should cancel alert');
  });

  // Test 9: Pure DOM fallback (stop-btn without StreamGenerate) still triggers alert
  await test('T9_dom_only_fallback_without_stream', async () => {
    const h = createHarness({ hidden: false });
    await h.clock.advance(100);
    const stop = h.addStopButton();
    await h.clock.advance(4000);
    stop.remove();
    h.notifyMutation(h.appRoot, [], [stop]);
    await h.clock.advance(3000);
    assert.strictEqual(h.createdNotifications.length, 1, 'DOM stop-btn fallback should still trigger alert');
  });

  // Test 10: Live GAA_CHECK_ACTIVE defers completion while model-response thinking is still visible
  await test('T10_live_check_defers_while_thinking_in_model_response', async () => {
    const h = createHarness({ hidden: true, bgThrottleMs: 60000 });
    await h.clock.advance(100);
    h.emitStreamStart('req-1');
    const mr = h.addModelResponse('Running tool...');
    const td = new FakeElement('thinking-dots-animation');
    mr.appendChild(td);
    await h.clock.advance(4000);
    h.emitStreamEnd('req-1');
    await h.clock.advance(2500);
    assert.strictEqual(h.createdNotifications.length, 0, 'Should defer while model-response thinking-dots-animation is still visible');
    td.remove();
    await h.clock.advance(3500);
    assert.strictEqual(h.createdNotifications.length, 1, 'Should fire once thinking-dots-animation clears');
  });

  // Test 11: Structural sidenav auto-expands via conversations-list visibility / aria-expanded (zero pixel-width reliance)
  await test('T11_structural_sidenav_auto_heals_without_pixel_thresholds', async () => {
    const h = createHarness({ url: 'https://gemini.google.com/app', hidden: false });
    const signOut = new FakeElement('a', { href: 'https://accounts.google.com/SignOutOptions' }, 'Account');
    h.appRoot.appendChild(signOut);
    const outer = new FakeElement('bard-sidenav');
    const list = new FakeElement('conversations-list');
    list.style.display = 'none';
    const btn = new FakeElement('button', { 'data-test-id': 'side-nav-menu-button', 'aria-expanded': 'false' });
    let clicks = 0;
    btn.addEventListener('click', () => {
      clicks += 1;
      const opening = list.style.display === 'none';
      list.style.display = opening ? 'block' : 'none';
      btn.setAttribute('aria-expanded', opening ? 'true' : 'false');
    });
    outer.appendChild(btn);
    outer.appendChild(list);
    h.appRoot.appendChild(outer);

    await h.clock.advance(35000);
    await h.win.chrome.storage.local.set({ gaaServerState: { active: true, mode: 'guard', passiveGuard: true } });
    await h.clock.advance(500);
    assert.strictEqual(clicks, 1, 'Hidden conversations-list should trigger structural menu button click regardless of outer width');
    assert.strictEqual(list.style.display, 'block', 'conversations-list should now be visible');

    // Even if outer width shrinks to 40px, visible conversations-list + aria-expanded=true must NOT toggle closed
    outer.getBoundingClientRect = () => ({ width: 40, height: 800, left: 0, top: 0 });
    await h.clock.advance(35000);
    h.win.__GAA_INSTANCE__.scan();
    await h.clock.advance(500);
    assert.strictEqual(clicks, 1, 'Visible conversations-list must never be toggled back closed regardless of pixel width');
  });

  // Test 12: Hover-gated collapsed rail without mounted menu button escalates to GAUTO_TRUSTED_EXPAND_SIDENAV
  await test('T12_hover_gated_sidenav_escalates_to_trusted_expand', async () => {
    const h = createHarness({ url: 'https://gemini.google.com/app', hidden: false });
    const signOut = new FakeElement('a', { href: 'https://accounts.google.com/SignOutOptions' }, 'Account');
    h.appRoot.appendChild(signOut);
    const outer = new FakeElement('bard-sidenav');
    const logoBtn = new FakeElement('button', { class: 'brand-logo-btn' });
    outer.appendChild(logoBtn);
    h.appRoot.appendChild(outer);

    let trustedExpandCalls = 0;
    const origSend = h.win.chrome.runtime.sendMessage;
    h.win.chrome.runtime.sendMessage = (msg, cb) => {
      if (msg && msg.type === 'GAUTO_TRUSTED_EXPAND_SIDENAV') {
        trustedExpandCalls += 1;
        const list = new FakeElement('conversations-list');
        outer.appendChild(list);
        if (cb) cb({ ok: true });
        return Promise.resolve({ ok: true });
      }
      return origSend(msg, cb);
    };

    await h.clock.advance(35000);
    await h.win.chrome.storage.local.set({ gaaServerState: { active: true, mode: 'guard', passiveGuard: true } });
    await h.clock.advance(1000);
    assert.strictEqual(trustedExpandCalls, 1, 'Hover-gated collapsed rail should request GAUTO_TRUSTED_EXPAND_SIDENAV');
  });

  // Test 13: GautoUI.performTrustedSidenavExpand dispatches isolated-world probe + CDP hover/click packets + verify (never blind-clicks Search)
  await test('T13_bg_ui_trusted_sidenav_expand_cdp_packets_and_no_blind_click', async () => {
    const cdpCommands = [];
    let hovered = false;
    let opened = false;
    let allowReveal = true;
    const fakeChrome = {
      tabs: {
        update: async () => ({}),
        sendMessage: async (_tid, msg) => {
          assert.strictEqual(msg.type, 'GAUTO_LOCATE_SIDENAV_TARGET');
          if (opened) return { state: 'already_open' };
          if (msg.phase === 'hover') return { state: 'hover', x: 28, y: 36 };
          if (msg.phase === 'click') return (hovered && allowReveal) ? { state: 'button', x: 30, y: 38 } : { state: 'no_button' };
          if (msg.phase === 'verify') return { state: opened ? 'already_open' : 'closed' };
          return { state: 'no_anchor' };
        }
      },
      debugger: {
        attach: async () => {},
        detach: async () => {},
        sendCommand: async (_target, method, params) => {
          cdpCommands.push({ method, params });
          if (method === 'Input.dispatchMouseEvent' && params.type === 'mouseMoved' && params.x === 28) hovered = true;
          if (method === 'Input.dispatchMouseEvent' && params.type === 'mouseReleased' && params.x === 30) opened = true;
          return {};
        }
      }
    };
    const uiSandbox = { console, Date, Math, Number, Boolean, String, Promise, Set, setTimeout: (fn) => { setImmediate(fn); return 1; }, chrome: fakeChrome, self: {} };
    vm.runInNewContext(loadScript('bg_ui.js'), uiSandbox, { filename: 'bg_ui.js' });
    const ui = uiSandbox.self.GautoUI.createForegroundUI();

    // Case A: Hover reveals menu button -> mouseMoved(28,36), then mouseMoved/Pressed/Released(30,38), ZERO Runtime.evaluate
    const okRes = await ui.performTrustedSidenavExpand(1, () => true);
    assert.strictEqual(okRes.ok, true);
    assert(!cdpCommands.some((c) => c.method === 'Runtime.evaluate'), 'Must never execute MAIN-world Runtime.evaluate (ADR-004)');
    assert.deepStrictEqual(
      cdpCommands.map((c) => `${c.params.type}@${c.params.x},${c.params.y}`),
      ['mouseMoved@28,36', 'mouseMoved@30,38', 'mousePressed@30,38', 'mouseReleased@30,38']
    );

    // Case B: Hover does NOT reveal menu button -> must NOT blind-click hover coords (prevents clicking Search button)
    cdpCommands.length = 0;
    hovered = false;
    opened = false;
    allowReveal = false;
    const noBtnRes = await ui.performTrustedSidenavExpand(1, () => true);
    assert.strictEqual(noBtnRes.ok, false);
    assert.strictEqual(noBtnRes.reason, 'no_menu_button');
    assert(!cdpCommands.some((c) => c.params.type === 'mousePressed'), 'Must never dispatch mousePressed when menu button is absent');
  });

  // Test 14: GautoUI.performTrustedClick uses isolated-world GAA_TRUSTED_BTN_PROBE and zero Runtime.evaluate
  await test('T14_bg_ui_trusted_click_isolated_world_probe_zero_runtime_evaluate', async () => {
    const cdpCommands = [];
    let attachCount = 0;
    let cleared = false;
    const fakeChrome = {
      tabs: {
        update: async () => ({}),
        sendMessage: async (_tid, msg) => {
          assert.strictEqual(msg.type, 'GAA_TRUSTED_BTN_PROBE');
          assert.strictEqual(msg.pid, 'pid-42');
          if (msg.phase === 'prep') return cleared ? { state: 'cleared' } : { state: 'ready', x: 512, y: 420 };
          if (msg.phase === 'verify') return { cleared };
          return null;
        }
      },
      debugger: {
        attach: async () => { attachCount += 1; },
        detach: async () => {},
        sendCommand: async (_target, method, params) => {
          cdpCommands.push({ method, params });
          if (method === 'Input.dispatchMouseEvent' && params.type === 'mouseReleased') cleared = true;
          return {};
        }
      }
    };
    const uiSandbox = { console, Date, Math, Number, Boolean, String, Promise, Set, setTimeout: (fn) => { setImmediate(fn); return 1; }, chrome: fakeChrome, self: {} };
    vm.runInNewContext(loadScript('bg_ui.js'), uiSandbox, { filename: 'bg_ui.js' });
    const ui = uiSandbox.self.GautoUI.createForegroundUI();

    const res = await ui.performTrustedClick(101, 'pid-42', true, () => true);
    assert.strictEqual(res.ok, true);
    assert(!cdpCommands.some((c) => c.method === 'Runtime.evaluate'), 'Must never call MAIN-world Runtime.evaluate');
    assert.deepStrictEqual(
      cdpCommands.map((c) => `${c.params.type}@${c.params.x},${c.params.y}`),
      ['mouseMoved@512,420', 'mousePressed@512,420', 'mouseReleased@512,420']
    );

    // Already cleared button should short-circuit before attaching chrome.debugger
    attachCount = 0;
    const res2 = await ui.performTrustedClick(101, 'pid-42', true, () => true);
    assert.strictEqual(res2.ok, true);
    assert.strictEqual(res2.reason, 'already_cleared');
    assert.strictEqual(attachCount, 0, 'Already cleared button must not attach debugger');
  });

  const failed = results.filter((r) => !r.pass);
  console.log(`\nSummary: ${results.length - failed.length}/${results.length} passed`);
  process.exit(failed.length ? 1 : 0);
}

runTests();
