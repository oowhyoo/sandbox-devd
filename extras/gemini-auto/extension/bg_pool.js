(() => {
  'use strict';

  const NON_TASK_GRACE_MS = 15000;
  const BOUNCE_COOLDOWN_MS = 120000;
  const HOT_PIN_MS = 600000;
  const REMOTE_STALL_MS = 120000;
  const DEAD_STREAM_MS = 15000;
  const MAX_RELOADS_PER_HOUR = 6;
  const KNOWN_SIDEBAR_ICONS = new Set([
    'flag', 'progress_activity', 'keep', 'keep_off', 'push_pin', 'push_pin_off',
    'more_vert', 'chat_bubble_outline', 'edit', 'delete', 'share', 'drive_file_rename_outline'
  ]);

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

  function createPoolController(ctx) {
    const byTabId = new Map();
    const bouncedUrls = new Map();
    const prevSidebarByChat = new Map();
    const seenUnknownIcons = new Set();
    const diagCooldowns = new Map();
    let authState = 'CHECKING';
    let authOkSince = 0;
    let captchaHalt = false;
    let lastTabOpenTs = 0;
    let totalRefreshes = 0;
    let lastHubTabId = 0;
    let lastHubNudgeTs = 0;
    let reconciling = false;

    function emitDiagThrottled(kind, severity, fields, key, cooldownMs) {
      const now = Date.now();
      if (key && cooldownMs > 0) {
        const prev = diagCooldowns.get(key) || 0;
        if (now - prev < cooldownMs) return;
        diagCooldowns.set(key, now);
      }
      ctx.emitDiag(kind, severity, fields);
    }

    function buildIncidentSnapshot(now = Date.now()) {
      const hubRec = lastHubTabId ? byTabId.get(lastHubTabId) : null;
      const hot = (hubRec?.sidebarLinks || []).filter((l) => (Number(l.priority) || 0) > 0).slice(0, 10).map((l) => ({
        chat_id: chatIdOf(l.url), title: String(l.label || '').slice(0, 60),
        rank: Number(l.rank) || 0, icons: Array.isArray(l.icons) ? l.icons.slice(0, 8) : [], priority: Number(l.priority) || 0
      }));
      const tabs = [];
      for (const r of byTabId.values()) {
        const lid = ctx.getLeaseIdForTab(r.tabId);
        const role = lid ? 'LEASED' : (r.tabId === lastHubTabId ? 'HUB' : 'PASSIVE');
        tabs.push({
          chat_id: chatIdOf(r.url), role, state: r.stateLabel || 'INIT', dom_state: r.domState || 'IDLE',
          is_generating: Boolean(r.isGenerating), any_pending_card: Boolean(r.anyPendingCard),
          is_task_chat: Boolean(r.isTaskChat), active_streams: r.activeStreams.size
        });
        if (tabs.length >= 12) break;
      }
      return {
        hub_sample_age_s: hubRec?.sampleTs ? Math.round((now - hubRec.sampleTs) / 1000) : null,
        sidebar_hot: hot, tabs
      };
    }

    function diffSidebarSignals(links) {
      const seenNow = new Set();
      for (const l of links) {
        const cid = chatIdOf(l.url);
        if (!cid) continue;
        seenNow.add(cid);
        const icons = Array.isArray(l.icons) ? l.icons.filter(Boolean) : [];
        const prio = Number(l.priority) || 0;
        const rank = Number(l.rank) || 0;
        for (const ic of icons) {
          if (!KNOWN_SIDEBAR_ICONS.has(ic) && !seenUnknownIcons.has(`${cid}:${ic}`)) {
            seenUnknownIcons.add(`${cid}:${ic}`);
            ctx.emitDiag('sidebar_unknown_icon', 'warn', {
              chat_id: cid, url: l.url, title: l.label || '', rank, icon: ic, icons
            });
          }
        }
        const iconsKey = icons.slice().sort().join(',');
        const prev = prevSidebarByChat.get(cid);
        if (prev) {
          if (prev.iconsKey !== iconsKey || prev.priority !== prio) {
            ctx.emitDiag('sidebar_signal_changed', 'info', {
              chat_id: cid, url: l.url, title: l.label || '', rank,
              prev_icons: prev.icons, icons, prev_priority: prev.priority, priority: prio
            });
          }
        } else if (prio > 0 || icons.length > 0) {
          ctx.emitDiag('sidebar_signal_changed', 'info', {
            chat_id: cid, url: l.url, title: l.label || '', rank,
            prev_icons: [], icons, prev_priority: 0, priority: prio
          });
        }
        prevSidebarByChat.set(cid, { iconsKey, icons, priority: prio, rank, title: l.label || '', url: l.url });
      }
      for (const cid of [...prevSidebarByChat.keys()]) {
        if (!seenNow.has(cid)) prevSidebarByChat.delete(cid);
      }
    }

    function ensureRec(tabId, initUrl = '', title = '') {
      let r = byTabId.get(tabId);
      if (!r) {
        const now = Date.now();
        r = {
          tabId, docId: '', awaitingNewDocFrom: '', docInvalidTs: 0,
          url: initUrl, intendedUrl: initUrl, title: title || '',
          authRequired: isAuthUrl(initUrl), hasAppShell: false, captchaChallenge: isCaptchaUrl(initUrl),
          isTaskChat: null, domState: 'IDLE', isGenerating: false, anyPendingCard: false,
          phase: 'IDLE', turnSeq: 0, baselineRespCount: 0, respCount: 0, latestResponse: '',
          sidebarPrio: 0, sidebarLinks: [], activeStreams: new Set(), lastStreamEndTs: 0,
          attachedTs: now, sampleTs: 0, lastMutTs: now, lastActiveTs: now, lastHotTs: 0,
          lastClickTs: 0, lastSyncTs: 0, softSyncCount: 0, reloadTimes: [], stateLabel: 'INIT'
        };
        byTabId.set(tabId, r);
      }
      return r;
    }

    function markNavigating(tabId, newUrl) {
      const r = ensureRec(tabId, newUrl);
      r.awaitingNewDocFrom = r.docId || '__nav__';
      r.docInvalidTs = Date.now();
      if (newUrl) r.url = r.intendedUrl = newUrl;
      r.activeStreams.clear();
      r.hasAppShell = false;
      r.authRequired = isAuthUrl(newUrl);
      r.captchaChallenge = isCaptchaUrl(newUrl);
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

    function onContentReport(tab, docId, report) {
      if (!tab?.id) return;
      const now = Date.now();
      const r = ensureRec(tab.id, tab.url, tab.title);
      if (r.awaitingNewDocFrom) {
        if (docId && docId === r.awaitingNewDocFrom && (now - r.docInvalidTs) < 4000) return;
        r.awaitingNewDocFrom = '';
      }
      if (docId) r.docId = docId;
      r.sampleTs = now;
      r.url = report.url || tab.url || r.url;
      r.title = report.title || tab.title || r.title;
      r.authRequired = Boolean(report.authRequired) || isAuthUrl(r.url);
      r.hasAppShell = Boolean(report.hasAppShell) && !r.authRequired;
      r.captchaChallenge = Boolean(report.captchaChallenge) || isCaptchaUrl(r.url);
      if (report.isTaskChat !== undefined && r.hasAppShell) {
        r.isTaskChat = Boolean(report.isTaskChat) || Boolean(report.anyPendingCard) || r.sidebarPrio > 0;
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
        if (r.isGenerating || r.anyPendingCard) r.lastHotTs = now;
        ctx.noteActivity();
      }
      if (Array.isArray(report.sidebarLinks) && (r.hasAppShell || report.sidebarLinks.length === 0)) {
        r.sidebarLinks = report.sidebarLinks;
        if (tab.pinned && r.hasAppShell && report.sidebarLinks.length > 0) {
          diffSidebarSignals(report.sidebarLinks);
        }
      }
      if (r.authRequired) r.sidebarLinks = [];

      const hubNorm = normUrl(`${ctx.getAppOrigin()}/app`);
      const intNorm = normUrl(r.intendedUrl);
      if (!tab.pinned && !ctx.isLeased(tab.id) && r.hasAppShell && intNorm.startsWith(`${hubNorm}/`) && normUrl(r.url) === hubNorm) {
        bouncedUrls.set(intNorm, now + BOUNCE_COOLDOWN_MS);
        ctx.emitEvent('tab_redirect_bounce_cooled', { intended_url: r.intendedUrl, landed_url: r.url });
        r.intendedUrl = r.url;
      }
      ctx.onLeaseReport(tab.id, r);
      ctx.markDirty();
    }

    function computeStateLabel(tab, r, now) {
      if (r.captchaChallenge || isCaptchaUrl(r.url)) return 'CAPTCHA_HALT';
      if (r.authRequired || isAuthUrl(r.url)) return ctx.getMode() === 'login' ? 'SIGNING_IN' : 'AUTH_REQUIRED';
      if (ctx.getMode() === 'login') return r.hasAppShell ? 'LOGIN_READY' : 'SIGNING_IN';
      if (r.anyPendingCard || r.domState === 'WAITING_APPROVAL' || (r.sidebarPrio >= 2 && (now - r.lastClickTs) >= 25000)) {
        return (now - r.lastClickTs) < 25000 ? 'WAITING_CARD_COMMIT' : 'WAITING_APPROVAL';
      }
      if (!r.isGenerating) return 'WATCHING';
      const idleSec = Math.max(0, Math.round((now - r.lastMutTs) / 1000));
      return r.activeStreams.size > 0 ? `STREAMING (${idleSec}s)` : `REMOTE_THINKING (idle ${idleSec}s/120s)`;
    }

    function updateAuthVerdict(tabs, now) {
      const prevAuth = authState;
      let newestOk = 0, newestAuth = 0, hasPendingRecent = false;
      let anyCap = false, authTrigger = null;
      for (const t of tabs) {
        const r = ensureRec(t.id, t.url, t.title);
        const u = t.url || r.url;
        if (isCaptchaUrl(u) || r.captchaChallenge) anyCap = true;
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

    async function ensurePinnedHub(nonLeased, hubUrl, hubNorm, passiveBudget, staggerMs, now) {
      const atHub = nonLeased.filter((t) => normUrl(t.url) === hubNorm && !ensureRec(t.id, t.url).authRequired);
      const healthyAtHub = atHub.filter((t) => ensureRec(t.id, t.url).hasAppShell);
      const chosen = healthyAtHub.find((t) => t.pinned) || healthyAtHub[0] || atHub.find((t) => t.pinned) || atHub[0];
      if (chosen) {
        lastHubTabId = chosen.id;
        if (!chosen.pinned) await chrome.tabs.update(chosen.id, { pinned: true, autoDiscardable: false }).catch(() => {});
        for (const t of nonLeased) {
          if (t.id !== chosen.id && t.pinned) await chrome.tabs.update(t.id, { pinned: false }).catch(() => {});
        }
        return chosen;
      }
      if (authState === 'AUTH_REQUIRED' || (nonLeased.length > 0 && nonLeased.every((t) => ensureRec(t.id, t.url).authRequired))) {
        return nonLeased[0] || null;
      }
      if ((now - lastTabOpenTs) < staggerMs) return null;
      if (nonLeased.length < passiveBudget) {
        const created = await chrome.tabs.create({ url: hubUrl, pinned: true, active: false }).catch(() => null);
        if (created?.id) {
          lastHubTabId = created.id;
          lastTabOpenTs = now;
          ensureRec(created.id, hubUrl);
          ctx.emitEvent('hub_tab_opened', { url: hubUrl, target_id: String(created.id) });
        }
        return created;
      }
      const victim = nonLeased.find((t) => {
        const r = ensureRec(t.id, t.url);
        return !t.pinned && !r.isGenerating && !r.anyPendingCard && r.activeStreams.size === 0 && !r.captchaChallenge;
      });
      if (victim) {
        lastHubTabId = victim.id;
        markNavigating(victim.id, hubUrl);
        await chrome.tabs.update(victim.id, { url: hubUrl, pinned: true }).catch(() => {});
        lastTabOpenTs = now;
        ctx.emitEvent('hub_tab_opened', { url: hubUrl, target_id: String(victim.id) });
      }
      return victim || null;
    }

    async function checkStallAndReload(tab, r, now) {
      if (!r.isGenerating || r.anyPendingCard || (now - r.lastClickTs) < 25000) return;
      const deadStream = r.activeStreams.size === 0 && r.lastStreamEndTs > 0 && (now - r.lastStreamEndTs) >= DEAD_STREAM_MS && (now - r.lastMutTs) >= DEAD_STREAM_MS;
      const ceiling = r.domState === 'TOOL_RUNNING' ? 600000 : REMOTE_STALL_MS;
      const remoteStall = (now - r.lastMutTs) >= ceiling;
      if (!deadStream && !remoteStall) return;
      r.reloadTimes = r.reloadTimes.filter((ts) => (now - ts) < 3600000);
      if (r.reloadTimes.length >= MAX_RELOADS_PER_HOUR) {
        if (r.stateLabel !== 'RELOAD_BUDGET_PAUSED') {
          ctx.emitDiag('reload_budget_exhausted', 'warn', {
            url: r.url, title: r.title, reason: 'max_reloads_per_hour', snapshot: buildIncidentSnapshot(now)
          });
        }
        r.stateLabel = 'RELOAD_BUDGET_PAUSED';
        return;
      }
      r.reloadTimes.push(now);
      r.lastMutTs = now;
      totalRefreshes += 1;
      markNavigating(tab.id, r.url);
      await chrome.tabs.reload(tab.id).catch(() => {});
      ctx.emitEvent(deadStream ? 'dead_stream_refreshed' : 'remote_stall_refreshed', { url: r.url, title: r.title });
      ctx.markDirty();
    }

    async function syncPassiveWorkers(nonLeased, hubTab, passiveBudget, staggerMs, now) {
      const hubNorm = normUrl(`${ctx.getAppOrigin()}/app`);
      const hubRec = hubTab ? ensureRec(hubTab.id, hubTab.url) : null;
      const links = (hubRec && hubRec.hasAppShell && !hubRec.awaitingNewDocFrom) ? hubRec.sidebarLinks : [];
      const passive = nonLeased.filter((t) => !t.pinned);
      const prioByUrl = new Map(links.map((l) => [normUrl(l.url), Number(l.priority) || 0]));

      for (const t of passive) {
        const r = ensureRec(t.id, t.url);
        const raw = prioByUrl.get(normUrl(r.url)) || 0;
        r.sidebarPrio = raw;
        if (raw >= 2 && !r.anyPendingCard && (now - r.lastClickTs) >= 25000 && (now - r.lastSyncTs) >= 35000) {
          r.lastSyncTs = now;
          chrome.tabs.sendMessage(t.id, { type: 'GAA_SOFT_SYNC_IF_NEEDED', path: new URL(r.url).pathname, force: true })
            .then((res) => {
              if (res && !res.ok && res.reason !== 'cooldown' && res.reason !== 'already_active') {
                ctx.emitDiag('soft_sync_failed', 'warn', { url: r.url, title: r.title, reason: String(res.reason || 'unknown') });
              }
            })
            .catch(() => {
              ctx.emitDiag('soft_sync_failed', 'warn', { url: r.url, title: r.title, reason: 'send_message_failed' });
            });
          ctx.emitEvent('sidebar_flag_soft_synced', { url: r.url, title: r.title });
        }
        await checkStallAndReload(t, r, now);
      }

      for (const [bu, exp] of bouncedUrls.entries()) { if (exp <= now) bouncedUrls.delete(bu); }
      for (const l of links) {
        const nu = normUrl(l.url);
        if ((Number(l.priority) || 0) > 0 && bouncedUrls.has(nu)) {
          const cid = chatIdOf(l.url);
          emitDiagThrottled('pool_open_blocked', 'warn', {
            chat_id: cid, url: l.url, title: l.label || '', reason: 'bounce_cooled'
          }, `block:${cid}:bounce_cooled`, 30000);
        }
      }
      const skip = new Set([hubNorm, ...ctx.getLeasedNormUrls(), ...bouncedUrls.keys()]);
      const desired = links
        .filter((l) => (Number(l.priority) || 0) > 0 && normUrl(l.url) && !skip.has(normUrl(l.url)))
        .slice(0, Math.max(1, passiveBudget - 1));
      const desiredSet = new Set(desired.map((l) => normUrl(l.url)));
      const mounted = new Set();
      for (const t of nonLeased) {
        const r = ensureRec(t.id, t.url);
        if (!r.authRequired) { mounted.add(normUrl(t.url || r.url)); mounted.add(normUrl(r.intendedUrl)); }
      }

      const staggerReady = (now - lastTabOpenTs) >= staggerMs;
      if (!staggerReady) {
        for (const item of desired) {
          if (!mounted.has(normUrl(item.url))) {
            const cid = chatIdOf(item.url);
            emitDiagThrottled('pool_open_blocked', 'warn', {
              chat_id: cid, url: item.url, title: item.label || '', reason: 'stagger_cooldown'
            }, `block:${cid}:stagger_cooldown`, 30000);
          }
        }
      } else {
        for (const item of desired) {
          const nu = normUrl(item.url);
          if (mounted.has(nu)) continue;
          if (nonLeased.length < passiveBudget) {
            const created = await chrome.tabs.create({ url: item.url, active: false, pinned: false }).catch(() => null);
            if (created?.id) {
              lastTabOpenTs = now;
              ensureRec(created.id, item.url, item.label);
              ctx.emitEvent('tab_opened', { url: item.url, label: item.label || '' });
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
            const ha = (ra.lastHotTs > 0 && (now - ra.lastHotTs) < HOT_PIN_MS) ? 1 : 0;
            const hb = (rb.lastHotTs > 0 && (now - rb.lastHotTs) < HOT_PIN_MS) ? 1 : 0;
            return (ha - hb) || (ra.lastHotTs - rb.lastHotTs) || (ra.lastActiveTs - rb.lastActiveTs);
          });
          if (candidates[0]) {
            const vic = candidates[0], vr = ensureRec(vic.id, vic.url), oldUrl = vr.url;
            markNavigating(vic.id, item.url);
            await chrome.tabs.update(vic.id, { url: item.url }).catch(() => {});
            lastTabOpenTs = now;
            ctx.emitEvent('tab_rotated', { old_url: oldUrl, new_url: item.url, label: item.label || '' });
            return;
          }
          const cid = chatIdOf(item.url);
          emitDiagThrottled('pool_open_blocked', 'warn', {
            chat_id: cid, url: item.url, title: item.label || '', reason: 'pool_full_no_victim',
            snapshot: buildIncidentSnapshot(now)
          }, `block:${cid}:pool_full_no_victim`, 30000);
        }
      }

      for (const t of passive) {
        const r = ensureRec(t.id, t.url);
        if ((r.authRequired || isAuthUrl(t.url)) && authOkSince > 0 && (now - authOkSince) >= NON_TASK_GRACE_MS) {
          await chrome.tabs.remove(t.id).catch(() => {});
          byTabId.delete(t.id);
          ctx.emitEvent('stale_auth_tab_closed', { url: r.url, title: r.title });
          return;
        }
        if (r.isTaskChat === false && r.hasAppShell && !r.isGenerating && !r.anyPendingCard && r.sidebarPrio === 0 && !desiredSet.has(normUrl(r.url)) && (now - r.attachedTs) >= NON_TASK_GRACE_MS) {
          await chrome.tabs.remove(t.id).catch(() => {});
          byTabId.delete(t.id);
          ctx.emitEvent('non_task_tab_closed', { url: r.url, title: r.title });
          return;
        }
      }
    }

    async function reconcile() {
      if (reconciling) return;
      reconciling = true;
      try {
        const now = Date.now(), origin = ctx.getAppOrigin();
        const allTabs = await chrome.tabs.query({});
        const managed = allTabs.filter((t) => t.id && isWatchableUrl(t.url || '', origin));
        const liveIds = new Set(managed.map((t) => t.id));
        for (const id of [...byTabId.keys()]) { if (!liveIds.has(id)) byTabId.delete(id); }
        for (const t of managed) {
          if (t.autoDiscardable !== false) chrome.tabs.update(t.id, { autoDiscardable: false }).catch(() => {});
          ensureRec(t.id, t.url, t.title);
        }
        updateAuthVerdict(managed, now);
        if (ctx.getMode() === 'guard' && !captchaHalt) {
          const nonLeased = managed.filter((t) => !ctx.isLeased(t.id));
          const passiveBudget = Math.max(4, ctx.getMaxTabs());
          const staggerMs = Math.max(200, ctx.getTabStaggerSec() * 1000);
          const hubUrl = `${origin}/app`, hubNorm = normUrl(hubUrl);
          const hubTab = await ensurePinnedHub(nonLeased, hubUrl, hubNorm, passiveBudget, staggerMs, now);
          if (hubTab?.id && (now - Math.max(ensureRec(hubTab.id, hubTab.url).sampleTs, lastHubNudgeTs)) >= 8000) {
            lastHubNudgeTs = now;
            chrome.tabs.sendMessage(hubTab.id, { type: 'GAUTO_PUSH_NOW' })
              .then((res) => { if (res?.report) onContentReport(hubTab, '', res.report); })
              .catch(() => ctx.ensureTabInjected(hubTab.id));
          }
          if (authState === 'OK') {
            await syncPassiveWorkers(nonLeased, hubTab, passiveBudget, staggerMs, now);
          }
        }
      } finally {
        reconciling = false;
      }
    }

    async function buildSummary() {
      const now = Date.now(), origin = ctx.getAppOrigin();
      const allTabs = await chrome.tabs.query({});
      const managed = allTabs.filter((t) => t.id && isWatchableUrl(t.url || '', origin));
      const tabsDto = managed.map((t) => {
        const r = ensureRec(t.id, t.url, t.title);
        const leaseId = ctx.getLeaseIdForTab(t.id);
        const role = leaseId ? 'LEASED' : (t.pinned ? 'HUB' : 'PASSIVE');
        r.stateLabel = computeStateLabel(t, r, now);
        return {
          url: t.url || r.url, intended_url: r.intendedUrl || t.url || r.url,
          title: t.title || r.title || '', is_hub: role === 'HUB', role,
          lease_id: leaseId || null, state: r.stateLabel, dom_state: r.domState,
          is_task_chat: Boolean(r.isTaskChat), active_streams: r.activeStreams.size,
          bytes_rx: 0, quiet_sec: null,
          ...(role === 'HUB' ? {
            sample_age_s: r.sampleTs ? Math.round((now - r.sampleTs) / 1000) : null,
            sidebar_total: r.sidebarLinks.length,
            sidebar_hot: r.sidebarLinks.filter((l) => l.priority > 0).slice(0, 5)
          } : {})
        };
      });
      return {
        auth_state: authState, captcha_halt: captchaHalt,
        active_leases: ctx.getActiveLeaseCount(),
        last_activity_ts: ctx.getLastActivitySec(),
        total_approved: ctx.getTotalApproved(),
        total_refreshes: totalRefreshes,
        tabs: tabsDto
      };
    }

    return {
      normUrl, isCaptchaUrl, ensureRec, getRec: (id) => byTabId.get(id),
      markNavigating, onStreamStart, onStreamEnd, onContentReport,
      noteClick: (id) => { const r = byTabId.get(id); if (r) r.lastClickTs = r.lastActiveTs = r.lastHotTs = Date.now(); },
      setSeedRefreshes: (n) => { if (n > totalRefreshes) totalRefreshes = n; },
      getAuthState: () => authState, isCaptchaHalt: () => captchaHalt, getHubTabId: () => lastHubTabId,
      buildIncidentSnapshot, reconcile, buildSummary
    };
  }

  self.GautoPool = { createPoolController, normUrl, isCaptchaUrl };
})();
