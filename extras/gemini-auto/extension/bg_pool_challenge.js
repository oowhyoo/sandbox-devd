(() => {
  'use strict';

  const CAPTCHA_RECOVER_MAX_ATTEMPTS = 2;
  const CAPTCHA_RECOVER_WINDOW_MS = 600000;
  const CAPTCHA_RECOVER_COOLDOWN_MS = 15000;

  function normUrl(u) {
    return String(u || '').split('#')[0].split('?')[0].replace(/\/+$/, '');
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

  function createChallengeHelper({ ctx, byTabId, ensureRec, resolveTabRole, getAuthState, isCaptchaHalt, isTabCaptchaConfirmed, setLastTabOpenTs }) {
    let captchaRecoverTimes = [];
    let lastFocusedChallengeTabId = 0;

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

    return {
      tryRecoverCaptchaTabs,
      focusChallengeTab,
      maybeAutoResumeGuard,
      resetFocus: () => { lastFocusedChallengeTabId = 0; }
    };
  }

  self.GautoPoolChallenge = { normUrl, chatIdOf, isCaptchaUrl, isAuthUrl, isWatchableUrl, createChallengeHelper };
})();
