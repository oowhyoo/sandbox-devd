(() => {
  'use strict';

  const CAPTCHA_RECOVER_MAX_ATTEMPTS = 2;
  const CAPTCHA_RECOVER_WINDOW_MS = 600000;
  const CAPTCHA_RECOVER_COOLDOWN_MS = 15000;
  const STANDBY_HEAL_WAIT_MS = 300000;
  const STANDBY_HEAL_MAX_RETRIES = 2;
  const STANDBY_HEAL_HEALTHY_RESET_MS = 120000;

  function normUrl(u) {
    return String(u || '').split('#')[0].split('?')[0].replace(/\/+$/, '');
  }

  function chatIdOf(u) {
    const raw = String(u || '');
    const m = /\/app\/([a-zA-Z0-9_-]{4,})/.exec(raw);
    if (m) return m[1];
    try {
      const cont = new URL(raw).searchParams.get('continue');
      if (cont) {
        const cm = /\/app\/([a-zA-Z0-9_-]{4,})/.exec(cont);
        if (cm) return cm[1];
      }
    } catch (_) {}
    try {
      const dm = /\/app\/([a-zA-Z0-9_-]{4,})/.exec(decodeURIComponent(raw));
      if (dm) return dm[1];
    } catch (_) {}
    return '';
  }

  function isCaptchaUrl(u) {
    return /\/sorry\b|recaptcha/i.test(String(u || ''));
  }

  function isAuthUrl(u) {
    return String(u || '').includes('accounts.google.com');
  }

  function isWatchableUrl(u, origin) {
    if (!u || u.startsWith('devtools://') || u.startsWith('chrome-extension://')) return false;
    return u.startsWith(origin) || isAuthUrl(u) || isCaptchaUrl(u) || u === 'about:blank';
  }

  function getCaptchaGraceMs(ctx) {
    const raw = ctx.getCaptchaGraceMs ? ctx.getCaptchaGraceMs() : 20000;
    return Number.isFinite(Number(raw)) ? Math.max(0, Number(raw)) : 20000;
  }

  function syncTabCaptchaState(r, url, challenged, now) {
    const active = Boolean(challenged) || isCaptchaUrl(url);
    r.captchaChallenge = active;
    r.captchaFirstSeenAt = active ? (r.captchaFirstSeenAt || now) : 0;
    return active;
  }

  function isTabCaptchaConfirmedForCtx(ctx, r, url, now = Date.now()) {
    if (!r || !(r.captchaChallenge || isCaptchaUrl(url || r.url))) return false;
    const graceMs = getCaptchaGraceMs(ctx);
    if (graceMs <= 0) return true;
    r.captchaFirstSeenAt = r.captchaFirstSeenAt || now;
    return (now - r.captchaFirstSeenAt) >= graceMs;
  }

  function computeStateLabel(ctx, tab, r, now, isStaleFlag) {
    const u = tab?.url || r.url;
    if (r.captchaChallenge || isCaptchaUrl(u)) return isTabCaptchaConfirmedForCtx(ctx, r, u, now) ? 'CAPTCHA_HALT' : 'CAPTCHA_PENDING';
    if (r.authRequired || isAuthUrl(r.url)) return ctx.getMode() === 'login' ? 'SIGNING_IN' : 'AUTH_REQUIRED';
    if (ctx.getMode() === 'login') return r.hasAppShell ? 'LOGIN_READY' : 'SIGNING_IN';
    if (r.anyPendingCard || r.domState === 'WAITING_APPROVAL') return (now - r.lastClickTs) < 25000 ? 'WAITING_CARD_COMMIT' : 'WAITING_APPROVAL';
    if (r.sidebarPrio >= 2 && (now - r.lastClickTs) >= 25000) return isStaleFlag(r) ? 'STALE_FLAG' : 'WAITING_APPROVAL';
    if (r.reloadBudgetExhausted) return 'RELOAD_BUDGET_PAUSED';
    if (!r.isGenerating) return 'WATCHING';
    const idleSec = Math.max(0, Math.round((now - r.lastMutTs) / 1000));
    return r.activeStreams.size > 0 ? `STREAMING (${idleSec}s)` : `REMOTE_THINKING (idle ${idleSec}s/120s)`;
  }

  function collectMountedUrls(activeNonLeased, ensureRec, origin) {
    const mounted = new Set();
    for (const t of activeNonLeased) {
      const tabUrl = t.url || t.pendingUrl || '';
      const r = ensureRec(t.id, tabUrl);
      if (!r.authRequired) {
        mounted.add(normUrl(t.url));
        mounted.add(normUrl(t.pendingUrl));
        mounted.add(normUrl(r.url));
        mounted.add(normUrl(r.intendedUrl));
        const cid = chatIdOf(t.url) || chatIdOf(t.pendingUrl) || chatIdOf(r.url) || chatIdOf(r.intendedUrl);
        if (cid) mounted.add(`${origin}/app/${cid}`);
      }
    }
    return mounted;
  }

  function createChallengeHelper({ ctx, byTabId, ensureRec, resolveTabRole, getAuthState, isCaptchaHalt, isTabCaptchaConfirmed, setLastTabOpenTs, markNavigating }) {
    let captchaRecoverTimes = [];
    let lastFocusedChallengeTabId = 0;
    let standbyHealRetryCount = 0;
    let standbyHealWaitStartedAt = 0;
    let standbyHealExhausted = false;
    let standbyHealHealthySince = 0;
    let checkingHealCount = 0;
    let lastCheckingHealTs = 0;

    function resolveHealWaitMs() {
      const raw = ctx.getCaptchaHealWaitMs ? ctx.getCaptchaHealWaitMs() : STANDBY_HEAL_WAIT_MS;
      return Number.isFinite(Number(raw)) ? Math.max(0, Number(raw)) : STANDBY_HEAL_WAIT_MS;
    }

    function resolveHealMaxRetries() {
      const raw = ctx.getCaptchaHealMaxRetries ? ctx.getCaptchaHealMaxRetries() : STANDBY_HEAL_MAX_RETRIES;
      return Number.isFinite(Number(raw)) ? Math.max(0, Math.floor(Number(raw))) : STANDBY_HEAL_MAX_RETRIES;
    }

    function resolveHealHealthyResetMs() {
      const raw = ctx.getCaptchaHealHealthyResetMs ? ctx.getCaptchaHealHealthyResetMs() : STANDBY_HEAL_HEALTHY_RESET_MS;
      return Number.isFinite(Number(raw)) ? Math.max(0, Number(raw)) : STANDBY_HEAL_HEALTHY_RESET_MS;
    }

    async function tryRecoverCaptchaTabs(managed, origin, now) {
      const capTabs = managed.filter((t) => {
        const r = ensureRec(t.id, t.url, t.title);
        return isTabCaptchaConfirmed ? isTabCaptchaConfirmed(r, t.url || '', now) : (isCaptchaUrl(t.url || '') || r.captchaChallenge);
      });
      if (capTabs.length === 0) return false;
      if (capTabs.some((t) => ctx.isLeased(t.id))) return false;
      captchaRecoverTimes = captchaRecoverTimes.filter((ts) => (now - ts) < CAPTCHA_RECOVER_WINDOW_MS);
      const lastAttempt = captchaRecoverTimes[captchaRecoverTimes.length - 1] || 0;
      if (captchaRecoverTimes.length >= CAPTCHA_RECOVER_MAX_ATTEMPTS || (lastAttempt > 0 && (now - lastAttempt) < CAPTCHA_RECOVER_COOLDOWN_MS)) {
        return false;
      }
      captchaRecoverTimes.push(now);
      const attempt = captchaRecoverTimes.length;
      const hubUrl = origin + '/app';
      let reopenedAny = false;
      for (const t of capTabs) {
        const r = ensureRec(t.id, t.url, t.title), role = resolveTabRole(t.id), rawInt = r.intendedUrl || '';
        const reopenUrl = (role === 'PASSIVE' && rawInt.startsWith(origin) && !isCaptchaUrl(rawInt) && !isAuthUrl(rawInt)) ? rawInt : hubUrl;
        const created = await chrome.tabs.create({ url: reopenUrl, pinned: false, active: false }).catch(() => null);
        if (!created?.id) continue;
        ensureRec(created.id, reopenUrl);
        await chrome.tabs.remove(t.id).catch(() => {});
        byTabId.delete(t.id);
        reopenedAny = true;
        ctx.emitEvent('captcha_tab_reopened', { url: t.url || r.url, reopen_url: reopenUrl, role, attempt, max_attempts: CAPTCHA_RECOVER_MAX_ATTEMPTS });
      }
      if (reopenedAny) { setLastTabOpenTs(now); ctx.markDirty(); }
      return reopenedAny;
    }

    async function focusChallengeTab(managed, now = Date.now()) {
      const captchaHalt = isCaptchaHalt();
      const target = captchaHalt
        ? managed.find((t) => {
            const r = ensureRec(t.id, t.url);
            return isTabCaptchaConfirmed ? isTabCaptchaConfirmed(r, t.url || '', now) : (isCaptchaUrl(t.url || '') || r.captchaChallenge);
          })
        : (managed.find((t) => isAuthUrl(t.url || '')) || managed.find((t) => ensureRec(t.id, t.url).authRequired));
      if (!target?.id) { lastFocusedChallengeTabId = 0; return; }
      if (!target.active) {
        await chrome.tabs.update(target.id, { active: true }).catch(() => {});
        target.active = true;
        if (lastFocusedChallengeTabId !== target.id) {
          lastFocusedChallengeTabId = target.id;
          ctx.emitEvent('challenge_tab_focused', { tab_id: target.id, url: target.url || '', reason: captchaHalt ? 'captcha_challenge' : 'auth_required' });
        }
      }
    }

    async function maybeAutoResumeGuard(managed) {
      if (ctx.getMode() !== 'standby' || isCaptchaHalt() || getAuthState() !== 'OK') return;
      const stopReason = ctx.getStopReason ? String(ctx.getStopReason() || '') : '';
      if (stopReason !== 'captcha_challenge' && stopReason !== 'auth_required') return;
      if (managed.some((t) => isCaptchaUrl(t.url || '') || ensureRec(t.id, t.url).captchaChallenge)) return;
      if (ctx.requestAutoResume && await ctx.requestAutoResume(stopReason)) {
        ctx.emitEvent('challenge_auto_resumed', { prev_reason: stopReason });
      }
    }

    async function tickStandbyCaptchaHeal(managed, origin, now) {
      if (ctx.getMode() !== 'standby') return false;
      const stopReason = ctx.getStopReason ? String(ctx.getStopReason() || '') : '';
      if (stopReason !== 'captcha_challenge') return false;
      const capTabs = managed.filter((t) => {
        const r = ensureRec(t.id, t.url, t.title);
        return isCaptchaUrl(t.url || '') || r.captchaChallenge;
      });
      if (capTabs.length === 0) return false;
      standbyHealHealthySince = 0;
      const waitMs = resolveHealWaitMs();
      const maxRetries = resolveHealMaxRetries();
      if (standbyHealRetryCount >= maxRetries) {
        if (!standbyHealExhausted) {
          standbyHealExhausted = true;
          ctx.emitEvent('captcha_standby_heal_exhausted', {
            retries: standbyHealRetryCount,
            max_retries: maxRetries,
            tab_ids: capTabs.map((t) => t.id)
          });
        }
        return false;
      }
      if (standbyHealWaitStartedAt === 0) {
        standbyHealWaitStartedAt = now;
        ctx.emitEvent('captcha_standby_heal_armed', {
          wait_ms: waitMs,
          next_attempt: standbyHealRetryCount + 1,
          max_retries: maxRetries
        });
        return false;
      }
      if ((now - standbyHealWaitStartedAt) < waitMs) return false;
      const hubUrl = origin + '/app';
      let replacedAny = false;
      for (const t of capTabs) {
        const r = ensureRec(t.id, t.url, t.title);
        const created = await chrome.tabs.create({ url: hubUrl, pinned: false, active: false }).catch(() => null);
        if (!created?.id) continue;
        ensureRec(created.id, hubUrl);
        const releasedLeaseId = ctx.releaseTabLease ? (ctx.releaseTabLease(t.id) || null) : null;
        await chrome.tabs.remove(t.id).catch(() => {});
        byTabId.delete(t.id);
        replacedAny = true;
        ctx.emitEvent('captcha_standby_tab_replaced', {
          old_tab_id: t.id,
          new_tab_id: created.id,
          url: t.url || r.url,
          reopen_url: hubUrl,
          attempt: standbyHealRetryCount + 1,
          max_attempts: maxRetries,
          released_lease_id: releasedLeaseId
        });
      }
      if (replacedAny) {
        standbyHealRetryCount += 1;
        standbyHealWaitStartedAt = 0;
        setLastTabOpenTs(now);
        ctx.markDirty();
      }
      return replacedAny;
    }

    function noteHealthyIfClear(managed, now) {
      const hasCap = isCaptchaHalt() || managed.some((t) => isCaptchaUrl(t.url || '') || ensureRec(t.id, t.url).captchaChallenge);
      if (getAuthState() !== 'OK' || hasCap) {
        standbyHealHealthySince = 0;
        return false;
      }
      if (standbyHealRetryCount === 0 && !standbyHealExhausted && standbyHealWaitStartedAt === 0) {
        standbyHealHealthySince = 0;
        return false;
      }
      if (standbyHealHealthySince === 0) standbyHealHealthySince = now;
      if ((now - standbyHealHealthySince) >= resolveHealHealthyResetMs()) {
        const prevRetries = standbyHealRetryCount;
        standbyHealRetryCount = 0;
        standbyHealExhausted = false;
        standbyHealWaitStartedAt = 0;
        standbyHealHealthySince = 0;
        ctx.emitEvent('captcha_standby_heal_reset', { prev_retries: prevRetries });
        return true;
      }
      return false;
    }

    function getStandbyHealState() {
      return {
        retryCount: standbyHealRetryCount,
        maxRetries: resolveHealMaxRetries(),
        waitStartedAt: standbyHealWaitStartedAt,
        exhausted: standbyHealExhausted,
        healthySince: standbyHealHealthySince
      };
    }

    function resetCheckingStall() {
      checkingHealCount = 0;
      lastCheckingHealTs = 0;
    }

    async function maybeHealCheckingStall(nonLeased, hubUrl, now) {
      if (!Array.isArray(nonLeased) || nonLeased.length === 0) return false;
      const cooldown = checkingHealCount >= 3 ? 300000 : 45000;
      if (lastCheckingHealTs > 0 && (now - lastCheckingHealTs) < cooldown) return false;
      const stuck = nonLeased.filter((t) => {
        const r = ensureRec(t.id, t.url, t.title);
        const u = t.url || r.url || '';
        if (r.hasAppShell || r.authRequired || r.captchaChallenge || isAuthUrl(u) || isCaptchaUrl(u)) return false;
        const baseTs = r.navTs || r.attachedTs || 0;
        return baseTs > 0 && (now - baseTs) >= 45000;
      });
      if (stuck.length === 0) return false;
      const target = stuck[0];
      const rec = ensureRec(target.id, target.url, target.title);
      const navUrl = target.url || rec.url || hubUrl;
      checkingHealCount += 1;
      lastCheckingHealTs = now;
      if (checkingHealCount <= 2) {
        if (markNavigating) markNavigating(target.id, navUrl);
        await chrome.tabs.reload(target.id).catch(() => {});
        ctx.emitEvent('checking_stall_reloaded', { url: navUrl, attempt: checkingHealCount, action: 'reload' });
        ctx.markDirty();
        return true;
      }
      const created = await chrome.tabs.create({ url: hubUrl, active: false, pinned: false }).catch(() => null);
      if (created?.id) {
        setLastTabOpenTs(now);
        ensureRec(created.id, hubUrl);
        await chrome.tabs.remove(target.id).catch(() => {});
        byTabId.delete(target.id);
        ctx.emitEvent('checking_stall_reloaded', { url: hubUrl, attempt: checkingHealCount, action: 'reopen' });
        ctx.markDirty();
        return true;
      }
      return false;
    }

    return {
      tryRecoverCaptchaTabs,
      tickStandbyCaptchaHeal,
      noteHealthyIfClear,
      getStandbyHealState,
      focusChallengeTab,
      maybeAutoResumeGuard,
      maybeHealCheckingStall,
      resetCheckingStall,
      resetFocus: () => { lastFocusedChallengeTabId = 0; }
    };
  }

  self.GautoPoolChallenge = {
    STANDBY_HEAL_WAIT_MS,
    STANDBY_HEAL_MAX_RETRIES,
    STANDBY_HEAL_HEALTHY_RESET_MS,
    normUrl, chatIdOf, isCaptchaUrl, isAuthUrl, isWatchableUrl,
    syncTabCaptchaState, isTabCaptchaConfirmedForCtx, computeStateLabel, collectMountedUrls,
    createChallengeHelper
  };
})();
