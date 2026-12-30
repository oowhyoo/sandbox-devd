(() => {
  'use strict';

  const NON_TASK_GRACE_MS = 15000;
  const BOUNCE_COOLDOWN_MS = 120000;
  const SOFT_SYNC_GRACE_MS = 5000;
  const REDIRECT_BOUNCE_DWELL_MS = 3000;
  const FLAG_ESCALATE_MS = 15000;
  const MAX_STALE_SOFT_SYNCS = 3;
  const STALE_SOFT_SYNC_BACKOFF_MS = 300000;
  const NEW_CHAT_PROBE_MS = 180000;
  const HOT_PIN_MS = 600000;
  const PASSIVE_IDLE_CLOSE_MS = 180000;
  const REMOTE_STALL_MS = 120000;
  const DEAD_STREAM_MS = 15000;
  const SIDEBAR_CARRIER_STALE_MS = 15000;
  const SIDEBAR_SIGNAL_COOLDOWN_MS = 3000;
  const MAX_RELOADS_PER_HOUR = 6;
  const KNOWN_SIDEBAR_ICONS = new Set([
    'flag', 'progress_activity', 'keep', 'keep_off', 'push_pin', 'push_pin_off',
    'more_vert', 'chat_bubble_outline', 'edit', 'delete', 'share', 'drive_file_rename_outline'
  ]);
  const { normUrl, chatIdOf, isCaptchaUrl, isAuthUrl, isWatchableUrl, createChallengeHelper } = self.GautoPoolChallenge;

  function createPoolController(ctx) {
    const byTabId = new Map();
    const bouncedUrls = new Map();
    const prevSidebarByChat = new Map(), unindexedNewChats = new Map();
    const seenUnknownIcons = new Set();
    let sidebarBaselineReady = false;
    const diagCooldowns = new Map();
    let authState = 'CHECKING';
    let authOkSince = 0;
    let captchaHalt = false;
    let lastTabOpenTs = 0;
    let totalRefreshes = 0;
    let sidebarCarrierTabId = 0;
    let lastSidebarChangeTs = Date.now();
    let reconciling = false;
    let signedInAccount = null;
    let signedInAccountTabId = 0;

    function passiveGuardEnabled() {
      return ctx.isPassiveGuard ? Boolean(ctx.isPassiveGuard()) : false;
    }

    function resolveTabRole(tabId) {
      if (ctx.getLeaseIdForTab(tabId)) return 'LEASED';
      if (ctx.isWarmTab && ctx.isWarmTab(tabId)) return 'WARM';
      if (ctx.isHistoryTab && ctx.isHistoryTab(tabId)) return 'HISTORY';
      return 'PASSIVE';
    }

    function isStaleFlag(r) {
      return r.sidebarPrio >= 2 && !r.anyPendingCard && !r.isGenerating && r.activeStreams.size === 0 && r.softSyncCount >= MAX_STALE_SOFT_SYNCS;
    }

    function emitDiagThrottled(kind, severity, fields, key, cooldownMs) {
      const now = Date.now();
      if (key && cooldownMs > 0) {
        const prev = diagCooldowns.get(key) || 0;
        if (now - prev < cooldownMs) return;
        diagCooldowns.set(key, now);
      }
      ctx.emitDiag(kind, severity, fields);
    }

    function isHealthySidebarCarrier(rec, now = Date.now()) {
      return Boolean(
        rec && rec.hasAppShell && !rec.authRequired && !rec.captchaChallenge && !rec.awaitingNewDocFrom
        && Array.isArray(rec.sidebarLinks) && rec.sidebarLinks.length > 0
        && (!rec.sampleTs || (now - rec.sampleTs) < SIDEBAR_CARRIER_STALE_MS)
      );
    }

    function pickSidebarCarrierRec(managed = null) {
      if (!passiveGuardEnabled()) return null;
      const now = Date.now();
      const poolRecs = managed
        ? managed.map((t) => byTabId.get(t.id)).filter(Boolean)
        : Array.from(byTabId.values());
      const healthy = poolRecs.filter((r) => r.hasAppShell && !r.authRequired && !r.captchaChallenge && !r.awaitingNewDocFrom);
      if (healthy.length === 0) return null;
      const withLinks = healthy.filter((r) => Array.isArray(r.sidebarLinks) && r.sidebarLinks.length > 0);
      const list = withLinks.length > 0 ? withLinks : healthy;
      const sticky = sidebarCarrierTabId ? list.find((r) => r.tabId === sidebarCarrierTabId && isHealthySidebarCarrier(r, now)) : null;
      if (sticky) return sticky;
      list.sort((a, b) => (b.sampleTs - a.sampleTs));
      const chosen = list[0];
      sidebarCarrierTabId = chosen.tabId;
      return chosen;
    }

    function buildIncidentSnapshot(now = Date.now()) {
      const carrierRec = pickSidebarCarrierRec();
      const hot = (carrierRec?.sidebarLinks || []).filter((l) => (Number(l.priority) || 0) > 0).slice(0, 10).map((l) => ({
        chat_id: chatIdOf(l.url), title: String(l.label || '').slice(0, 60),
        rank: Number(l.rank) || 0, icons: Array.isArray(l.icons) ? l.icons.slice(0, 8) : [], priority: Number(l.priority) || 0
      }));
      const tabs = [];
      for (const r of byTabId.values()) {
        const role = resolveTabRole(r.tabId);
        tabs.push({ chat_id: chatIdOf(r.url), role, state: r.stateLabel || 'INIT', dom_state: r.domState || 'IDLE', is_generating: Boolean(r.isGenerating), any_pending_card: Boolean(r.anyPendingCard), is_task_chat: Boolean(r.isTaskChat), active_streams: r.activeStreams.size });
        if (tabs.length >= 12) break;
      }
      return { hub_sample_age_s: carrierRec?.sampleTs ? Math.round((now - carrierRec.sampleTs) / 1000) : null, sidebar_hot: hot, tabs };
    }

    function diffSidebarSignals(links) {
      const seenNow = new Set();
      for (const l of links) {
        const cleanUrl = normUrl(l.url);
        const cid = chatIdOf(cleanUrl);
        if (!cid) continue;
        seenNow.add(cid);
        const icons = Array.isArray(l.icons) ? l.icons.filter(Boolean) : [];
        const prio = Number(l.priority) || 0;
        const rank = Number(l.rank) || 0;
        for (const ic of icons) {
          if (!KNOWN_SIDEBAR_ICONS.has(ic) && !seenUnknownIcons.has(`${cid}:${ic}`)) {
            seenUnknownIcons.add(`${cid}:${ic}`);
            ctx.emitDiag('sidebar_unknown_icon', 'warn', { chat_id: cid, url: cleanUrl, title: l.label || '', rank, icon: ic, icons });
          }
        }
        const iconsKey = icons.slice().sort().join(','), prev = prevSidebarByChat.get(cid);
        if (prio > 0) unindexedNewChats.delete(cid);
        if (prev && (prev.iconsKey !== iconsKey || prev.priority !== prio)) {
          if (prio > 0 || prev.priority > 0) lastSidebarChangeTs = Date.now();
          emitDiagThrottled('sidebar_signal_changed', 'info', { chat_id: cid, url: cleanUrl, title: l.label || '', rank, prev_icons: prev.icons, icons, prev_priority: prev.priority, priority: prio }, `sig:${cid}`, SIDEBAR_SIGNAL_COOLDOWN_MS);
        } else if (!prev && (prio > 0 || icons.length > 0)) {
          if (prio > 0) lastSidebarChangeTs = Date.now();
          else if (sidebarBaselineReady && rank > 0 && rank <= 3) unindexedNewChats.set(cid, Date.now() + NEW_CHAT_PROBE_MS);
          emitDiagThrottled('sidebar_signal_changed', 'info', { chat_id: cid, url: cleanUrl, title: l.label || '', rank, prev_icons: [], icons, prev_priority: 0, priority: prio }, `sig:${cid}`, SIDEBAR_SIGNAL_COOLDOWN_MS);
        }
        prevSidebarByChat.set(cid, { iconsKey, icons, priority: prio, rank, title: l.label || '', url: cleanUrl });
      }
      if (links.length > 0) sidebarBaselineReady = true;
      for (const cid of [...prevSidebarByChat.keys()]) {
        if (!seenNow.has(cid)) prevSidebarByChat.delete(cid);
      }
    }

    function ensureRec(tabId, initUrl = '', title = '') {
      let r = byTabId.get(tabId);
      if (!r) {
        const now = Date.now();
        const initCap = isCaptchaUrl(initUrl);
        r = {
          tabId, docId: '', awaitingNewDocFrom: '', docInvalidTs: 0, url: initUrl, intendedUrl: initUrl, title: title || '',
          authRequired: isAuthUrl(initUrl), hasAppShell: false, captchaChallenge: initCap, captchaFirstSeenAt: initCap ? now : 0,
          isTaskChat: null, domState: 'IDLE', isGenerating: false, anyPendingCard: false,
          phase: 'IDLE', turnSeq: 0, baselineRespCount: 0, respCount: 0, latestResponse: '',
          sidebarPrio: 0, sidebarLinks: [], activeStreams: new Set(), lastStreamEndTs: 0,
          attachedTs: now, navTs: 0, wasTaskChat: false, reloadBudgetExhausted: false, staleFlagNotified: false,
          sampleTs: 0, lastMutTs: now, lastActiveTs: now, lastHotTs: 0,
          lastClickTs: 0, lastSyncTs: 0, softSyncCount: 0, hubLandedTs: 0, bounceRetries: 0, reloadTimes: [], stateLabel: 'INIT'
        };
        byTabId.set(tabId, r);
      }
      return r;
    }

    function markNavigating(tabId, newUrl) {
      const r = ensureRec(tabId, newUrl);
      const now = Date.now();
      const prevTarget = normUrl(r.intendedUrl || r.url);
      const sameTarget = Boolean(newUrl && ((prevTarget && normUrl(newUrl) === prevTarget) || (r.url && normUrl(newUrl) === normUrl(r.url))));
      r.awaitingNewDocFrom = r.docId || '__nav__';
      r.docInvalidTs = r.navTs = now;
      if (newUrl) r.url = r.intendedUrl = newUrl;
      r.activeStreams.clear();
      r.hasAppShell = false;
      r.hubLandedTs = 0;
      if (sameTarget) {
        r.wasTaskChat = Boolean(r.wasTaskChat || r.isTaskChat);
      } else {
        r.softSyncCount = 0; r.staleFlagNotified = false; r.bounceRetries = 0;
        r.wasTaskChat = false; r.isTaskChat = null; r.reloadBudgetExhausted = false;
        r.reloadTimes = [];
      }
      r.authRequired = isAuthUrl(newUrl);
      syncTabCaptchaState(r, newUrl, false, now);
    }

    function onStreamStart(tabId, reqId) {
      if (tabId <= 0) return;
      const r = ensureRec(tabId);
      r.activeStreams.add(reqId);
      r.lastActiveTs = r.lastHotTs = Date.now();
      ctx.noteActivity();
    }

    function onStreamEnd(tabId, reqId) {
      const r = byTabId.get(tabId);
      if (!r) return;
      r.activeStreams.delete(reqId);
      r.lastStreamEndTs = Date.now();
      ctx.markDirty();
    }

    function onNetworkError(tabId, errorText = '') {
      const err = String(errorText || '');
      if (!err || err === 'net::ERR_ABORTED' || err === 'net::ERR_BLOCKED_BY_CLIENT') return;
      const r = byTabId.get(tabId);
      if (r) r.netErrorTs = Date.now();
    }

    function onContentReport(tab, docId, report) {
      if (!tab?.id) return;
      const now = Date.now();
      const r = ensureRec(tab.id, tab.url, tab.title);
      if (r.awaitingNewDocFrom) {
        if (docId && docId === r.awaitingNewDocFrom && (now - r.docInvalidTs) < 4000) return;
        r.awaitingNewDocFrom = '';
      }
      if (docId) r.docId = docId;
      const prevUrlNorm = normUrl(r.url);
      r.sampleTs = now;
      r.url = report.url || tab.url || r.url;
      const nextUrlNorm = normUrl(r.url);
      if (prevUrlNorm && nextUrlNorm && prevUrlNorm !== nextUrlNorm) {
        r.wasTaskChat = false;
        r.navTs = now;
      }
      r.title = report.title || tab.title || r.title;
      r.authRequired = Boolean(report.authRequired) || isAuthUrl(r.url);
      r.hasAppShell = Boolean(report.hasAppShell) && !r.authRequired;
      syncTabCaptchaState(r, r.url, report.captchaChallenge, now);
      if (report.isTaskChat !== undefined && r.hasAppShell) {
        const detectedTask = Boolean(report.isTaskChat) || Boolean(report.anyPendingCard) || r.sidebarPrio > 0;
        if (detectedTask) { r.isTaskChat = true; r.wasTaskChat = true; }
        else if (!r.wasTaskChat) r.isTaskChat = false;
      }
      r.domState = report.domState || 'IDLE';
      r.isGenerating = Boolean(report.isGenerating);
      r.anyPendingCard = Boolean(report.anyPendingCard);
      r.phase = report.phase || 'IDLE';
      r.turnSeq = Number(report.turnSeq) || 0;
      r.baselineRespCount = Number(report.baselineRespCount) || 0;
      r.respCount = Number(report.respCount) || 0;
      r.latestResponse = report.latestResponse || '';
      if (report.lastMutTs && report.lastMutTs > r.lastMutTs) {
        r.lastMutTs = report.lastMutTs;
        r.lastActiveTs = now;
        r.reloadBudgetExhausted = false;
        if (r.isGenerating || r.anyPendingCard) r.lastHotTs = now;
        ctx.noteActivity();
      }
      if (passiveGuardEnabled() && !r.captchaChallenge && Array.isArray(report.sidebarLinks) && (r.hasAppShell || report.sidebarLinks.length === 0)) {
        r.sidebarLinks = report.sidebarLinks;
        if (r.hasAppShell && !r.authRequired && report.sidebarLinks.length > 0) {
          const curCarrier = sidebarCarrierTabId ? byTabId.get(sidebarCarrierTabId) : null;
          if (!curCarrier || curCarrier.tabId === tab.id || !isHealthySidebarCarrier(curCarrier, now)) {
            sidebarCarrierTabId = tab.id;
            diffSidebarSignals(report.sidebarLinks);
          }
        }
      } else if (!passiveGuardEnabled() || r.authRequired || r.captchaChallenge) {
        r.sidebarLinks = [];
      }
      if (r.authRequired) {
        if (!signedInAccountTabId || signedInAccountTabId === tab.id) { signedInAccount = null; signedInAccountTabId = 0; }
      } else if (r.hasAppShell && !r.captchaChallenge && report.signedInAccount !== undefined) {
        const clean = typeof report.signedInAccount === 'string' ? report.signedInAccount.replace(/\s+/g, ' ').trim().slice(0, 60) : '';
        if (clean) { signedInAccount = clean; signedInAccountTabId = tab.id; }
        else if (report.signedInAccount === null && (!signedInAccountTabId || signedInAccountTabId === tab.id)) { signedInAccount = null; signedInAccountTabId = 0; }
      }

      const hubNorm = normUrl(`${ctx.getAppOrigin()}/app`);
      const intNorm = normUrl(r.intendedUrl);
      const curNorm = normUrl(r.url);
      if (curNorm !== hubNorm) {
        r.hubLandedTs = 0;
        if (curNorm === intNorm) r.bounceRetries = 0;
      } else if (!ctx.isLeased(tab.id) && r.hasAppShell && intNorm.startsWith(`${hubNorm}/`)) {
        const waitHard = r.softSyncCount === 1 && (now - r.lastSyncTs) < (FLAG_ESCALATE_MS + REDIRECT_BOUNCE_DWELL_MS);
        if ((now - r.lastSyncTs) < SOFT_SYNC_GRACE_MS || waitHard) {
          r.hubLandedTs = 0;
        } else {
          if (!r.hubLandedTs) r.hubLandedTs = now;
          if ((now - r.hubLandedTs) >= REDIRECT_BOUNCE_DWELL_MS) {
            if ((r.bounceRetries || 0) < 1) {
              r.bounceRetries = 1;
              const targetUrl = r.intendedUrl;
              markNavigating(tab.id, targetUrl);
              chrome.tabs.update(tab.id, { url: targetUrl }).catch(() => {});
              ctx.emitEvent('tab_redirect_bounce_retried', { intended_url: targetUrl, landed_url: r.url });
            } else {
              bouncedUrls.set(intNorm, now + BOUNCE_COOLDOWN_MS);
              ctx.emitEvent('tab_redirect_bounce_cooled', { intended_url: r.intendedUrl, landed_url: r.url });
              r.intendedUrl = r.url; r.hubLandedTs = 0; r.bounceRetries = 0;
            }
          }
        }
      }
      ctx.onLeaseReport(tab.id, r);
      ctx.markDirty();
    }

    function getCaptchaGraceMs() {
      const raw = ctx.getCaptchaGraceMs ? ctx.getCaptchaGraceMs() : 20000;
      return Number.isFinite(Number(raw)) ? Math.max(0, Number(raw)) : 20000;
    }
    function syncTabCaptchaState(r, url, challenged, now) {
      const active = Boolean(challenged) || isCaptchaUrl(url);
      r.captchaChallenge = active;
      r.captchaFirstSeenAt = active ? (r.captchaFirstSeenAt || now) : 0;
      return active;
    }
    function isTabCaptchaConfirmed(r, url, now = Date.now()) {
      if (!r || !(r.captchaChallenge || isCaptchaUrl(url || r.url))) return false;
      const graceMs = getCaptchaGraceMs();
      if (graceMs <= 0) return true;
      r.captchaFirstSeenAt = r.captchaFirstSeenAt || now;
      return (now - r.captchaFirstSeenAt) >= graceMs;
    }
    function computeStateLabel(tab, r, now) {
      const u = tab?.url || r.url;
      if (r.captchaChallenge || isCaptchaUrl(u)) return isTabCaptchaConfirmed(r, u, now) ? 'CAPTCHA_HALT' : 'CAPTCHA_PENDING';
      if (r.authRequired || isAuthUrl(r.url)) return ctx.getMode() === 'login' ? 'SIGNING_IN' : 'AUTH_REQUIRED';
      if (ctx.getMode() === 'login') return r.hasAppShell ? 'LOGIN_READY' : 'SIGNING_IN';
      if (r.anyPendingCard || r.domState === 'WAITING_APPROVAL') return (now - r.lastClickTs) < 25000 ? 'WAITING_CARD_COMMIT' : 'WAITING_APPROVAL';
      if (r.sidebarPrio >= 2 && (now - r.lastClickTs) >= 25000) return isStaleFlag(r) ? 'STALE_FLAG' : 'WAITING_APPROVAL';
      if (r.reloadBudgetExhausted) return 'RELOAD_BUDGET_PAUSED';
      if (!r.isGenerating) return 'WATCHING';
      const idleSec = Math.max(0, Math.round((now - r.lastMutTs) / 1000));
      return r.activeStreams.size > 0 ? `STREAMING (${idleSec}s)` : `REMOTE_THINKING (idle ${idleSec}s/120s)`;
    }

    function updateAuthVerdict(tabs, now) {
      const prevAuth = authState;
      let newestOk = 0, newestAuth = 0, hasPendingRecent = false, anyCap = false, authTrigger = null;
      for (const t of tabs) {
        const r = ensureRec(t.id, t.url, t.title);
        const u = t.url || r.url;
        if (syncTabCaptchaState(r, u, r.captchaChallenge, now) && isTabCaptchaConfirmed(r, u, now)) anyCap = true;
        if (isAuthUrl(u)) {
          r.authRequired = true; r.hasAppShell = false; r.sampleTs = r.sampleTs || now;
        }
        if (r.awaitingNewDocFrom && (now - r.docInvalidTs) < 8000) { hasPendingRecent = true; continue; }
        if (r.sampleTs <= 0 && (now - r.attachedTs) < 8000) { hasPendingRecent = true; continue; }
        if (r.hasAppShell && !r.authRequired) newestOk = Math.max(newestOk, r.sampleTs);
        else if (r.authRequired) {
          if (r.sampleTs >= newestAuth) {
            newestAuth = r.sampleTs;
            authTrigger = { url: u, title: t.title || r.title || '', reason: isAuthUrl(u) ? 'url_accounts_google' : 'dom_signin_link' };
          }
        }
      }
      captchaHalt = anyCap;
      if (newestOk > 0 && newestOk >= newestAuth) {
        if (authState !== 'OK') authOkSince = now;
        authState = 'OK';
      } else if (newestAuth > 0 && (!hasPendingRecent || newestOk > 0)) {
        authState = 'AUTH_REQUIRED'; authOkSince = 0;
        if (prevAuth !== 'AUTH_REQUIRED') {
          ctx.emitDiag('auth_required_detected', 'error', {
            ...(authTrigger || { url: '', title: '', reason: 'auth_required' }),
            snapshot: buildIncidentSnapshot(now)
          });
        }
      } else if (newestOk === 0 && newestAuth === 0) {
        authState = 'CHECKING'; authOkSince = 0;
      }
    }

    function emitTabCreated(tabId, eventKind, role, origin, url, extraFields = {}) {
      if (ctx.tabTelemetry) ctx.tabTelemetry.noteCreated(tabId, { eventKind, role, origin, url, extraFields });
      else ctx.emitEvent(eventKind, { ...extraFields, tab_id: tabId, role, origin, url_kind: chatIdOf(url) ? 'chat' : (isAuthUrl(url) ? 'auth' : 'hub') });
    }
    function emitTabClosed(tabId, eventKind, closeReason, role, url, extraFields = {}, idleSec) {
      if (ctx.tabTelemetry) ctx.tabTelemetry.noteClosed(tabId, { eventKind, closeReason, role, url, extraFields, idleSec });
      else ctx.emitEvent(eventKind, { ...extraFields, tab_id: tabId, role, age_s: 0, idle_s: idleSec ?? 0, had_chat: Boolean(chatIdOf(url)), close_reason: closeReason });
    }
    async function ensureStaticFallbackTab(managed, hubUrl, staggerMs, now) {
      if (managed.length > 0 || authState === 'AUTH_REQUIRED') return null;
      if ((now - lastTabOpenTs) < staggerMs) return null;
      const created = await chrome.tabs.create({ url: hubUrl, pinned: false, active: false }).catch(() => null);
      if (created?.id) {
        lastTabOpenTs = now;
        ensureRec(created.id, hubUrl);
        emitTabCreated(created.id, 'fallback_tab_opened', 'ORPHAN', 'fallback_hub', hubUrl, { url: hubUrl, target_id: String(created.id) });
      }
      return created;
    }

    function resolveEffectiveUrl(t, r, hubNorm) {
      const leaseUrl = ctx.getLeaseChatUrlForTab ? ctx.getLeaseChatUrlForTab(t.id) : '';
      const leaseCid = chatIdOf(leaseUrl);
      if (leaseCid) return `${ctx.getAppOrigin()}/app/${leaseCid}`;
      if (r.intendedUrl && !isCaptchaUrl(r.intendedUrl) && chatIdOf(r.intendedUrl)) return r.intendedUrl;
      return r.url;
    }

    async function checkStallAndReload(tab, r, now, targetUrl = '') {
      if (r.captchaChallenge || isCaptchaUrl(tab.url || r.url)) return;
      r.reloadTimes = r.reloadTimes.filter((ts) => (now - ts) < 3600000);
      if (r.reloadTimes.length < MAX_RELOADS_PER_HOUR) r.reloadBudgetExhausted = false;
      if (!r.isGenerating || r.anyPendingCard || (now - r.lastClickTs) < 25000) {
        if (!r.isGenerating || r.anyPendingCard) r.reloadBudgetExhausted = false;
        return;
      }
      const deadStream = r.activeStreams.size === 0 && r.lastStreamEndTs > 0 && (now - r.lastStreamEndTs) >= DEAD_STREAM_MS && (now - r.lastMutTs) >= DEAD_STREAM_MS;
      const ceiling = r.domState === 'TOOL_RUNNING' ? 600000 : REMOTE_STALL_MS;
      const remoteStall = (now - r.lastMutTs) >= ceiling;
      if (!deadStream && !remoteStall) return;
      const hubNorm = normUrl(`${ctx.getAppOrigin()}/app`);
      const navUrl = (targetUrl && normUrl(targetUrl) !== hubNorm) ? targetUrl : r.url;
      if (r.reloadTimes.length >= MAX_RELOADS_PER_HOUR) {
        if (!r.reloadBudgetExhausted) {
          r.reloadBudgetExhausted = true;
          const cid = chatIdOf(navUrl) || String(tab.id);
          emitDiagThrottled('reload_budget_exhausted', 'warn', {
            url: navUrl, title: r.title, reason: 'max_reloads_per_hour', snapshot: buildIncidentSnapshot(now)
          }, `reload_budget:${cid}`, 600000);
        }
        r.stateLabel = 'RELOAD_BUDGET_PAUSED';
        return;
      }
      r.reloadTimes.push(now);
      r.lastMutTs = now;
      totalRefreshes += 1;
      markNavigating(tab.id, navUrl);
      if (normUrl(tab.url || r.url) !== normUrl(navUrl)) {
        await chrome.tabs.update(tab.id, { url: navUrl }).catch(() => {});
      } else {
        await chrome.tabs.reload(tab.id).catch(() => {});
      }
      ctx.emitEvent(deadStream ? 'dead_stream_refreshed' : 'remote_stall_refreshed', { url: navUrl, title: r.title });
      ctx.markDirty();
    }

    async function dedupePassiveTabs(passiveTabs, hubNorm) {
      const originNorm = normUrl(ctx.getAppOrigin()), groups = new Map();
      for (const t of passiveTabs) {
        const nu = normUrl(t.url || ensureRec(t.id, t.url).url);
        if (!nu || nu === hubNorm || nu === originNorm || !chatIdOf(nu)) continue;
        if (!groups.has(nu)) groups.set(nu, []);
        groups.get(nu).push(t);
      }
      const closedIds = new Set();
      for (const group of groups.values()) {
        if (group.length <= 1) continue;
        group.sort((a, b) => {
          const ra = ensureRec(a.id, a.url), rb = ensureRec(b.id, b.url);
          const rk = (r) => (r.anyPendingCard ? 4 : 0) + ((r.isGenerating || r.activeStreams.size > 0) ? 2 : 0) + (r.hasAppShell ? 1 : 0);
          return (rk(rb) - rk(ra)) || (ra.attachedTs - rb.attachedTs);
        });
        for (const dup of group.slice(1)) {
          emitTabClosed(dup.id, 'duplicate_tab_closed', 'duplicate', 'PASSIVE', dup.url || '', { url: dup.url || '' });
          await chrome.tabs.remove(dup.id).catch(() => {});
          byTabId.delete(dup.id);
          closedIds.add(dup.id);
        }
      }
      return closedIds;
    }

    async function syncPassiveWorkers(nonLeased, managed, passiveBudget, staggerMs, now, leasedWorkers = []) {
      const hubNorm = normUrl(`${ctx.getAppOrigin()}/app`);
      const carrierRec = pickSidebarCarrierRec(managed);
      const sidebarReady = Boolean(carrierRec && carrierRec.hasAppShell && !carrierRec.awaitingNewDocFrom);
      const links = sidebarReady ? carrierRec.sidebarLinks : [];
      const closedDupIds = await dedupePassiveTabs(nonLeased, hubNorm);
      const activeNonLeased = nonLeased.filter((t) => !closedDupIds.has(t.id) && !(ctx.isHistoryTab && ctx.isHistoryTab(t.id)));
      const passive = activeNonLeased;
      const prioByUrl = new Map(links.map((l) => [normUrl(l.url), Number(l.priority) || 0]));

      for (const t of [...passive, ...leasedWorkers]) {
        const r = ensureRec(t.id, t.url);
        if (r.captchaChallenge || isCaptchaUrl(t.url || r.url)) continue;
        const effUrl = resolveEffectiveUrl(t, r, hubNorm);
        if (sidebarReady) {
          const raw = prioByUrl.get(normUrl(effUrl)) || 0;
          r.sidebarPrio = raw;
          const inSyncGrace = (now - r.lastSyncTs) < SOFT_SYNC_GRACE_MS;
          if (!inSyncGrace && (raw < 2 || r.anyPendingCard || r.isGenerating || r.activeStreams.size > 0)) {
            r.softSyncCount = 0;
            r.staleFlagNotified = false;
          }
          const syncInterval = r.softSyncCount >= MAX_STALE_SOFT_SYNCS ? STALE_SOFT_SYNC_BACKOFF_MS : FLAG_ESCALATE_MS;
          const canEscalate = (
            raw >= 2 && !r.anyPendingCard && !r.isGenerating && r.activeStreams.size === 0 &&
            (now - Math.max(r.attachedTs, r.navTs || 0)) >= FLAG_ESCALATE_MS &&
            (now - r.lastClickTs) >= 25000 && (now - r.lastSyncTs) >= syncInterval && normUrl(effUrl) !== hubNorm
          );
          if (canEscalate) {
            r.lastSyncTs = now; r.softSyncCount += 1;
            const cid = chatIdOf(effUrl) || String(t.id);
            const onEff = normUrl(t.url || r.url) === normUrl(effUrl);
            if (r.softSyncCount === 1 && r.hasAppShell && onEff) {
              const diagFail = (reason) => emitDiagThrottled('soft_sync_failed', 'warn', { url: effUrl, title: r.title, reason }, `soft_sync:${cid}:${reason}`, 300000);
              chrome.tabs.sendMessage(t.id, { type: 'GAA_SOFT_SYNC_IF_NEEDED', path: new URL(effUrl).pathname, force: true })
                .then((res) => { if (res && !res.ok && res.reason !== 'cooldown' && res.reason !== 'already_active') diagFail(String(res.reason || 'unknown')); })
                .catch(() => diagFail('send_message_failed'));
              ctx.emitEvent('sidebar_flag_soft_synced', { url: effUrl, title: r.title });
            } else if (r.softSyncCount <= 2) {
              r.softSyncCount = 2; markNavigating(t.id, effUrl);
              await (onEff ? chrome.tabs.reload(t.id) : chrome.tabs.update(t.id, { url: effUrl })).catch(() => {});
              ctx.emitEvent('sidebar_flag_hard_reloaded', { url: effUrl, title: r.title });
            } else if (!r.staleFlagNotified) {
              r.staleFlagNotified = true;
              emitDiagThrottled('stale_flag_orphaned_card', 'warn', { chat_id: cid, url: effUrl, title: r.title, soft_sync_count: r.softSyncCount, reason: 'flag_persisted_after_hard_reload', snapshot: buildIncidentSnapshot(now) }, `stale_flag:${cid}`, STALE_SOFT_SYNC_BACKOFF_MS);
            }
          }
        }
        if (normUrl(effUrl) !== hubNorm || !ctx.getLeaseIdForTab(t.id)) await checkStallAndReload(t, r, now, effUrl);
      }
      if (!sidebarReady) return;

      for (const [bu, exp] of bouncedUrls.entries()) { if (exp <= now) bouncedUrls.delete(bu); }
      for (const [uc, exp] of unindexedNewChats.entries()) { if (exp <= now) unindexedNewChats.delete(uc); }
      for (const l of links) {
        if ((Number(l.priority) || 0) > 0 && bouncedUrls.has(normUrl(l.url))) {
          const cid = chatIdOf(l.url);
          emitDiagThrottled('pool_open_blocked', 'warn', { chat_id: cid, url: l.url, title: l.label || '', reason: 'bounce_cooled', priority: Number(l.priority) || 0 }, `block:${cid}:bounce_cooled`, 30000);
        }
      }
      const skip = new Set([hubNorm, ...ctx.getLeasedNormUrls(), ...bouncedUrls.keys()]);
      const staleFlagUrls = new Set();
      for (const t of passive) {
        const r = ensureRec(t.id, t.url);
        const eff = (r.intendedUrl && normUrl(r.intendedUrl) !== hubNorm) ? r.intendedUrl : r.url;
        if (isStaleFlag(r)) staleFlagUrls.add(normUrl(eff));
      }
      const desired = links
        .filter((l) => ((Number(l.priority) || 0) > 0 || unindexedNewChats.has(chatIdOf(l.url))) && normUrl(l.url) && !skip.has(normUrl(l.url)))
        .sort((a, b) => (staleFlagUrls.has(normUrl(a.url)) ? 1 : 0) - (staleFlagUrls.has(normUrl(b.url)) ? 1 : 0) || ((Number(b.priority) || 0) - (Number(a.priority) || 0)))
        .slice(0, Math.max(1, passiveBudget));
      const desiredSet = new Set(desired.map((l) => normUrl(l.url)));
      const mounted = new Set();
      const origin = ctx.getAppOrigin();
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

      const FLAG_STAGGER_MS = Math.min(staggerMs, 2000);
      for (const item of desired) {
        const nu = normUrl(item.url);
        if (mounted.has(nu)) continue;
        const itemPrio = Number(item.priority) || 0;
        const itemStaggerMs = itemPrio >= 2 ? FLAG_STAGGER_MS : staggerMs;
        if ((now - lastTabOpenTs) < itemStaggerMs) {
          if (itemPrio >= 2) {
            const cid = chatIdOf(item.url);
            emitDiagThrottled('pool_open_blocked', 'warn', { chat_id: cid, url: item.url, title: item.label || '', reason: 'stagger_cooldown', priority: itemPrio }, `block:${cid}:stagger_cooldown`, 30000);
          }
          continue;
        }
        if (activeNonLeased.length < passiveBudget) {
          const created = await chrome.tabs.create({ url: item.url, active: false, pinned: false }).catch(() => null);
          if (created?.id) {
            lastTabOpenTs = now;
            ensureRec(created.id, item.url, item.label);
            emitTabCreated(created.id, 'tab_opened', 'PASSIVE', 'pool_open', item.url, { url: item.url, label: item.label || '' });
          }
          return;
        }
        const candidates = passive.filter((t) => {
          const r = ensureRec(t.id, t.url);
          if (r.isGenerating || r.anyPendingCard || r.activeStreams.size > 0 || r.captchaChallenge) return false;
          if ((now - r.lastClickTs) < 3000) return false;
          return !desiredSet.has(normUrl(r.url)) && !desiredSet.has(normUrl(r.intendedUrl));
        });
        candidates.sort((a, b) => {
          const ra = ensureRec(a.id), rb = ensureRec(b.id);
          const sa = isStaleFlag(ra) ? 0 : 1, sb = isStaleFlag(rb) ? 0 : 1;
          const ha = (ra.lastHotTs > 0 && (now - ra.lastHotTs) < HOT_PIN_MS) ? 1 : 0;
          const hb = (rb.lastHotTs > 0 && (now - rb.lastHotTs) < HOT_PIN_MS) ? 1 : 0;
          return (sa - sb) || (ha - hb) || (ra.lastHotTs - rb.lastHotTs) || (ra.lastActiveTs - rb.lastActiveTs);
        });
        let victim = candidates[0] || null;
        let preemptedThinking = false;
        if (!victim && itemPrio >= 2) {
          const preemptCandidates = passive.filter((t) => {
            if (ctx.isLeased(t.id)) return false;
            const r = ensureRec(t.id, t.url);
            if (!r.isGenerating || r.anyPendingCard || r.captchaChallenge || r.sidebarPrio >= 2) return false;
            return (now - r.lastClickTs) >= 3000;
          });
          preemptCandidates.sort((a, b) => {
            const ra = ensureRec(a.id), rb = ensureRec(b.id);
            const da = (desiredSet.has(normUrl(ra.url)) || desiredSet.has(normUrl(ra.intendedUrl))) ? 1 : 0;
            const db = (desiredSet.has(normUrl(rb.url)) || desiredSet.has(normUrl(rb.intendedUrl))) ? 1 : 0;
            const sa = ra.activeStreams.size > 0 ? 1 : 0, sb = rb.activeStreams.size > 0 ? 1 : 0;
            return (da - db) || (sa - sb) || (ra.lastMutTs - rb.lastMutTs) || (ra.lastActiveTs - rb.lastActiveTs);
          });
          if (preemptCandidates[0]) {
            victim = preemptCandidates[0];
            preemptedThinking = true;
          }
        }
        if (victim) {
          const vr = ensureRec(victim.id, victim.url), oldUrl = vr.url;
          markNavigating(victim.id, item.url);
          await chrome.tabs.update(victim.id, { url: item.url }).catch(() => {});
          lastTabOpenTs = now;
          ctx.emitEvent('tab_rotated', {
            old_url: oldUrl, new_url: item.url, label: item.label || '',
            ...(preemptedThinking ? { preempted_thinking: true } : {})
          });
          return;
        }
        const cid = chatIdOf(item.url);
        emitDiagThrottled('pool_open_blocked', 'warn', {
          chat_id: cid, url: item.url, title: item.label || '', reason: 'pool_full_no_victim', priority: itemPrio,
          snapshot: buildIncidentSnapshot(now)
        }, `block:${cid}:pool_full_no_victim`, 30000);
      }

      for (const t of passive) {
        const r = ensureRec(t.id, t.url);
        if ((r.authRequired || isAuthUrl(t.url)) && authOkSince > 0 && (now - authOkSince) >= NON_TASK_GRACE_MS) {
          emitTabClosed(t.id, 'stale_auth_tab_closed', 'stale_auth', 'AUTH', r.url, { url: r.url, title: r.title });
          await chrome.tabs.remove(t.id).catch(() => {});
          byTabId.delete(t.id);
          return;
        }
        const tabAgeMs = now - Math.max(r.attachedTs, r.navTs || 0);
        const nonWarmLive = managed.filter((mt) => !(ctx.isWarmTab && ctx.isWarmTab(mt.id)) && !closedDupIds.has(mt.id));
        const hasChatTab = nonWarmLive.some((mt) => normUrl(mt.url) !== hubNorm);
        const oldestAppTabId = nonWarmLive.find((mt) => normUrl(mt.url) === hubNorm)?.id ?? null;
        const canCloseOrphanApp = nonWarmLive.length > 1 && (hasChatTab || t.id !== oldestAppTabId);
        if (canCloseOrphanApp && normUrl(r.url) === hubNorm && (!r.intendedUrl || normUrl(r.intendedUrl) === hubNorm) && !r.isGenerating && !r.anyPendingCard && r.activeStreams.size === 0 && tabAgeMs >= NON_TASK_GRACE_MS) {
          emitTabClosed(t.id, 'orphan_hub_tab_closed', 'orphan_hub', 'ORPHAN', r.url, { url: r.url, title: r.title });
          await chrome.tabs.remove(t.id).catch(() => {});
          byTabId.delete(t.id);
          return;
        }
        if (nonWarmLive.length > 1 && r.isTaskChat === false && !r.wasTaskChat && r.hasAppShell && !r.isGenerating && !r.anyPendingCard && r.sidebarPrio === 0 && normUrl(r.url) !== hubNorm && !desiredSet.has(normUrl(r.url)) && tabAgeMs >= NON_TASK_GRACE_MS) {
          emitTabClosed(t.id, 'non_task_tab_closed', 'non_task', 'PASSIVE', r.url, { url: r.url, title: r.title });
          await chrome.tabs.remove(t.id).catch(() => {});
          byTabId.delete(t.id);
          return;
        }
        const idleBaseTs = Math.max(r.attachedTs || 0, r.navTs || 0, r.lastMutTs || 0, r.lastClickTs || 0, r.lastHotTs || 0);
        if (nonWarmLive.length > 1 && t.id !== sidebarCarrierTabId && r.hasAppShell && !r.isGenerating && !r.anyPendingCard && r.activeStreams.size === 0 && !r.captchaChallenge && r.sidebarPrio === 0 && normUrl(r.url) !== hubNorm && !desiredSet.has(normUrl(r.url)) && !desiredSet.has(normUrl(r.intendedUrl)) && (now - idleBaseTs) >= PASSIVE_IDLE_CLOSE_MS) {
          const idleSec = Math.round((now - idleBaseTs) / 1000);
          emitTabClosed(t.id, 'idle_passive_tab_closed', 'idle_passive', 'PASSIVE', r.url, { url: r.url, title: r.title, idle_sec: idleSec }, idleSec);
          await chrome.tabs.remove(t.id).catch(() => {});
          byTabId.delete(t.id);
          return;
        }
      }
    }

    const challenge = createChallengeHelper({
      ctx, byTabId, ensureRec, resolveTabRole, markNavigating, isTabCaptchaConfirmed,
      getAuthState: () => authState, isCaptchaHalt: () => captchaHalt, setLastTabOpenTs: (ts) => { lastTabOpenTs = ts; }
    });

    async function reconcile() {
      if (reconciling) return;
      reconciling = true;
      try {
        const now = Date.now(), origin = ctx.getAppOrigin();
        const allTabs = await chrome.tabs.query({});
        const managed = allTabs.filter((t) => t.id && isWatchableUrl(t.url || t.pendingUrl || '', origin));
        const liveIds = new Set(allTabs.filter((t) => t.id).map((t) => t.id));
        for (const id of [...byTabId.keys()]) { if (!liveIds.has(id)) byTabId.delete(id); }
        for (const t of managed) {
          if (t.autoDiscardable !== false) chrome.tabs.update(t.id, { autoDiscardable: false }).catch(() => {});
          ensureRec(t.id, t.url || t.pendingUrl || '', t.title);
        }
        updateAuthVerdict(managed, now);
        if (ctx.getMode() === 'guard' && captchaHalt && await challenge.tryRecoverCaptchaTabs(managed, origin, now)) {
          captchaHalt = false;
          return;
        }
        if (ctx.getMode() === 'standby' && await challenge.tickStandbyCaptchaHeal(managed, origin, now)) {
          return;
        }
        if (captchaHalt || authState === 'AUTH_REQUIRED') {
          await challenge.focusChallengeTab(managed, now);
        } else {
          challenge.resetFocus();
          challenge.noteHealthyIfClear(managed, now);
          await challenge.maybeAutoResumeGuard(managed);
        }
        if (ctx.getMode() === 'guard' && !captchaHalt) {
          const nonLeased = managed.filter((t) => !ctx.isLeased(t.id) && !(ctx.isWarmTab && ctx.isWarmTab(t.id)) && !(ctx.isHistoryTab && ctx.isHistoryTab(t.id)));
          const leasedWorkers = managed.filter((t) => Boolean(ctx.getLeaseIdForTab(t.id)));
          const passiveBudget = Math.max(1, ctx.getMaxTabs() - leasedWorkers.length);
          const staggerMs = Math.max(200, ctx.getTabStaggerSec() * 1000);
          const hubUrl = `${origin}/app`;
          if (managed.length === 0) {
            await ensureStaticFallbackTab(managed, hubUrl, staggerMs, now);
          } else if (authState === 'OK') {
            challenge.resetCheckingStall();
            if (passiveGuardEnabled()) {
              await syncPassiveWorkers(nonLeased, managed, passiveBudget, staggerMs, now, leasedWorkers);
            } else {
              const hubNorm = normUrl(hubUrl);
              for (const t of leasedWorkers) {
                const r = ensureRec(t.id, t.url);
                const effUrl = resolveEffectiveUrl(t, r, hubNorm);
                if (!r.captchaChallenge && normUrl(effUrl) !== hubNorm) await checkStallAndReload(t, r, now, effUrl);
              }
              for (const t of nonLeased) {
                const r = ensureRec(t.id, t.url);
                if ((r.authRequired || isAuthUrl(t.url)) && authOkSince > 0 && (now - authOkSince) >= NON_TASK_GRACE_MS && managed.length > 1) {
                  emitTabClosed(t.id, 'stale_auth_tab_closed', 'stale_auth', 'AUTH', r.url, { url: r.url, title: r.title });
                  await chrome.tabs.remove(t.id).catch(() => {});
                  byTabId.delete(t.id);
                  break;
                }
              }
            }
          } else if (authState === 'CHECKING') {
            await challenge.maybeHealCheckingStall(nonLeased, hubUrl, now);
          }
        }
      } finally {
        reconciling = false;
      }
    }

    async function buildSummary() {
      const now = Date.now(), origin = ctx.getAppOrigin();
      const allTabs = await chrome.tabs.query({});
      const managed = allTabs.filter((t) => t.id && isWatchableUrl(t.url || t.pendingUrl || '', origin));
      const carrierRec = pickSidebarCarrierRec(managed);
      const sidebarHot = carrierRec
        ? carrierRec.sidebarLinks.filter((l) => (Number(l.priority) || 0) > 0).slice(0, 10)
        : [];
      const tabsDto = managed.map((t) => {
        const tabUrl = t.url || t.pendingUrl || '';
        const r = ensureRec(t.id, tabUrl, t.title);
        const leaseId = ctx.getLeaseIdForTab(t.id);
        const role = resolveTabRole(t.id);
        r.stateLabel = computeStateLabel(t, r, now);
        return {
          url: tabUrl || r.url, intended_url: r.intendedUrl || tabUrl || r.url,
          title: t.title || r.title || '', is_hub: false, role,
          lease_id: leaseId || null, state: r.stateLabel, dom_state: r.domState,
          captcha_challenge: isTabCaptchaConfirmed(r, t.url || r.url, now),
          is_task_chat: Boolean(r.isTaskChat), active_streams: r.activeStreams.size,
          bytes_rx: 0, quiet_sec: null
        };
      });
      return {
        auth_state: authState, captcha_halt: captchaHalt, passive_guard: passiveGuardEnabled(),
        signed_in_account: authState === 'AUTH_REQUIRED' ? null : signedInAccount, sidebar_hot: sidebarHot,
        active_leases: ctx.getActiveLeaseCount(), last_activity_ts: ctx.getLastActivitySec(),
        total_approved: ctx.getTotalApproved(), total_refreshes: totalRefreshes,
        usage: ctx.getCachedUsage ? ctx.getCachedUsage() : null,
        warm_pool: ctx.getWarmPoolStatus ? ctx.getWarmPoolStatus() : null, tabs: tabsDto
      };
    }

    return {
      normUrl, isCaptchaUrl, ensureRec, getRec: (id) => byTabId.get(id), getStandbyHealState: () => challenge.getStandbyHealState(),
      isTabCaptchaConfirmed: (id, now = Date.now()) => { const r = byTabId.get(id); return isTabCaptchaConfirmed(r, r?.url || '', now); },
      markNavigating, onStreamStart, onStreamEnd, onNetworkError, onContentReport,
      noteClick: (id) => {
        const r = byTabId.get(id);
        if (r) {
          r.lastClickTs = r.lastActiveTs = r.lastHotTs = Date.now();
          r.reloadBudgetExhausted = false;
          r.reloadTimes = [];
        }
      },
      setSeedRefreshes: (n) => { if (n > totalRefreshes) totalRefreshes = n; },
      getAuthState: () => authState, isCaptchaHalt: () => captchaHalt, getHubTabId: () => 0,
      buildIncidentSnapshot, reconcile, buildSummary
    };
  }

  self.GautoPool = { createPoolController, normUrl, isCaptchaUrl };
})();
