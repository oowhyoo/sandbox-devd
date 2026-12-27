'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const crypto = require('crypto');

const EXT_DIR = path.join(__dirname, '..', 'extension');

function createVirtualClock(initialMs = 1_000_000) {
  let nowMs = initialMs;
  const FakeDate = class extends Date {
    constructor(...args) {
      if (args.length === 0) super(nowMs);
      else super(...args);
    }
    static now() { return nowMs; }
  };
  return {
    FakeDate,
    now: () => nowMs,
    advance: (ms) => { nowMs += ms; },
    setTimeout: (fn) => { setImmediate(fn); return 1; },
    clearTimeout: () => {}
  };
}

function createFakeChromeTabs({ initialTabs = [], startId = 100, clock, onSendMessage } = {}) {
  let nextTabId = startId;
  const tabs = initialTabs.map((t) => ({
    status: 'complete',
    autoDiscardable: false,
    pinned: false,
    active: false,
    ...t
  }));
  const sentMessages = [];
  const closedTabIds = [];
  const reloadedTabIds = [];

  const api = {
    async query() {
      return tabs.map((t) => ({ ...t }));
    },
    async get(id) {
      const t = tabs.find((x) => x.id === id);
      if (!t) throw new Error(`Tab ${id} not found`);
      return { ...t };
    },
    async create(opts = {}) {
      const t = {
        id: nextTabId++,
        url: opts.url || 'about:blank',
        title: opts.title || '',
        status: 'complete',
        pinned: Boolean(opts.pinned),
        active: Boolean(opts.active),
        autoDiscardable: false
      };
      tabs.push(t);
      return { ...t };
    },
    async update(id, opts) {
      const t = tabs.find((x) => x.id === id);
      if (!t) throw new Error(`Tab ${id} not found`);
      Object.assign(t, opts);
      return { ...t };
    },
    async remove(id) {
      const idx = tabs.findIndex((x) => x.id === id);
      if (idx >= 0) tabs.splice(idx, 1);
      closedTabIds.push(id);
    },
    async reload(id) {
      reloadedTabIds.push({ tabId: id, ts: clock.now() });
    },
    async sendMessage(id, msg) {
      sentMessages.push({ tabId: id, msg, payload: msg, ts: clock.now() });
      return onSendMessage ? onSendMessage(id, msg) : { ok: true };
    }
  };

  return { tabs, sentMessages, closedTabIds, reloadedTabIds, api };
}

function loadSwModule(filename, { clock, chrome }) {
  const sandbox = {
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
    Uint8Array,
    crypto: crypto.webcrypto,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    chrome,
    self: {}
  };
  sandbox.globalThis = sandbox;
  const files = Array.isArray(filename) ? filename : [filename];
  const vmCtx = vm.createContext(sandbox);
  for (const f of files) {
    const src = fs.readFileSync(path.join(EXT_DIR, f), 'utf8');
    vm.runInContext(src, vmCtx, { filename: f });
  }
  return sandbox;
}

async function runHarnessTests(tests) {
  let passed = 0;
  for (const [name, fn] of tests) {
    try {
      await fn();
      console.log(`PASS ${name}`);
      passed += 1;
    } catch (err) {
      console.error(`FAIL ${name}: ${err.message}`);
    }
  }
  console.log(`Summary: ${passed}/${tests.length} passed`);
  process.exit(passed === tests.length ? 0 : 1);
}

module.exports = {
  createVirtualClock,
  createFakeChromeTabs,
  loadSwModule,
  runHarnessTests
};
