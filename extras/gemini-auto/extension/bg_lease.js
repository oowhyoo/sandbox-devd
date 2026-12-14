(() => {
  'use strict';

  const MAX_WORKER_LEASES = 5;
  const DIFFICULTY_MODE_IDS = {
    simple: '56fdd199312815e2',
    standard: '797f3d0293f288ad',
    hard: '95a4c0abcba24364'
  };

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code);
    err.httpStatus = httpStatus;
    err.code = code;
    return err;
  }

  function randomLeaseId() {
    const arr = new Uint8Array(6);
    crypto.getRandomValues(arr);
    return 'ls_' + Array.from(arr, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  function createLeaseController(ctx, ui) {
    const leases = new Map();
    const tabToLease = new Map();
    const perLeaseChain = new Map();
    let reservedCount = 0;
    let hubBaselineCache = { tabId: 0, modeId: '', ts: 0 };

    async function persistLeases() {
      const obj = {};
      for (const [lid, rec] of leases.entries()) obj[lid] = { ...rec };
      await chrome.storage.session.set({ gautoLeases: obj }).catch(() => {});
    }

    async function rehydrate() {
      const data = await chrome.storage.session.get({ gautoLeases: {} }).catch(() => ({ gautoLeases: {} }));
      const allTabs = await chrome.tabs.query({}).catch(() => []);
      const liveIds = new Set(allTabs.map((t) => t.id));
      leases.clear();
      tabToLease.clear();
      for (const [lid, raw] of Object.entries(data.gautoLeases || {})) {
        if (raw && raw.tabId && liveIds.has(raw.tabId)) {
          raw.dispatching = false;
          leases.set(lid, raw);
          tabToLease.set(raw.tabId, lid);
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

    async function readHubBaselineMode() {
      const allTabs = await chrome.tabs.query({});
      const hub = allTabs.find((t) => t.pinned && t.id);
      if (!hub) return '';
      const now = Date.now();
      if (hubBaselineCache.tabId === hub.id && hubBaselineCache.modeId && (now - hubBaselineCache.ts) < 120000) {
        return hubBaselineCache.modeId;
      }
      const res = await sendTabMsg(hub.id, { type: 'LEASE_READ_BASELINE_MODE' }, 2500);
      const base = String(res?.baselineModeId || '');
      if (base) hubBaselineCache = { tabId: hub.id, modeId: base, ts: now };
      return base;
    }

    async function restoreHubMode(baseline, selected) {
      if (!baseline || !selected || baseline === selected) return;
      const allTabs = await chrome.tabs.query({});
      const hub = allTabs.find((t) => t.pinned && t.id);
      if (hub) await sendTabMsg(hub.id, { type: 'LEASE_RESTORE_MODE', modeId: baseline }, 2500).catch(() => {});
    }

    async function awaitChatUrl(tabId, isNewTab) {
      const deadline = Date.now() + (isNewTab ? 6000 : 1200);
      let lastUrl = '';
      while (Date.now() < deadline) {
        const snap = await sendTabMsg(tabId, { type: 'LEASE_GET_SNAPSHOT' }, 1200);
        if (snap?.report) ctx.onContentReport({ id: tabId, url: snap.report.url, title: snap.report.title }, '', snap.report);
        lastUrl = String(snap?.report?.url || lastUrl);
        if (!isNewTab || lastUrl.includes('/app/')) return lastUrl;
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

    function validateDifficulty(raw) {
      const key = String(raw || 'standard').trim().toLowerCase();
      if (!DIFFICULTY_MODE_IDS[key]) throw makeRpcError(400, 'ERR_INVALID_DIFFICULTY', `unsupported difficulty: ${raw}`);
      return key;
    }

    function requirePrompt(raw) {
      const val = String(raw || '').trim();
      if (!val) throw makeRpcError(400, 'ERR_EMPTY_PROMPT', 'prompt is required');
      return val;
    }

    function onLeaseReport(tabId, rec) {
      const lid = tabToLease.get(tabId);
      if (!lid) return;
      const lease = leases.get(lid);
      if (!lease || lease.dispatching) return;
      if (rec.url) lease.chatUrl = rec.url;
      if (rec.title) lease.title = rec.title;
      if (!rec.awaitingNewDocFrom && rec.turnSeq === lease.turnSeq) {
        if (rec.isGenerating || rec.phase === 'RUNNING' || rec.phase === 'SETTLING' || rec.respCount > lease.baselineRespCount || rec.activeStreams.size > 0) {
          lease.sawTurnActivity = true;
        }
      }
    }

    function computeLeaseStatus(lease, tabAlive, rec, now) {
      if (!tabAlive) return 'TAB_CLOSED';
      if (lease.dispatching) return 'RUNNING';
      if (ctx.isCaptchaHalt() || rec?.captchaChallenge) return 'CAPTCHA_HALT';
      if (ctx.getAuthState() === 'AUTH_REQUIRED' || rec?.authRequired) return 'AUTH_REQUIRED';
      if (rec && !rec.awaitingNewDocFrom && rec.turnSeq === lease.turnSeq) {
        const quiet = lease.sawTurnActivity && rec.activeStreams.size === 0 && !rec.isGenerating && !rec.anyPendingCard && (rec.lastClickTs === 0 || (now - rec.lastClickTs) >= 10000);
        if (quiet) {
          if (rec.phase === 'COMPLETED') return 'TURN_COMPLETED';
          if (rec.phase === 'SETTLING') return 'SETTLING';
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
        difficulty: lease.difficulty, status,
        page_phase: curTurn ? (rec.phase || 'IDLE') : 'STARTING',
        turn_seq: lease.turnSeq, approvals: lease.approvals || 0,
        active_streams: rec ? rec.activeStreams.size : 0,
        is_generating: Boolean(rec?.isGenerating), has_pending_card: Boolean(rec?.anyPendingCard),
        latest_response: curTurn ? (rec.latestResponse || '') : ''
      };
    }

    function withLeaseLock(leaseId, fn) {
      const prev = perLeaseChain.get(leaseId) || Promise.resolve();
      const next = prev.then(fn, fn);
      perLeaseChain.set(leaseId, next.catch(() => {}));
      return next;
    }

    async function createLease(payload) {
      const diff = validateDifficulty(payload.difficulty);
      const prompt = requirePrompt(payload.prompt);
      if (ctx.isCaptchaHalt()) throw makeRpcError(503, 'ERR_CAPTCHA_HALT', 'captcha challenge active');
      if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(503, 'ERR_AUTH_REQUIRED', 'Google session signed out');
      if ((leases.size + reservedCount) >= MAX_WORKER_LEASES) {
        throw makeRpcError(429, 'ERR_LEASE_CAPACITY', 'max 5 concurrent worker leases reached');
      }
      reservedCount += 1;
      const leaseId = randomLeaseId();
      const hubUrl = `${ctx.getAppOrigin()}/app`;
      let tab = null;
      try {
        const hubBase = await readHubBaselineMode().catch(() => '');
        tab = await chrome.tabs.create({ url: hubUrl, active: false, pinned: false });
        const rec = {
          leaseId, tabId: tab.id, chatUrl: hubUrl, title: '', desiredTitle: '',
          difficulty: diff, turnSeq: 1, baselineRespCount: 0, sawTurnActivity: false,
          dispatching: true, approvals: 0, createdAt: Date.now()
        };
        leases.set(leaseId, rec);
        tabToLease.set(tab.id, leaseId);
        reservedCount -= 1;

        const ready = await sendTabMsg(tab.id, { type: 'LEASE_WAIT_COMPOSER', requireTaskToggle: true, timeoutMs: 12000 }, 13000);
        if (!ready?.ok) throw new Error(ready?.code || 'ERR_COMPOSER_NOT_READY');

        const modeId = DIFFICULTY_MODE_IDS[diff];
        const act = await ui.enqueue(1, async () => {
          await chrome.tabs.update(tab.id, { active: true });
          return sendTabMsg(tab.id, {
            type: 'LEASE_ACTUATE_TURN',
            spec: { turnSeq: 1, modeId, ensureTask: true, prompt, interrupt: false }
          }, 8000);
        });
        if (!act?.ok) throw new Error(act?.code || 'ERR_ACTUATION_FAILED');

        rec.baselineRespCount = Number(act.respCountBefore) || 0;
        rec.dispatching = false;
        const landedUrl = await awaitChatUrl(tab.id, true).catch(() => '');
        if (landedUrl) rec.chatUrl = landedUrl;
        await restoreHubMode(hubBase || act.baselineModeId || '', modeId).catch(() => {});
        if (payload.title) scheduleAsyncRename(leaseId, payload.title);
        await persistLeases();
        ctx.markDirty();
        return {
          httpStatus: 201,
          data: {
            ok: true, lease_id: leaseId, target_id: String(tab.id), chat_url: rec.chatUrl,
            difficulty: diff, turn_seq: 1, desired_title: rec.desiredTitle
          }
        };
      } catch (err) {
        if (!leases.has(leaseId)) reservedCount = Math.max(0, reservedCount - 1);
        leases.delete(leaseId);
        if (tab?.id) { tabToLease.delete(tab.id); await chrome.tabs.remove(tab.id).catch(() => {}); }
        await persistLeases();
        if (err.httpStatus) throw err;
        throw makeRpcError(502, 'ERR_ACTUATION_FAILED', String(err?.message || err));
      }
    }

    function sendTurn(payload) {
      const leaseId = String(payload.lease_id || '');
      const prompt = requirePrompt(payload.prompt);
      return withLeaseLock(leaseId, async () => {
        const lease = leases.get(leaseId);
        if (!lease) throw makeRpcError(404, 'ERR_LEASE_NOT_FOUND', `unknown lease_id: ${leaseId}`);
        if (ctx.isCaptchaHalt()) throw makeRpcError(503, 'ERR_CAPTCHA_HALT', 'captcha challenge active');
        if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(503, 'ERR_AUTH_REQUIRED', 'Google session signed out');
        const newDiff = payload.difficulty ? validateDifficulty(payload.difficulty) : lease.difficulty;
        const modeId = newDiff !== lease.difficulty ? DIFFICULTY_MODE_IDS[newDiff] : '';
        const nextSeq = lease.turnSeq + 1;
        lease.dispatching = true;
        try {
          const ready = await sendTabMsg(lease.tabId, { type: 'LEASE_WAIT_COMPOSER', requireTaskToggle: false, timeoutMs: 12000 }, 13000);
          if (!ready?.ok) throw new Error(ready?.code || 'ERR_COMPOSER_NOT_READY');
          const act = await ui.enqueue(1, async () => {
            await chrome.tabs.update(lease.tabId, { active: true });
            return sendTabMsg(lease.tabId, {
              type: 'LEASE_ACTUATE_TURN',
              spec: { turnSeq: nextSeq, modeId, ensureTask: false, prompt, interrupt: Boolean(payload.interrupt) }
            }, 8000);
          });
          if (!act?.ok) throw new Error(act?.code || 'ERR_ACTUATION_FAILED');
          lease.difficulty = newDiff;
          lease.turnSeq = nextSeq;
          lease.baselineRespCount = Number(act.respCountBefore) || 0;
          lease.sawTurnActivity = false;
        } catch (err) {
          if (err.httpStatus) throw err;
          throw makeRpcError(502, 'ERR_ACTUATION_FAILED', String(err?.message || err));
        } finally {
          lease.dispatching = false;
        }
        if (payload.title) scheduleAsyncRename(leaseId, payload.title);
        await persistLeases();
        ctx.markDirty();
        return {
          httpStatus: 200,
          data: { ok: true, lease_id: leaseId, turn_seq: lease.turnSeq, difficulty: lease.difficulty, desired_title: lease.desiredTitle }
        };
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
        leases.delete(leaseId);
        tabToLease.delete(lease.tabId);
        perLeaseChain.delete(leaseId);
        await chrome.tabs.remove(lease.tabId).catch(() => {});
        await persistLeases();
        ctx.emitEvent('lease_released', { lease_id: leaseId, url: lease.chatUrl || '' });
        ctx.markDirty();
        return { httpStatus: 200, data: { ok: true, lease_id: leaseId } };
      });
    }

    async function handleRpc(action, payload) {
      if (action === 'create_lease') return createLease(payload || {});
      if (action === 'send_turn') return sendTurn(payload || {});
      if (action === 'stop_turn') return stopTurn(payload || {});
      if (action === 'release_lease') return releaseLease(payload || {});
      if (action === 'get_lease') {
        const lid = String(payload?.lease_id || '');
        const lease = leases.get(lid);
        if (!lease) throw makeRpcError(404, 'ERR_LEASE_NOT_FOUND', `unknown lease_id: ${lid}`);
        return { httpStatus: 200, data: { ok: true, lease: await serializeLease(lease, true) } };
      }
      if (action === 'list_leases') {
        const items = [];
        for (const lease of leases.values()) items.push(await serializeLease(lease, false));
        return { httpStatus: 200, data: { ok: true, leases: items } };
      }
      throw makeRpcError(400, 'ERR_UNKNOWN_ACTION', `unknown action: ${action}`);
    }

    return {
      rehydrate, onLeaseReport, handleRpc,
      noteApprovalOnTab: (tabId) => {
        const lid = tabToLease.get(tabId);
        if (lid && leases.has(lid)) leases.get(lid).approvals = (leases.get(lid).approvals || 0) + 1;
      },
      onTabRemoved: (tabId) => {
        const lid = tabToLease.get(tabId);
        if (lid) { tabToLease.delete(tabId); leases.delete(lid); persistLeases(); ctx.markDirty(); }
      },
      isLeased: (tabId) => tabToLease.has(tabId),
      getLeaseIdForTab: (tabId) => tabToLease.get(tabId) || '',
      getActiveCount: () => leases.size + reservedCount,
      getLeasedNormUrls: (normFn) => [...leases.values()].map((l) => normFn(l.chatUrl)).filter(Boolean)
    };
  }

  self.GautoLease = { createLeaseController, DIFFICULTY_MODE_IDS };
})();
