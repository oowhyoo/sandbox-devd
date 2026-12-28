(() => {
  'use strict';

  const STORAGE_KEY = 'gautoWarmPoolV1';
  const MAX_WORKER_LEASES = 5;
  const WARM_MAX_AGE_MS = 30 * 60 * 1000;
  const WARM_HYDRATE_TIMEOUT_MS = 45000;
  const WARM_REPLENISH_COOLDOWN_MS = 5000;
  const WARM_PROBE_INTERVAL_MS = 2000;
  const WARM_INJECT_GRACE_MS = 3000;
  const WARM_QUOTA_MAX_PCT = 80;
  const WARM_RECONCILE_STUCK_MS = 15000;

  function isQuotaRoutable(usage) {
    if (!usage || typeof usage !== 'object') return true;
    const pct = usage.current_pct;
    if (pct === null || pct === undefined || pct === '') return true;
    const num = Number(pct);
    if (!Number.isFinite(num)) return true;
    return num < WARM_QUOTA_MAX_PCT;
  }

  function normUrl(raw) {
    try {
      const u = new URL(raw);
      return `${u.origin}${u.pathname.replace(/\/+$/, '')}`;
    } catch (_) {
      return String(raw || '').split('#')[0].split('?')[0].replace(/\/+$/, '');
    }
  }

  function isCaptchaUrl(raw) {
    return /\/sorry\b|recaptcha/i.test(String(raw || ''));
  }

  function isAuthOrCaptchaUrl(raw) {
    try {
      const u = new URL(raw);
      return u.hostname === 'accounts.google.com' || isCaptchaUrl(raw);
    } catch (_) {
      return isCaptchaUrl(raw);
    }
  }

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code);
    err.httpStatus = httpStatus;
    err.code = code;
    return err;
  }

  function createWarmController(ctx) {
    let slot = null;
    let reconciling = false;
    let reconcilingSince = 0;
    let lastSpawnTs = 0;
    let replenishTimer = null;
    const stats = {
      hits: 0,
      misses: 0,
      replenishes: 0,
      recycles: 0,
      lastRecycleReason: null,
      lastHitAt: 0,
      lastMissAt: 0
    };

    function hubUrl() {
      return `${ctx.getAppOrigin()}/app`;
    }

    function isHubAppUrl(raw) {
      return normUrl(raw) === normUrl(hubUrl());
    }

    async function persist() {
      if (!chrome?.storage?.session) return;
      const savedSlot = slot
        ? { tabId: slot.tabId, url: slot.url, createdAt: slot.createdAt, readyAt: slot.readyAt, ready: Boolean(slot.ready) }
        : null;
      await chrome.storage.session.set({ [STORAGE_KEY]: { slot: savedSlot, stats: { ...stats } } }).catch(() => {});
    }

    async function rehydrate() {
      if (!chrome?.storage?.session) return;
      try {
        const res = await chrome.storage.session.get([STORAGE_KEY]);
        const saved = res && res[STORAGE_KEY];
        if (!saved || typeof saved !== 'object') return;
        if (saved.stats && typeof saved.stats === 'object') {
          stats.hits = Number(saved.stats.hits) || 0;
          stats.misses = Number(saved.stats.misses) || 0;
          stats.replenishes = Number(saved.stats.replenishes) || 0;
          stats.recycles = Number(saved.stats.recycles) || 0;
          stats.lastRecycleReason = saved.stats.lastRecycleReason || null;
          stats.lastHitAt = Number(saved.stats.lastHitAt) || 0;
          stats.lastMissAt = Number(saved.stats.lastMissAt) || 0;
        }
        const cand = saved.slot;
        if (cand && cand.tabId) {
          const liveTabs = await chrome.tabs.query({}).catch(() => []);
          const live = liveTabs.find((t) => t.id === cand.tabId);
          const hubId = ctx.getHubTabId ? ctx.getHubTabId() : 0;
          if (live && !live.pinned && live.id !== hubId && !ctx.isLeased(live.id) && isHubAppUrl(live.url || '')) {
            slot = {
              tabId: live.id,
              url: live.url || cand.url || hubUrl(),
              createdAt: Number(cand.createdAt) || Date.now(),
              readyAt: Number(cand.readyAt) || 0,
              ready: Boolean(cand.ready),
              probing: false,
              lastProbeTs: 0
            };
          } else {
            slot = null;
          }
        }
        await persist();
      } catch (_) {}
    }

    async function recycleSlot(reason) {
      if (!slot) return;
      const prev = slot;
      slot = null;
      lastSpawnTs = Date.now();
      stats.recycles += 1;
      stats.lastRecycleReason = reason;
      const hubId = ctx.getHubTabId ? ctx.getHubTabId() : 0;
      const canClose = prev.tabId && prev.tabId !== hubId && !ctx.isLeased(prev.tabId);
      const ageSec = Math.max(0, Math.round((Date.now() - prev.createdAt) / 1000));
      if (ctx.tabTelemetry) {
        ctx.tabTelemetry.noteClosed(prev.tabId, {
          eventKind: 'warm_tab_recycled', closeReason: 'warm_recycled', role: 'WARM', origin: 'warm_pool',
          idleSec: ageSec, extraFields: { reason, was_ready: Boolean(prev.ready) }
        });
      } else {
        ctx.emitEvent('warm_tab_recycled', {
          tab_id: prev.tabId, role: 'WARM', origin: 'warm_pool', reason,
          was_ready: Boolean(prev.ready), age_s: ageSec, idle_s: ageSec, had_chat: false, close_reason: 'warm_recycled'
        });
      }
      if (canClose) {
        const live = await chrome.tabs.get(prev.tabId).catch(() => null);
        if (live && !live.pinned) {
          await chrome.tabs.remove(prev.tabId).catch(() => {});
        }
      }
      await persist();
      ctx.markDirty();
    }

    function isSlotHealthyForClaim(now) {
      if (!slot || !slot.tabId) return { ok: false, recycleReason: '' };
      if (!slot.ready) {
        if ((now - slot.createdAt) >= WARM_HYDRATE_TIMEOUT_MS) {
          return { ok: false, recycleReason: 'hydrate_timeout' };
        }
        return { ok: false, recycleReason: '' };
      }
      const hubId = ctx.getHubTabId ? ctx.getHubTabId() : 0;
      if (slot.tabId === hubId || ctx.isLeased(slot.tabId)) return { ok: false, disown: true };
      const poolRec = ctx.getPoolRec ? ctx.getPoolRec(slot.tabId) : null;
      if (poolRec?.captchaChallenge) {
        const confirmed = ctx.isTabCaptchaConfirmed ? ctx.isTabCaptchaConfirmed(slot.tabId, now) : true;
        return { ok: false, recycleReason: confirmed ? 'captcha' : '' };
      }
      if (poolRec?.authRequired) return { ok: false, recycleReason: 'auth_broken' };
      if ((now - slot.createdAt) >= WARM_MAX_AGE_MS) return { ok: false, recycleReason: 'stale_ttl' };
      return { ok: true, recycleReason: '' };
    }

    function claimTab() {
      const now = Date.now();
      const check = isSlotHealthyForClaim(now);
      if (!check.ok) {
        if (check.disown) {
          slot = null;
          persist();
        } else if (check.recycleReason) {
          recycleSlot(check.recycleReason).catch(() => {});
        }
        stats.misses += 1;
        stats.lastMissAt = now;
        persist();
        return null;
      }
      const claimed = {
        tabId: slot.tabId,
        url: slot.url,
        createdAt: slot.createdAt,
        readyAt: slot.readyAt
      };
      slot = null;
      stats.hits += 1;
      stats.lastHitAt = now;
      ctx.emitEvent('warm_tab_claimed', {
        tab_id: claimed.tabId,
        age_s: Math.max(0, Math.round((now - claimed.createdAt) / 1000))
      });
      persist();
      ctx.markDirty();
      return claimed;
    }

    function clearReplenishTimer() {
      if (replenishTimer) { clearTimeout(replenishTimer); replenishTimer = null; }
    }

    function scheduleReplenish(delayMs = 250) {
      clearReplenishTimer();
      if (ctx.isCaptchaHalt() || ctx.getAuthState() === 'AUTH_REQUIRED') return;
      replenishTimer = setTimeout(() => {
        replenishTimer = null;
        reconcile().catch(() => {});
      }, Math.max(0, delayMs));
    }

    function onTabRemoved(tabId) {
      if (!slot || slot.tabId !== tabId) return;
      slot = null;
      persist();
      ctx.markDirty();
    }

    function onTabUrlChanged(tabId, url) {
      if (!slot || slot.tabId !== tabId || !url) return;
      if (!isHubAppUrl(url)) {
        if (isCaptchaUrl(url) && ctx.isTabCaptchaConfirmed && !ctx.isTabCaptchaConfirmed(tabId, Date.now())) {
          return;
        }
        const reason = isAuthOrCaptchaUrl(url) ? 'auth_or_captcha_redirect' : 'url_drift';
        recycleSlot(reason).catch(() => {});
      }
    }

    async function probeSlotReady(now) {
      if (!slot || slot.ready || slot.probing) return;
      if ((now - slot.lastProbeTs) < WARM_PROBE_INTERVAL_MS) return;
      const tabId = slot.tabId;
      slot.probing = true;
      slot.lastProbeTs = now;
      const probeTimeoutMs = 1200;
      let probeTimer = null;
      try {
        const res = await Promise.race([
          chrome.tabs.sendMessage(tabId, {
            type: 'LEASE_WAIT_COMPOSER',
            requireTaskToggle: true,
            timeoutMs: probeTimeoutMs
          }),
          new Promise((_, reject) => {
            probeTimer = setTimeout(() => reject(new Error('warm_probe_timeout')), probeTimeoutMs + 2000);
          })
        ]);
        if (slot && slot.tabId === tabId && res?.ok) {
          slot.ready = true;
          slot.readyAt = Date.now();
          ctx.emitEvent('warm_tab_ready', {
            tab_id: tabId,
            hydrate_ms: Math.max(0, slot.readyAt - slot.createdAt)
          });
          await persist();
          ctx.markDirty();
        }
      } catch (_) {
        if (slot && slot.tabId === tabId && (Date.now() - slot.createdAt) >= WARM_INJECT_GRACE_MS) {
          await ctx.ensureTabInjected(tabId);
        }
      } finally {
        if (probeTimer) clearTimeout(probeTimer);
        if (slot && slot.tabId === tabId) slot.probing = false;
      }
    }

    async function reconcileExistingSlot(now) {
      const live = await chrome.tabs.get(slot.tabId).catch(() => null);
      if (!live) {
        slot = null;
        await persist();
        ctx.markDirty();
        return;
      }
      const hubId = ctx.getHubTabId ? ctx.getHubTabId() : 0;
      if (live.pinned || live.id === hubId || ctx.isLeased(live.id)) {
        slot = null;
        await persist();
        ctx.markDirty();
        return;
      }
      const poolRec = ctx.getPoolRec ? ctx.getPoolRec(live.id) : null;
      if (poolRec?.captchaChallenge || (live.url && isCaptchaUrl(live.url))) {
        const confirmed = ctx.isTabCaptchaConfirmed ? ctx.isTabCaptchaConfirmed(live.id, now) : true;
        if (confirmed) await recycleSlot('captcha');
        return;
      }
      if (poolRec?.authRequired) { await recycleSlot('auth_broken'); return; }
      if (live.url && !isHubAppUrl(live.url)) {
        await recycleSlot(isAuthOrCaptchaUrl(live.url) ? 'auth_or_captcha_redirect' : 'url_drift');
        return;
      }
      if ((now - slot.createdAt) >= WARM_MAX_AGE_MS) { await recycleSlot('stale_ttl'); return; }
      if (!slot.ready && (now - slot.createdAt) >= WARM_HYDRATE_TIMEOUT_MS) {
        await recycleSlot('hydrate_timeout');
        return;
      }
      if (!slot.ready) await probeSlotReady(now);
    }

    async function reconcile() {
      const entryNow = Date.now();
      if (reconciling) {
        if (reconcilingSince && (entryNow - reconcilingSince) > WARM_RECONCILE_STUCK_MS) {
          reconciling = false;
          reconcilingSince = 0;
        } else {
          return;
        }
      }
      reconciling = true;
      reconcilingSince = entryNow;
      try {
        const now = Date.now();
        const mode = ctx.getMode();
        const auth = ctx.getAuthState();
        const captcha = ctx.isCaptchaHalt();
        const eligible = mode === 'guard' && auth === 'OK' && !captcha;
        if (!eligible) {
          clearReplenishTimer();
          if (slot) {
            const reason = mode !== 'guard'
              ? 'standby'
              : (captcha ? 'captcha_halt' : 'auth_required');
            await recycleSlot(reason);
          }
          return;
        }
        const quotaOk = isQuotaRoutable(ctx.getCachedUsage ? ctx.getCachedUsage() : null);
        if (!quotaOk) {
          if (slot) await recycleSlot('quota_hot');
          return;
        }
        if (slot) await reconcileExistingSlot(now);
        const canSpawn = !slot
          && quotaOk
          && ctx.getActiveLeaseCount() < MAX_WORKER_LEASES
          && (now - lastSpawnTs) >= WARM_REPLENISH_COOLDOWN_MS;
        if (canSpawn) {
          const targetUrl = hubUrl();
          lastSpawnTs = now;
          const tab = await chrome.tabs.create({ url: targetUrl, active: false, pinned: false }).catch(() => null);
          if (tab?.id) {
            chrome.tabs.update(tab.id, { autoDiscardable: false }).catch(() => {});
            slot = {
              tabId: tab.id,
              url: targetUrl,
              createdAt: now,
              readyAt: 0,
              ready: false,
              probing: false,
              lastProbeTs: 0
            };
            stats.replenishes += 1;
            if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tab.id, { eventKind: 'warm_tab_created', role: 'WARM', origin: 'warm_pool', url: targetUrl, extraFields: { url: targetUrl } });
            else ctx.emitEvent('warm_tab_created', { tab_id: tab.id, role: 'WARM', origin: 'warm_pool', url_kind: 'hub', url: targetUrl });
            await persist();
            ctx.markDirty();
          }
        }
      } finally {
        if (reconcilingSince === entryNow) {
          reconciling = false;
          reconcilingSince = 0;
        }
      }
    }

    function getStatus() {
      const now = Date.now();
      const quotaOk = isQuotaRoutable(ctx.getCachedUsage ? ctx.getCachedUsage() : null);
      const pausedReason = ctx.isCaptchaHalt()
        ? 'captcha_challenge'
        : (ctx.getAuthState() === 'AUTH_REQUIRED' ? 'auth_required' : null);
      return {
        target: 1,
        tab_id: slot ? slot.tabId : null,
        ready: Boolean(slot && slot.ready),
        age_s: slot ? Math.max(0, Math.round((now - slot.createdAt) / 1000)) : null,
        ready_age_s: (slot && slot.ready && slot.readyAt) ? Math.max(0, Math.round((now - slot.readyAt) / 1000)) : null,
        quota_routable: quotaOk,
        quota_gate_pct: WARM_QUOTA_MAX_PCT,
        paused_reason: pausedReason,
        hits: stats.hits,
        misses: stats.misses,
        replenishes: stats.replenishes,
        recycles: stats.recycles,
        last_recycle_reason: stats.lastRecycleReason
      };
    }

    async function handleRpc(action, payload = {}) {
      if (action === 'warm_status') {
        return { httpStatus: 200, data: { ok: true, warm_pool: getStatus() } };
      }
      if (action === 'replenish_warm') {
        if (ctx.isCaptchaHalt()) throw makeRpcError(429, 'ERR_CAPTCHA_CHALLENGE', 'captcha challenge active');
        if (ctx.getAuthState() === 'AUTH_REQUIRED') throw makeRpcError(401, 'ERR_AUTH_REQUIRED', 'Google session signed out');
        if (payload?.force && slot) await recycleSlot('manual_replenish');
        lastSpawnTs = 0;
        await reconcile();
        return { httpStatus: 200, data: { ok: true, warm_pool: getStatus() } };
      }
      throw makeRpcError(404, 'ERR_UNKNOWN_WARM_ACTION', `unknown warm action: ${action}`);
    }

    return {
      isWarmTab: (tabId) => Boolean(slot && tabId && slot.tabId === tabId),
      claimTab,
      scheduleReplenish,
      onTabRemoved,
      onTabUrlChanged,
      rehydrate,
      reconcile,
      getStatus,
      handleRpc
    };
  }

  self.GautoWarm = { createWarmController };
})();
