(() => {
  'use strict';

  const MAX_WORKER_LEASES = 5;
  const DEFAULT_IDLE_TIMEOUT_SEC = 7200;
  const MODEL_MODE_IDS = { helium: '56fdd199312815e2', neon: 'e6fa609c3fa255c0', carbon: '95a4c0abcba24364' };
  const UPLOAD_ROOT_PREFIX = '/data/state/uploads/';
  const FILE_INPUT_SELECTORS = [
    'input-area-v2 input[type="file"]',
    'input-container input[type="file"]',
    'uploader input[type="file"]',
    'input[type="file"]'
  ];

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code); err.httpStatus = httpStatus; err.code = code; return err;
  }

  function randomLeaseId() {
    const arr = new Uint8Array(6); crypto.getRandomValues(arr);
    return 'ls_' + Array.from(arr, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  function createLeaseController(ctx, ui) {
    const leases = new Map();
    const tabToLease = new Map();
    const perLeaseChain = new Map();
    const pendingCreates = new Set();
    const rpcIdemInflight = new Map();
    const rpcIdemCache = new Map();
    let hubBaselineCache = { tabId: 0, modeId: '', ts: 0 };

    function checkDeadline(deadlineMs) {
      if (deadlineMs && Date.now() >= deadlineMs) throw makeRpcError(504, 'ERR_RPC_DEADLINE_EXCEEDED', 'RPC deadline exceeded before dispatch');
    }

    async function runIdempotent(key, fn) {
      if (!key) return fn();
      if (rpcIdemCache.has(key)) return rpcIdemCache.get(key);
      if (rpcIdemInflight.has(key)) return rpcIdemInflight.get(key);
      const p = fn();
      rpcIdemInflight.set(key, p);
      try {
        const res = await p;
        if (rpcIdemCache.size >= 128) rpcIdemCache.delete(rpcIdemCache.keys().next().value);
        rpcIdemCache.set(key, res);
        return res;
      } finally {
        rpcIdemInflight.delete(key);
      }
    }

    async function persistLeases() {
      const obj = {};
      for (const [lid, rec] of leases.entries()) obj[lid] = { ...rec };
      await chrome.storage.session.set({ gautoLeases: obj }).catch(() => {});
    }

    async function rehydrate() {
      const data = await chrome.storage.session.get({ gautoLeases: {} }).catch(() => ({ gautoLeases: {} }));
      const allTabs = await chrome.tabs.query({}).catch(() => []);
      const liveIds = new Set(allTabs.map((t) => t.id));
      leases.clear(); tabToLease.clear();
      for (const [lid, raw] of Object.entries(data.gautoLeases || {})) {
        if (raw && raw.tabId && liveIds.has(raw.tabId)) {
          raw.dispatching = false;
          if (raw.pendingTurnSeq && raw.pendingTurnSeq > raw.turnSeq) {
            const snap = await sendTabMsg(raw.tabId, { type: 'LEASE_GET_SNAPSHOT' }, 1500);
            if (snap?.report && Number(snap.report.turnSeq) >= raw.pendingTurnSeq) raw.turnSeq = raw.pendingTurnSeq;
            raw.pendingTurnSeq = 0;
          }
          raw.lastActivityAt = Number(raw.lastActivityAt) || Number(raw.turnStartedAt) || Number(raw.createdAt) || Date.now();
          raw.idleTimeoutSec = Number(raw.idleTimeoutSec) || DEFAULT_IDLE_TIMEOUT_SEC;
          leases.set(lid, raw); tabToLease.set(raw.tabId, lid);
        }
      }
      await persistLeases();
    }

    async function sendTabMsg(tabId, payload, timeoutMs = 6000) {
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        try {
          const res = await chrome.tabs.sendMessage(tabId, payload);
          if (res !== undefined) return res;
        } catch (_) {
          await ctx.ensureTabInjected(tabId);
        }
        await sleep(160);
      }
      return null;
    }

    async function resolveHubTab() {
      const knownId = ctx.getHubTabId ? ctx.getHubTabId() : 0;
      if (knownId) {
        const t = await chrome.tabs.get(knownId).catch(() => null);
        if (t?.id) return t;
      }
      const hubNorm = `${ctx.getAppOrigin()}/app`;
      const allTabs = await chrome.tabs.query({});
      return allTabs.find((t) => {
        if (!t?.id || !(t.url || '').startsWith(hubNorm)) return false;
        const rec = ctx.getPoolRec ? ctx.getPoolRec(t.id) : null;
        return !rec?.captchaChallenge && !rec?.authRequired;
      }) || null;
    }

    async function readHubBaselineMode() {
      const hub = await resolveHubTab();
      if (!hub) return '';
      const now = Date.now();
      if (hubBaselineCache.tabId === hub.id && hubBaselineCache.modeId && (now - hubBaselineCache.ts) < 120000) return hubBaselineCache.modeId;
      const res = await sendTabMsg(hub.id, { type: 'LEASE_READ_BASELINE_MODE' }, 2500);
      const base = String(res?.baselineModeId || '');
      if (base) hubBaselineCache = { tabId: hub.id, modeId: base, ts: now };
      return base;
    }

    async function restoreHubMode(baseline, selected) {
      if (!baseline || !selected || baseline === selected) return;
      const hub = await resolveHubTab();
      if (hub) await sendTabMsg(hub.id, { type: 'LEASE_RESTORE_MODE', modeId: baseline }, 2500).catch(() => {});
    }

    function isCanonicalChatUrl(url) {
      return /\/app\/[A-Za-z0-9_-]+(?:\/?$|\?|#)/.test(String(url || ''));
    }

    function hasGenerationActivity(rec, poolRec) {
      return Boolean(
        rec?.sawTurnActivity ||
        poolRec?.isGenerating ||
        (poolRec?.activeStreams && poolRec.activeStreams.size > 0) ||
        (poolRec?.phase && poolRec.phase !== 'IDLE' && poolRec.phase !== 'STARTING') ||
        (Number(poolRec?.respCount || 0) > Number(rec?.baselineRespCount || 0))
      );
    }

    function failSubmitNotConfirmed(leaseId, url, title, reason) {
      if (ctx.emitDiag) {
        ctx.emitDiag('submit_not_confirmed', 'warn', {
          lease_id: leaseId,
          url: String(url || ''),
          title: String(title || ''),
          reason: String(reason || 'submit_not_confirmed')
        });
      }
      return makeRpcError(502, 'ERR_SUBMIT_NOT_CONFIRMED', String(reason || 'prompt submit not confirmed'));
    }

    function mergeChatUrl(cur, next) {
      const a = String(cur || '').trim(), b = String(next || '').trim();
      if (isCanonicalChatUrl(b)) return b;
      if (isCanonicalChatUrl(a)) return a;
      return b || a;
    }

    async function awaitChatUrl(tabId, isNewTab, rpcDeadlineMs = 0) {
      let deadline = Date.now() + (isNewTab ? 15000 : 1200);
      if (rpcDeadlineMs > 0) deadline = Math.min(deadline, Math.max(Date.now() + 500, rpcDeadlineMs - 1500));
      let lastUrl = '';
      while (Date.now() < deadline) {
        const tab = await chrome.tabs.get(tabId).catch(() => null);
        if (tab?.url) lastUrl = mergeChatUrl(lastUrl, tab.url);
        if (isCanonicalChatUrl(lastUrl)) return lastUrl;
        const snap = await sendTabMsg(tabId, { type: 'LEASE_GET_SNAPSHOT' }, 1200);
        if (snap?.report) ctx.onContentReport({ id: tabId, url: snap.report.url, title: snap.report.title }, '', snap.report);
        lastUrl = mergeChatUrl(lastUrl, snap?.report?.url);
        if (!isNewTab || isCanonicalChatUrl(lastUrl)) return lastUrl;
        await sleep(180);
      }
      return lastUrl;
    }

    function scheduleAsyncRename(leaseId, rawTitle) {
      const clean = String(rawTitle || '').trim().slice(0, 120);
      if (!clean) return;
      const lease = leases.get(leaseId);
      if (lease) lease.desiredTitle = clean;
      (async () => {
        const deadline = Date.now() + 40000;
        while (Date.now() < deadline) {
          const cur = leases.get(leaseId);
          if (!cur || cur.desiredTitle !== clean) return;
          if ((cur.chatUrl || '').includes('/app/')) {
            const path = new URL(cur.chatUrl).pathname;
            const res = await sendTabMsg(cur.tabId, { type: 'LEASE_RENAME_CHAT', chatPath: path, newTitle: clean }, 2500);
            if (res?.ok) { cur.title = clean; ctx.markDirty(); return; }
          }
          await sleep(1500);
        }
      })().catch(() => {});
    }

    function validateModel(raw) {
      const key = String(raw || 'neon').trim().toLowerCase();
      if (!MODEL_MODE_IDS[key]) throw makeRpcError(400, 'ERR_INVALID_MODEL', `unsupported model: ${raw}`);
      return key;
    }

    function requirePrompt(raw) {
      const val = String(raw || '').trim();
      if (!val) throw makeRpcError(400, 'ERR_EMPTY_PROMPT', 'prompt is required');
      return val;
    }

    function validateUploadFiles(raw) {
      if (raw === undefined || raw === null) return [];
      if (!Array.isArray(raw)) throw makeRpcError(400, 'ERR_INVALID_FILES', 'files must be an array');
      const out = [];
      for (const item of raw) {
        if (typeof item !== 'string') throw makeRpcError(400, 'ERR_INVALID_FILES', 'file path must be a string');
        const p = item.trim();
        if (!p || p.includes('\0') || !p.startsWith(UPLOAD_ROOT_PREFIX) || p.split('/').includes('..')) {
          throw makeRpcError(400, 'ERR_INVALID_FILES', `disallowed file path: ${p}`);
        }
        if (p.length <= UPLOAD_ROOT_PREFIX.length || p.endsWith('/')) {
          throw makeRpcError(400, 'ERR_INVALID_FILES', `incomplete file path: ${p}`);
        }
        out.push(p);
      }
      return out;
    }

    async function injectFilesViaCdp(tabId, files) {
      if (!chrome.debugger || typeof chrome.debugger.attach !== 'function' || typeof chrome.debugger.sendCommand !== 'function') {
        throw makeRpcError(502, 'ERR_DEBUGGER_UNAVAILABLE', 'chrome.debugger API unavailable');
      }
      const target = { tabId };
      let attached = false;
      try {
        await chrome.debugger.attach(target, '1.3');
        attached = true;
        const doc = await chrome.debugger.sendCommand(target, 'DOM.getDocument', { depth: 1, pierce: true });
        const rootId = Number(doc?.root?.nodeId) || 0;
        if (!rootId) throw makeRpcError(502, 'ERR_FILE_INPUT_NOT_FOUND', 'failed to inspect document root');
        let nodeId = 0;
        for (const selector of FILE_INPUT_SELECTORS) {
          const hit = await chrome.debugger.sendCommand(target, 'DOM.querySelector', { nodeId: rootId, selector });
          if (Number(hit?.nodeId) > 0) {
            nodeId = Number(hit.nodeId);
            break;
          }
        }
        if (!nodeId) throw makeRpcError(502, 'ERR_FILE_INPUT_NOT_FOUND', 'file input element not found');
        await chrome.debugger.sendCommand(target, 'DOM.setFileInputFiles', { nodeId, files });
        return { ok: true, nodeId, count: files.length };
      } finally {
        if (attached) await chrome.debugger.detach(target).catch(() => {});
      }
    }

    async function attachFilesToTab(tabId, files, deadlineMs) {
      if (!files || files.length === 0) return;
      checkDeadline(deadlineMs);
      const prep = await sendTabMsg(tabId, { type: 'LEASE_PREPARE_UPLOAD' }, 4000);
      const baselineCount = Number(prep?.baselineCount) || 0;
      await injectFilesViaCdp(tabId, files);
      checkDeadline(deadlineMs);
      const rem = deadlineMs ? Math.max(2000, Math.min(30000, deadlineMs - Date.now())) : 30000;
      const waited = await sendTabMsg(tabId, {
        type: 'LEASE_WAIT_ATTACHMENTS',
        expectedCount: files.length,
        baselineCount,
        timeoutMs: rem
      }, rem + 2000);
      if (!waited?.ok) {
        throw makeRpcError(502, waited?.code || 'ERR_FILE_UPLOAD_TIMEOUT', waited?.message || 'attachment upload did not complete');
      }
    }

    function normalizeChatUrl(raw) {
      let parsed;
      try {
        parsed = new URL(String(raw || '').trim());
      } catch (_) {
        throw makeRpcError(400, 'ERR_INVALID_CHAT_URL', `invalid chat_url: ${raw}`);
      }
      const origin = ctx.getAppOrigin();
      if (parsed.origin !== origin) {
        throw makeRpcError(400, 'ERR_INVALID_CHAT_URL', `chat_url origin must be ${origin}`);
      }
      const m = /^\/app\/([A-Za-z0-9_-]+)\/?$/.exec(parsed.pathname);
      if (!m) {
        throw makeRpcError(400, 'ERR_INVALID_CHAT_URL', `chat_url path must be /app/<id>: ${parsed.pathname}`);
      }
      return `${origin}/app/${m[1]}`;
    }

    function findLeaseByChatUrl(normUrl) {
      for (const [lid, rec] of leases.entries()) {
        try {
          if (normalizeChatUrl(rec.chatUrl) === normUrl) return lid;
        } catch (_) {}
      }
      return '';
    }

    function onLeaseReport(tabId, rec) {
      const lid = tabToLease.get(tabId);
      if (!lid) return;
      const lease = leases.get(lid);
      if (!lease || lease.dispatching) return;
      if (rec.url) lease.chatUrl = mergeChatUrl(lease.chatUrl, rec.url);
      if (rec.title) lease.title = rec.title;
      if (!rec.awaitingNewDocFrom && rec.turnSeq === 0 && lease.turnSeq > 0) {
        chrome.tabs.sendMessage(tabId, { type: 'LEASE_SYNC_TURN', turnSeq: lease.turnSeq, baselineRespCount: lease.baselineRespCount }).catch(() => {});
        rec.turnSeq = lease.turnSeq;
      }
      if (rec.isGenerating || rec.phase === 'RUNNING' || rec.phase === 'SETTLING' || rec.anyPendingCard || (rec.activeStreams && rec.activeStreams.size > 0)) {
        lease.lastActivityAt = Date.now();
      }
      if (!rec.awaitingNewDocFrom && rec.turnSeq === lease.turnSeq) {
        if (rec.isGenerating || rec.phase === 'RUNNING' || rec.phase === 'SETTLING' || rec.respCount > lease.baselineRespCount || rec.activeStreams.size > 0) {
          lease.sawTurnActivity = true;
        }
      }
    }

    function computeLeaseStatus(lease, tabAlive, rec, now) {
      if (!tabAlive) return 'TAB_CLOSED';
      if (lease.dispatching) return 'RUNNING';
      if (rec?.captchaChallenge) {
        const confirmed = ctx.isTabCaptchaConfirmed ? ctx.isTabCaptchaConfirmed(lease.tabId, now) : true;
        return confirmed ? 'CAPTCHA_HALT' : 'CAPTCHA_PENDING';
      }
      if (ctx.getAuthState() === 'AUTH_REQUIRED' || rec?.authRequired) return 'AUTH_REQUIRED';
      if (rec && !rec.awaitingNewDocFrom && rec.turnSeq === lease.turnSeq) {
        const quiet = lease.sawTurnActivity && rec.activeStreams.size === 0 && !rec.isGenerating && !rec.anyPendingCard && (rec.lastClickTs === 0 || (now - rec.lastClickTs) >= 10000);
        if (quiet) {
          if (rec.phase === 'COMPLETED') return 'TURN_COMPLETED';
          if (rec.phase === 'SETTLING') return 'SETTLING';
          if (rec.respCount > lease.baselineRespCount && (now - (lease.turnStartedAt || 0)) >= 1500) return 'TURN_COMPLETED';
        }
      }
      if (lease.sawTurnActivity || rec?.isGenerating || (rec?.activeStreams?.size > 0)) return 'RUNNING';
      return 'STARTING';
    }

    async function serializeLease(lease, refreshDom) {
      const tab = await chrome.tabs.get(lease.tabId).catch(() => null);
      if (tab && refreshDom && !lease.dispatching) {
        const snap = await sendTabMsg(lease.tabId, { type: 'LEASE_GET_SNAPSHOT' }, 2000);
        if (snap?.report) ctx.onContentReport(tab, '', snap.report);
      }
      const rec = ctx.getPoolRec(lease.tabId);
      const status = computeLeaseStatus(lease, Boolean(tab), rec, Date.now());
      const curTurn = Boolean(rec && rec.turnSeq === lease.turnSeq);
      return {
        lease_id: lease.leaseId, target_id: String(lease.tabId),
        chat_url: lease.chatUrl || tab?.url || '', title: lease.title || tab?.title || '',
        model: lease.model, status,
        page_phase: curTurn ? (rec.phase || 'IDLE') : 'STARTING',
        turn_seq: lease.turnSeq, approvals: lease.approvals || 0,
        active_streams: rec ? rec.activeStreams.size : 0,
        is_generating: Boolean(rec?.isGenerating), has_pending_card: Boolean(rec?.anyPendingCard),
        last_activity_at: lease.lastActivityAt ? new Date(lease.lastActivityAt).toISOString() : '',
        idle_timeout_sec: Number(lease.idleTimeoutSec) || DEFAULT_IDLE_TIMEOUT_SEC,
        latest_response: curTurn ? (rec.latestResponse || '') : ''
      };
    }

    function withLeaseLock(leaseId, fn) {
      const prev = perLeaseChain.get(leaseId) || Promise.resolve();
      const next = prev.then(fn, fn);
      perLeaseChain.set(leaseId, next.catch(() => {}));
      return next;
    }

    async function createLease(payload, opts = {}) {
      const model = validateModel(payload.model);
      const prompt = requirePrompt(payload.prompt);
      const files = validateUploadFiles(payload.files);
      const deadlineMs = Number(opts.deadlineMs) || 0;
      if (ctx.isCaptchaHalt()) throw makeRpcError(503, 'ERR_CAPTCHA_HALT', 'captcha challenge active');
      if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(503, 'ERR_AUTH_REQUIRED', 'Google session signed out');
      if ((leases.size + pendingCreates.size) >= MAX_WORKER_LEASES) throw makeRpcError(429, 'ERR_LEASE_CAPACITY', 'max 5 concurrent worker leases reached');
      const leaseId = randomLeaseId();
      pendingCreates.add(leaseId);
      const hubUrl = `${ctx.getAppOrigin()}/app`;
      const dispatchStartMs = Date.now();
      let tab = null;
      let warmHit = false;
      let claimedTabId = 0;
      const normRoot = (raw) => String(raw || '').split('#')[0].split('?')[0].replace(/\/+$/, '');
      try {
        const claimed = ctx.claimWarmTab ? ctx.claimWarmTab() : null;
        if (claimed?.tabId) {
          claimedTabId = claimed.tabId;
          tabToLease.set(claimedTabId, leaseId);
          const liveTab = await chrome.tabs.get(claimedTabId).catch(() => null);
          if (liveTab?.id && !liveTab.pinned && normRoot(liveTab.url) === normRoot(hubUrl)) {
            const fastReady = await sendTabMsg(liveTab.id, { type: 'LEASE_WAIT_COMPOSER', requireTaskToggle: true, timeoutMs: 2000 }, 2500).catch(() => null);
            if (fastReady?.ok) {
              tab = liveTab;
              warmHit = true;
            } else {
              tabToLease.delete(claimedTabId);
              await chrome.tabs.remove(liveTab.id).catch(() => {});
              claimedTabId = 0;
            }
          } else {
            tabToLease.delete(claimedTabId);
            if (liveTab?.id && !liveTab.pinned) await chrome.tabs.remove(liveTab.id).catch(() => {});
            claimedTabId = 0;
          }
        }
        if (!tab) {
          tab = await chrome.tabs.create({ url: hubUrl, active: false, pinned: false });
          if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tab.id, { eventKind: 'lease_tab_created', role: 'LEASED', origin: 'lease_create', url: hubUrl, extraFields: { lease_id: leaseId, url: hubUrl } });
          else if (ctx.emitEvent) ctx.emitEvent('lease_tab_created', { tab_id: tab.id, role: 'LEASED', origin: 'lease_create', url_kind: 'hub', lease_id: leaseId, url: hubUrl });
        } else if (ctx.tabTelemetry) {
          ctx.tabTelemetry.noteTransition(tab.id, { role: 'LEASED', origin: 'lease_create', url: hubUrl, active: true });
        }
        const now = Date.now();
        const rec = {
          leaseId, tabId: tab.id, chatUrl: hubUrl, title: '', desiredTitle: '',
          model, turnSeq: 1, pendingTurnSeq: 1, baselineRespCount: 0, sawTurnActivity: false,
          dispatching: true, approvals: 0, createdAt: now, turnStartedAt: now,
          lastActivityAt: now, idleTimeoutSec: Number(payload.idle_timeout_sec) || DEFAULT_IDLE_TIMEOUT_SEC
        };
        leases.set(leaseId, rec); tabToLease.set(tab.id, leaseId); pendingCreates.delete(leaseId); await persistLeases();

        if (!warmHit) {
          const ready = await sendTabMsg(tab.id, { type: 'LEASE_WAIT_COMPOSER', requireTaskToggle: true, timeoutMs: 12000 }, 13000);
          if (!ready?.ok) throw new Error(ready?.code || 'ERR_COMPOSER_NOT_READY');
        }
        checkDeadline(deadlineMs);

        const modeId = MODEL_MODE_IDS[model];
        const act = await ui.enqueue(1, async () => {
          checkDeadline(deadlineMs);
          const hubBase = await readHubBaselineMode().catch(() => '');
          let res = null;
          try {
            await chrome.tabs.update(tab.id, { active: true });
            if (files.length > 0) await attachFilesToTab(tab.id, files, deadlineMs);
            res = await sendTabMsg(tab.id, {
              type: 'LEASE_ACTUATE_TURN',
              spec: { turnSeq: 1, modeId, ensureTask: true, prompt, interrupt: false, deadlineMs }
            }, 15000);
            return res;
          } finally {
            await restoreHubMode(hubBase || res?.baselineModeId || '', modeId).catch(() => {});
          }
        });
        if (!act?.ok) {
          if (act?.code === 'ERR_SUBMIT_NOT_CONFIRMED') {
            throw failSubmitNotConfirmed(leaseId, rec.chatUrl || hubUrl, rec.title || '', 'actuate_unconfirmed');
          }
          throw new Error(act?.code || 'ERR_ACTUATION_FAILED');
        }

        rec.baselineRespCount = Number(act.respCountBefore) || 0; rec.pendingTurnSeq = 0; rec.turnStartedAt = Date.now(); rec.lastActivityAt = rec.turnStartedAt; rec.dispatching = false;
        let landedUrl = '';
        let awaitErr = null;
        try {
          landedUrl = await awaitChatUrl(tab.id, true, deadlineMs);
        } catch (e) {
          awaitErr = e;
        }
        if (landedUrl) rec.chatUrl = mergeChatUrl(rec.chatUrl, landedUrl);
        const poolRec = ctx.getPoolRec ? ctx.getPoolRec(tab.id) : null;
        if (!isCanonicalChatUrl(rec.chatUrl) && !hasGenerationActivity(rec, poolRec)) {
          const reason = awaitErr ? `await_chat_url_error:${String(awaitErr?.message || awaitErr)}` : 'bare_app_idle_zero_streams';
          throw failSubmitNotConfirmed(leaseId, rec.chatUrl || landedUrl || hubUrl, rec.title || poolRec?.title || '', reason);
        }
        if (payload.title) scheduleAsyncRename(leaseId, payload.title);
        await persistLeases();
        if (ctx.scheduleWarmReplenish) ctx.scheduleWarmReplenish();
        ctx.markDirty();
        return { httpStatus: 201, data: { ok: true, lease_id: leaseId, target_id: String(tab.id), chat_url: rec.chatUrl, model, turn_seq: 1, desired_title: rec.desiredTitle, warm_hit: warmHit, dispatch_ms: Math.max(0, Date.now() - dispatchStartMs) } };
      } catch (err) {
        pendingCreates.delete(leaseId); leases.delete(leaseId);
        if (claimedTabId && (!tab || tab.id !== claimedTabId)) tabToLease.delete(claimedTabId);
        if (tab?.id) { tabToLease.delete(tab.id); await chrome.tabs.remove(tab.id).catch(() => {}); }
        await persistLeases();
        if (ctx.scheduleWarmReplenish) ctx.scheduleWarmReplenish();
        if (err.httpStatus) throw err;
        throw makeRpcError(502, 'ERR_ACTUATION_FAILED', String(err?.message || err));
      }
    }

    async function findPassiveTabByUrl(normUrl) {
      const allTabs = await chrome.tabs.query({}).catch(() => []);
      for (const t of allTabs) {
        if (!t?.id || t.pinned || tabToLease.has(t.id) || (ctx.isWarmTab && ctx.isWarmTab(t.id))) continue;
        try {
          if (normalizeChatUrl(t.url) === normUrl) return t;
        } catch (_) {}
      }
      return null;
    }

    async function attachLease(payload, opts = {}) {
      const chatUrl = normalizeChatUrl(payload.chat_url);
      const deadlineMs = Number(opts.deadlineMs) || 0;
      if (ctx.isCaptchaHalt()) throw makeRpcError(503, 'ERR_CAPTCHA_HALT', 'captcha challenge active');
      if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(503, 'ERR_AUTH_REQUIRED', 'Google session signed out');
      const existingLid = findLeaseByChatUrl(chatUrl);
      if (existingLid) {
        const dup = makeRpcError(409, 'ERR_ALREADY_LEASED', `chat_url already leased by ${existingLid}`);
        dup.existingLeaseId = existingLid;
        throw dup;
      }
      if ((leases.size + pendingCreates.size) >= MAX_WORKER_LEASES) {
        throw makeRpcError(429, 'ERR_LEASE_CAPACITY', 'max 5 concurrent worker leases reached');
      }
      const leaseId = randomLeaseId();
      pendingCreates.add(leaseId);
      let tab = null;
      let createdTab = false;
      try {
        tab = await findPassiveTabByUrl(chatUrl);
        if (!tab) {
          tab = await chrome.tabs.create({ url: chatUrl, active: false, pinned: false });
          if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tab.id, { eventKind: 'lease_tab_created', role: 'LEASED', origin: 'lease_attach', url: chatUrl, extraFields: { lease_id: leaseId, url: chatUrl } });
          else if (ctx.emitEvent) ctx.emitEvent('lease_tab_created', { tab_id: tab.id, role: 'LEASED', origin: 'lease_attach', url_kind: 'chat', lease_id: leaseId, url: chatUrl });
          createdTab = true;
        }
        const now = Date.now();
        const rec = {
          leaseId, tabId: tab.id, chatUrl, title: String(tab.title || ''), desiredTitle: '',
          model: 'neon', turnSeq: 0, pendingTurnSeq: 0, baselineRespCount: 0,
          sawTurnActivity: true, dispatching: false, approvals: 0,
          createdAt: now, turnStartedAt: now, lastActivityAt: now,
          idleTimeoutSec: Number(payload.idle_timeout_sec) || DEFAULT_IDLE_TIMEOUT_SEC
        };
        leases.set(leaseId, rec); tabToLease.set(tab.id, leaseId); pendingCreates.delete(leaseId);
        await persistLeases();

        const ready = await sendTabMsg(tab.id, { type: 'LEASE_WAIT_COMPOSER', requireTaskToggle: false, timeoutMs: 12000 }, 13000);
        if (!ready?.ok) throw new Error(ready?.code || 'ERR_COMPOSER_NOT_READY');
        checkDeadline(deadlineMs);

        const view = await serializeLease(rec, true);
        rec.lastActivityAt = Date.now();
        await persistLeases();
        ctx.markDirty();
        return {
          httpStatus: 201,
          data: {
            ok: true, lease_id: leaseId, target_id: String(tab.id), chat_url: view.chat_url || chatUrl,
            title: view.title, status: view.status, latest_response: view.latest_response
          }
        };
      } catch (err) {
        pendingCreates.delete(leaseId); leases.delete(leaseId);
        if (tab?.id) {
          tabToLease.delete(tab.id);
          if (createdTab) await chrome.tabs.remove(tab.id).catch(() => {});
        }
        await persistLeases();
        if (err.httpStatus) throw err;
        throw makeRpcError(502, 'ERR_ATTACH_FAILED', String(err?.message || err));
      }
    }

    function sendTurn(payload, opts = {}) {
      const leaseId = String(payload.lease_id || '');
      const prompt = requirePrompt(payload.prompt);
      const files = validateUploadFiles(payload.files);
      const deadlineMs = Number(opts.deadlineMs) || 0;
      return withLeaseLock(leaseId, async () => {
        const lease = leases.get(leaseId);
        if (!lease) throw makeRpcError(404, 'ERR_LEASE_NOT_FOUND', `unknown lease_id: ${leaseId}`);
        if (ctx.isCaptchaHalt()) throw makeRpcError(503, 'ERR_CAPTCHA_HALT', 'captcha challenge active');
        if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(503, 'ERR_AUTH_REQUIRED', 'Google session signed out');
        const newModel = payload.model ? validateModel(payload.model) : lease.model;
        const modeId = newModel !== lease.model ? MODEL_MODE_IDS[newModel] : '';
        const nextSeq = lease.turnSeq + 1;
        lease.dispatching = true;
        lease.pendingTurnSeq = nextSeq;
        await persistLeases();
        try {
          const ready = await sendTabMsg(lease.tabId, { type: 'LEASE_WAIT_COMPOSER', requireTaskToggle: false, timeoutMs: 12000 }, 13000);
          if (!ready?.ok) throw new Error(ready?.code || 'ERR_COMPOSER_NOT_READY');
          checkDeadline(deadlineMs);
          const act = await ui.enqueue(1, async () => {
            checkDeadline(deadlineMs);
            const hubBase = modeId ? await readHubBaselineMode().catch(() => '') : '';
            let res = null;
            try {
              await chrome.tabs.update(lease.tabId, { active: true });
              if (files.length > 0) await attachFilesToTab(lease.tabId, files, deadlineMs);
              res = await sendTabMsg(lease.tabId, {
                type: 'LEASE_ACTUATE_TURN',
                spec: { turnSeq: nextSeq, modeId, ensureTask: false, prompt, interrupt: Boolean(payload.interrupt), deadlineMs }
              }, 15000);
              return res;
            } finally {
              if (modeId) await restoreHubMode(hubBase || res?.baselineModeId || '', modeId).catch(() => {});
            }
          });
          if (!act?.ok) {
            if (act?.code === 'ERR_SUBMIT_NOT_CONFIRMED') {
              throw failSubmitNotConfirmed(leaseId, lease.chatUrl || '', lease.title || '', 'send_turn_unconfirmed');
            }
            throw new Error(act?.code || 'ERR_ACTUATION_FAILED');
          }
          const ts = Date.now();
          lease.model = newModel; lease.turnSeq = nextSeq; lease.baselineRespCount = Number(act.respCountBefore) || 0; lease.sawTurnActivity = false; lease.turnStartedAt = ts; lease.lastActivityAt = ts;
        } catch (err) {
          if (err.httpStatus) throw err;
          throw makeRpcError(502, 'ERR_ACTUATION_FAILED', String(err?.message || err));
        } finally { lease.pendingTurnSeq = 0; lease.dispatching = false; }
        if (payload.title) scheduleAsyncRename(leaseId, payload.title);
        await persistLeases(); ctx.markDirty();
        return { httpStatus: 200, data: { ok: true, lease_id: leaseId, chat_url: lease.chatUrl || '', turn_seq: lease.turnSeq, model: lease.model, desired_title: lease.desiredTitle } };
      });
    }

    function stopTurn(payload) {
      const leaseId = String(payload.lease_id || '');
      return withLeaseLock(leaseId, async () => {
        const lease = leases.get(leaseId);
        if (!lease) throw makeRpcError(404, 'ERR_LEASE_NOT_FOUND', `unknown lease_id: ${leaseId}`);
        const res = await sendTabMsg(lease.tabId, { type: 'LEASE_STOP' }, 3000);
        return { httpStatus: 200, data: { ok: true, lease_id: leaseId, stopped: Boolean(res?.stopped) } };
      });
    }

    function releaseLease(payload) {
      const leaseId = String(payload.lease_id || '');
      return withLeaseLock(leaseId, async () => {
        const lease = leases.get(leaseId);
        if (!lease) throw makeRpcError(404, 'ERR_LEASE_NOT_FOUND', `unknown lease_id: ${leaseId}`);
        leases.delete(leaseId); tabToLease.delete(lease.tabId); perLeaseChain.delete(leaseId);
        const relAge = Math.max(0, Math.round((Date.now() - (lease.createdAt || Date.now())) / 1000));
        const relIdle = Math.max(0, Math.round((Date.now() - (lease.lastActivityAt || lease.createdAt || Date.now())) / 1000));
        if (ctx.tabTelemetry) ctx.tabTelemetry.noteClosed(lease.tabId, { eventKind: 'lease_released', closeReason: 'lease_released', role: 'LEASED', url: lease.chatUrl || '', idleSec: relIdle, extraFields: { lease_id: leaseId, url: lease.chatUrl || '' } });
        else ctx.emitEvent('lease_released', { tab_id: lease.tabId, role: 'LEASED', age_s: relAge, idle_s: relIdle, had_chat: Boolean((lease.chatUrl || '').includes('/app/')), close_reason: 'lease_released', lease_id: leaseId, url: lease.chatUrl || '' });
        await chrome.tabs.remove(lease.tabId).catch(() => {}); await persistLeases();
        if (ctx.scheduleWarmReplenish) ctx.scheduleWarmReplenish();
        ctx.markDirty();
        return { httpStatus: 200, data: { ok: true, lease_id: leaseId, chat_url: lease.chatUrl || '' } };
      });
    }

    async function sweepIdleLeases(now = Date.now()) {
      const reclaimed = [];
      for (const [lid, lease] of [...leases.entries()]) {
        if (lease.dispatching) continue;
        const rec = ctx.getPoolRec(lease.tabId);
        if (rec?.isGenerating || rec?.anyPendingCard || (rec?.activeStreams && rec.activeStreams.size > 0)) continue;
        const status = computeLeaseStatus(lease, true, rec, now);
        if (status !== 'TURN_COMPLETED') continue;
        const idleSec = Number(lease.idleTimeoutSec) || DEFAULT_IDLE_TIMEOUT_SEC;
        const lastTs = Number(lease.lastActivityAt) || Number(lease.turnStartedAt) || Number(lease.createdAt) || now;
        if ((now - lastTs) < idleSec * 1000) continue;
        leases.delete(lid); tabToLease.delete(lease.tabId); perLeaseChain.delete(lid);
        const recAge = Math.max(0, Math.round((now - (lease.createdAt || now)) / 1000));
        const recIdle = Math.max(0, Math.round((now - lastTs) / 1000));
        if (ctx.tabTelemetry) ctx.tabTelemetry.noteClosed(lease.tabId, { eventKind: 'lease_reclaimed', closeReason: 'lease_reclaimed', role: 'LEASED', url: lease.chatUrl || '', idleSec: recIdle, extraFields: { lease_id: lid, url: lease.chatUrl || '', idle_timeout_sec: idleSec, reason: 'idle_timeout' } });
        else ctx.emitEvent('lease_reclaimed', { tab_id: lease.tabId, role: 'LEASED', age_s: recAge, idle_s: recIdle, had_chat: Boolean((lease.chatUrl || '').includes('/app/')), close_reason: 'lease_reclaimed', lease_id: lid, url: lease.chatUrl || '', idle_timeout_sec: idleSec, reason: 'idle_timeout' });
        await chrome.tabs.remove(lease.tabId).catch(() => {});
        reclaimed.push(lid);
      }
      if (reclaimed.length > 0) { await persistLeases(); ctx.markDirty(); }
      return reclaimed;
    }

    async function handleRpc(action, payload, opts = {}) {
      const p = payload || {};
      const rid = String(p.request_id || '');
      if (action === 'create_lease') return runIdempotent(rid ? `create:${rid}` : '', () => createLease(p, opts));
      if (action === 'attach_lease') return runIdempotent(rid ? `attach:${rid}` : '', () => attachLease(p, opts));
      if (action === 'send_turn') return runIdempotent(rid ? `turn:${p.lease_id || ''}:${rid}` : '', () => sendTurn(p, opts));
      if (action === 'stop_turn') return stopTurn(payload || {});
      if (action === 'release_lease') return releaseLease(payload || {});
      if (action === 'get_lease') {
        const lid = String(p.lease_id || ''), lease = leases.get(lid);
        if (!lease) throw makeRpcError(404, 'ERR_LEASE_NOT_FOUND', `unknown lease_id: ${lid}`);
        lease.lastActivityAt = Date.now();
        return { httpStatus: 200, data: { ok: true, lease: await serializeLease(lease, true) } };
      }
      if (action === 'list_leases') {
        const items = []; for (const lease of leases.values()) items.push(await serializeLease(lease, false));
        return { httpStatus: 200, data: { ok: true, leases: items } };
      }
      throw makeRpcError(400, 'ERR_UNKNOWN_ACTION', `unknown action: ${action}`);
    }

    return {
      rehydrate, onLeaseReport, handleRpc, sweepIdleLeases,
      noteApprovalOnTab: (tabId) => {
        const lid = tabToLease.get(tabId);
        if (lid && leases.has(lid)) {
          const lease = leases.get(lid);
          lease.approvals = (lease.approvals || 0) + 1;
          lease.lastActivityAt = Date.now();
        }
      },
      onTabUrlChanged: (tabId, url) => {
        const lid = tabToLease.get(tabId);
        const lease = lid ? leases.get(lid) : null;
        if (!lease || !url) return;
        const merged = mergeChatUrl(lease.chatUrl, url);
        if (merged && merged !== lease.chatUrl) { lease.chatUrl = merged; persistLeases(); ctx.markDirty(); }
      },
      onTabRemoved: (tabId) => {
        const lid = tabToLease.get(tabId);
        if (lid) { tabToLease.delete(tabId); leases.delete(lid); persistLeases(); ctx.markDirty(); }
      },
      isLeased: (tabId) => tabToLease.has(tabId),
      getLeaseIdForTab: (tabId) => tabToLease.get(tabId) || '',
      getLeaseChatUrlForTab: (tabId) => {
        const lid = tabToLease.get(tabId);
        return (lid && leases.get(lid)?.chatUrl) || '';
      },
      getActiveCount: () => leases.size + pendingCreates.size,
      getLeasedNormUrls: (normFn) => [...leases.values()].map((l) => normFn(l.chatUrl)).filter(Boolean)
    };
  }

  self.GautoLease = { createLeaseController, MODEL_MODE_IDS };
})();
