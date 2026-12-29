(() => {
  'use strict';

  const CAPTCHA_RECOVER_MAX_ATTEMPTS = 2;
  const CAPTCHA_RECOVER_WINDOW_MS = 600000;
  const CAPTCHA_RECOVER_COOLDOWN_MS = 15000;
  const STANDBY_HEAL_WAIT_MS = 300000;
  const STANDBY_HEAL_MAX_RETRIES = 2;
  const STANDBY_HEAL_HEALTHY_RESET_MS = 120000;
  const LEASED_HUB_HEAL_DWELL_MS = 20000;
  const LEASED_HUB_HEAL_COOLDOWN_MS = 30000;
  const LEASED_HUB_HEAL_MAX_ATTEMPTS = 3;
  const BOUNCE_COOLDOWN_MS = 120000;
  const SOFT_SYNC_GRACE_MS = 5000;
  const REDIRECT_BOUNCE_DWELL_MS = 3000;
  const FLAG_ESCALATE_MS = 15000;

  function normUrl(u) {
    return String(u || '').split('#')[0].split('?')[0].replace(/\/+$/, '');
  }

  function isCanonicalChatUrl(u, hubNorm) {
    const clean = normUrl(u);
    return Boolean(hubNorm && clean.startsWith(`${hubNorm}/`) && /^[0-9a-f]{16}$/i.test(clean.slice(hubNorm.length + 1)));
  }

  function chatIdOf(u) {
    const m = /\/app\/([a-zA-Z0-9_-]{4,})/.exec(String(u || ''));
    return m ? m[1] : '';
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

  function createChallengeHelper({ ctx, byTabId, ensureRec, markNavigating, resolveTabRole, getAuthState, isCaptchaHalt, isTabCaptchaConfirmed, setLastTabOpenTs }) {
    let captchaRecoverTimes = [];
    const leasedHubHeals = new Map();
    let lastFocusedChallengeTabId = 0;
    let standbyHealRetryCount = 0;
    let standbyHealWaitStartedAt = 0;
    let standbyHealExhausted = false;
    let standbyHealHealthySince = 0;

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

    function noteLeasedHub(tab, r, hubNorm, now) {
      const targetNorm = normUrl(r.intendedUrl);
      const isIdle = r.hasAppShell && !r.authRequired && !r.captchaChallenge && !r.isGenerating && !r.anyPendingCard && r.activeStreams.size === 0;
      if (isIdle && isCanonicalChatUrl(targetNorm, hubNorm)) {
        if (!r.hubLandedTs) r.hubLandedTs = now;
      } else {
        r.hubLandedTs = 0;
      }
    }

    function handleHubReport(tab, r, hubNorm, now, bouncedUrls) {
      const intNorm = normUrl(r.intendedUrl);
      if (normUrl(r.url) !== hubNorm) { r.hubLandedTs = 0; return; }
      if (ctx.getLeaseIdForTab(tab.id)) { noteLeasedHub(tab, r, hubNorm, now); return; }
      if (ctx.isLeased(tab.id) || !r.hasAppShell || !intNorm.startsWith(`${hubNorm}/`)) return;
      const awaitingHard = r.softSyncCount === 1 && (now - r.lastSyncTs) < (FLAG_ESCALATE_MS + REDIRECT_BOUNCE_DWELL_MS);
      if ((now - r.lastSyncTs) < SOFT_SYNC_GRACE_MS || awaitingHard) { r.hubLandedTs = 0; return; }
      if (!r.hubLandedTs) r.hubLandedTs = now;
      if ((now - r.hubLandedTs) >= REDIRECT_BOUNCE_DWELL_MS) {
        bouncedUrls.set(intNorm, now + BOUNCE_COOLDOWN_MS);
        ctx.emitEvent('tab_redirect_bounce_cooled', { intended_url: r.intendedUrl, landed_url: r.url });
        r.intendedUrl = r.url;
        r.hubLandedTs = 0;
      }
    }

    async function tryHealLeasedHubStrand(tab, r, hubNorm, now) {
      const leaseId = ctx.getLeaseIdForTab(tab.id);
      if (!leaseId) return false;
      const curNorm = normUrl(tab.url || r.url);
      const targetNorm = normUrl(r.intendedUrl);
      if (curNorm !== hubNorm) {
        r.hubLandedTs = 0;
        if (targetNorm && curNorm === targetNorm) leasedHubHeals.delete(`${tab.id}:${targetNorm}`);
        return false;
      }
      if (!r.hasAppShell || r.authRequired || r.captchaChallenge || isCaptchaUrl(tab.url || r.url)) return false;
      if (!isCanonicalChatUrl(targetNorm, hubNorm)) return false;
      if (r.isGenerating || r.anyPendingCard || r.activeStreams.size > 0) {
        r.hubLandedTs = 0;
        return false;
      }
      if (!r.hubLandedTs) r.hubLandedTs = now;
      const dwellMs = now - r.hubLandedTs;
      if (dwellMs < LEASED_HUB_HEAL_DWELL_MS) return false;
      const key = `${tab.id}:${targetNorm}`;
      const st = leasedHubHeals.get(key) || { attempts: 0, lastHealTs: 0, exhausted: false };
      if (st.attempts >= LEASED_HUB_HEAL_MAX_ATTEMPTS) {
        if (!st.exhausted) {
          st.exhausted = true;
          leasedHubHeals.set(key, st);
          ctx.emitDiag('leased_hub_strand_heal_exhausted', 'warn', {
            tab_id: tab.id, lease_id: leaseId, chat_id: chatIdOf(targetNorm),
            url: r.url, intended_url: targetNorm, dwell_ms: dwellMs,
            attempts: st.attempts, max_attempts: LEASED_HUB_HEAL_MAX_ATTEMPTS
          });
        }
        return false;
      }
      if (st.lastHealTs > 0 && (now - st.lastHealTs) < LEASED_HUB_HEAL_COOLDOWN_MS) return false;
      st.attempts += 1;
      st.lastHealTs = now;
      leasedHubHeals.set(key, st);
      const landedUrl = r.url;
      markNavigating(tab.id, targetNorm);
      await chrome.tabs.update(tab.id, { url: targetNorm }).catch(() => {});
      ctx.emitDiag('leased_hub_strand_healed', 'warn', {
        tab_id: tab.id, lease_id: leaseId, chat_id: chatIdOf(targetNorm),
        url: landedUrl, intended_url: targetNorm, dwell_ms: dwellMs,
        attempt: st.attempts, max_attempts: LEASED_HUB_HEAL_MAX_ATTEMPTS
      });
      ctx.markDirty();
      return true;
    }

    return {
      tryRecoverCaptchaTabs,
      tickStandbyCaptchaHeal,
      noteHealthyIfClear,
      getStandbyHealState,
      noteLeasedHub,
      handleHubReport,
      tryHealLeasedHubStrand,
      focusChallengeTab,
      maybeAutoResumeGuard,
      resetFocus: () => { lastFocusedChallengeTabId = 0; }
    };
  }

  self.GautoPoolChallenge = {
    STANDBY_HEAL_WAIT_MS,
    STANDBY_HEAL_MAX_RETRIES,
    STANDBY_HEAL_HEALTHY_RESET_MS,
    normUrl, chatIdOf, isCaptchaUrl, isAuthUrl, isWatchableUrl, isCanonicalChatUrl, createChallengeHelper
  };
})();
