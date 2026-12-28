(() => {
  'use strict';

  const PERIODIC_MS = 60000;
  const DELTA_COOLDOWN_MS = 10000;
  const CHAT_PATH_RE = /\/app\/([a-zA-Z0-9_-]{4,})/;
  const ROLE_KEYS = ['leased', 'warm', 'passive', 'history', 'usage', 'orphan_hub', 'blank', 'auth', 'other'];
  const MANAGED_ROLES = new Set(['leased', 'warm', 'passive', 'history', 'usage', 'orphan_hub']);

  function extractChatId(url) {
    const m = CHAT_PATH_RE.exec(String(url || ''));
    return m ? m[1] : '';
  }

  function classifyUrlKind(url, appOrigin = 'https://gemini.google.com') {
    const raw = String(url || '').trim();
    const low = raw.toLowerCase();
    if (!low || low.startsWith('about:blank') || low.startsWith('chrome://newtab')) return 'blank';
    if (low.includes('accounts.google.com') || low.includes('accounts.youtube.com')) return 'auth';
    try {
      const parsed = new URL(raw);
      const originHost = new URL(appOrigin).host;
      if (parsed.host === originHost || parsed.host === 'gemini.google.com') {
        if (CHAT_PATH_RE.test(parsed.pathname)) return 'chat';
        const p = parsed.pathname.replace(/\/+$/, '');
        if (p === '/app' || p === '') return 'hub';
      }
    } catch (_) {}
    return 'other';
  }

  function sanitizeHost(url) {
    const raw = String(url || '').trim();
    const low = raw.toLowerCase();
    if (!low) return 'about:blank';
    if (low.startsWith('about:')) return low.split(/[?#]/, 1)[0].slice(0, 32);
    if (low.startsWith('chrome://') || low.startsWith('chrome-extension://')) {
      try {
        const u = new URL(low);
        return `${u.protocol}//${u.host}`.slice(0, 64);
      } catch (_) {
        return low.split('/', 3).join('/').slice(0, 64);
      }
    }
    try {
      const u = new URL(raw);
      return (u.hostname || u.protocol.replace(/:$/, '') || 'other').toLowerCase().slice(0, 64);
    } catch (_) {
      return 'other';
    }
  }

  function roleBucketToUpper(bucket) {
    if (bucket === 'orphan_hub') return 'ORPHAN';
    if (bucket === 'other') return 'EXTERNAL';
    return String(bucket || 'EXTERNAL').toUpperCase();
  }

  function resolveTabBucket(tab, ctx, urlKind) {
    const id = tab?.id;
    if (id && ctx.isUsageTab && ctx.isUsageTab(id)) return 'usage';
    if (id && ctx.isHistoryOnlyTab && ctx.isHistoryOnlyTab(id)) return 'history';
    if (id && ctx.getLeaseIdForTab && ctx.getLeaseIdForTab(id)) return 'leased';
    if (id && ctx.isWarmTab && ctx.isWarmTab(id)) return 'warm';
    if (urlKind === 'blank') return 'blank';
    if (urlKind === 'auth') return 'auth';
    if (urlKind === 'chat') return 'passive';
    if (urlKind === 'hub') {
      const hubId = ctx.getHubTabId ? ctx.getHubTabId() : 0;
      return (id && id === hubId) || tab?.pinned ? 'passive' : 'orphan_hub';
    }
    return 'other';
  }

  function createTabTelemetry(ctx) {
    const tabMeta = new Map();
    let lastPeriodicSentAt = 0;
    let lastDeltaSentAt = 0;
    let lastTotal = -1;
    let lastEmpty = -1;

    function getOriginUrl() {
      return ctx.getAppOrigin ? ctx.getAppOrigin() : 'https://gemini.google.com';
    }

    function ensureMeta(tabId, defaults = {}, now = Date.now()) {
      let m = tabMeta.get(tabId);
      const url = defaults.url || '';
      const urlKind = defaults.urlKind || (url ? classifyUrlKind(url, getOriginUrl()) : (m?.urlKind || 'other'));
      const chatId = extractChatId(url) || m?.chatId || '';
      if (!m) {
        m = {
          createdAt: now,
          lastActiveAt: now,
          role: defaults.role || 'EXTERNAL',
          origin: defaults.origin || 'external',
          urlKind,
          hadChat: Boolean(chatId),
          chatId,
          closedEmitted: false
        };
        tabMeta.set(tabId, m);
      } else {
        if (defaults.role) m.role = defaults.role;
        if (defaults.origin) m.origin = defaults.origin;
        if (url) m.urlKind = urlKind;
        if (chatId) {
          m.hadChat = true;
          m.chatId = chatId;
        }
        if (defaults.active) m.lastActiveAt = now;
      }
      return m;
    }

    function noteCreated(tabId, opts = {}) {
      if (!tabId) return null;
      const now = Date.now();
      const url = opts.url || '';
      const urlKind = classifyUrlKind(url, getOriginUrl());
      const role = opts.role || 'EXTERNAL';
      const origin = opts.origin || 'external';
      const m = ensureMeta(tabId, { role, origin, url, urlKind, active: true }, now);
      m.createdAt = now;
      m.lastActiveAt = now;
      m.closedEmitted = false;
      if (opts.eventKind && ctx.emitEvent) {
        ctx.emitEvent(opts.eventKind, {
          ...(opts.extraFields || {}),
          tab_id: tabId,
          role: m.role,
          origin: m.origin,
          url_kind: m.urlKind
        });
      }
      return m;
    }

    function noteTransition(tabId, opts = {}) {
      if (!tabId) return null;
      return ensureMeta(tabId, opts, Date.now());
    }

    function noteActivity(tabId, url = '') {
      if (!tabId) return;
      ensureMeta(tabId, { url, active: true }, Date.now());
    }

    function noteClosed(tabId, opts = {}) {
      if (!tabId) return null;
      const now = Date.now();
      const m = ensureMeta(tabId, { role: opts.role, origin: opts.origin, url: opts.url }, now);
      if (m.closedEmitted && opts.dedupe !== false) return m;
      m.closedEmitted = true;
      const ageSec = Math.max(0, Math.round((now - m.createdAt) / 1000));
      const idleSec = opts.idleSec !== undefined
        ? Math.max(0, Math.round(Number(opts.idleSec) || 0))
        : Math.max(0, Math.round((now - m.lastActiveAt) / 1000));
      const fields = {
        ...(opts.extraFields || {}),
        tab_id: tabId,
        role: opts.role || m.role,
        origin: opts.origin || m.origin,
        age_s: ageSec,
        idle_s: idleSec,
        had_chat: Boolean(m.hadChat),
        close_reason: opts.closeReason || 'external_closed'
      };
      if (opts.eventKind && ctx.emitEvent) ctx.emitEvent(opts.eventKind, fields);
      return fields;
    }

    function onTabRemoved(tabId) {
      if (!tabId) return false;
      const m = tabMeta.get(tabId);
      tabMeta.delete(tabId);
      if (m && m.closedEmitted) return false;
      const now = Date.now();
      const ageSec = m ? Math.max(0, Math.round((now - m.createdAt) / 1000)) : 0;
      const idleSec = m ? Math.max(0, Math.round((now - m.lastActiveAt) / 1000)) : 0;
      if (ctx.emitEvent) {
        ctx.emitEvent('external_tab_closed', {
          tab_id: tabId,
          role: m ? m.role : 'EXTERNAL',
          origin: m ? m.origin : 'external',
          age_s: ageSec,
          idle_s: idleSec,
          had_chat: Boolean(m && m.hadChat),
          close_reason: 'external_closed'
        });
      }
      return true;
    }

    function summarizeTabInto(tab, acc, now) {
      const urlKind = classifyUrlKind(tab.url || '', getOriginUrl());
      const bucket = resolveTabBucket(tab, ctx, urlKind);
      const m = ensureMeta(tab.id, { role: roleBucketToUpper(bucket), url: tab.url || '', urlKind }, now);
      const rec = ctx.getPoolRec ? ctx.getPoolRec(tab.id) : null;
      if (rec?.isGenerating || tab.active) m.lastActiveAt = now;
      acc.by_role[bucket] += 1;
      if (MANAGED_ROLES.has(bucket)) {
        acc.managed += 1;
      } else {
        acc.unmanaged += 1;
        const hk = sanitizeHost(tab.url || '');
        acc.unmanaged_hosts[hk] = (acc.unmanaged_hosts[hk] || 0) + 1;
      }
      if (urlKind !== 'chat' && bucket !== 'leased' && !rec?.isGenerating) acc.empty_count += 1;
      const idleS = Math.max(0, Math.round((now - m.lastActiveAt) / 1000));
      if (idleS >= 60) acc.idle_over_60s += 1;
      if (idleS >= 180) acc.idle_over_180s += 1;
      if (idleS > acc.max_idle_s) acc.max_idle_s = idleS;
      if (tab.discarded === true) acc.discarded += 1;
    }

    async function buildSnapshot(now = Date.now()) {
      const tabs = await chrome.tabs.query({}).catch(() => []);
      const byRole = {};
      for (const k of ROLE_KEYS) byRole[k] = 0;
      const acc = {
        total: tabs.length,
        managed: 0,
        unmanaged: 0,
        by_role: byRole,
        empty_count: 0,
        idle_over_60s: 0,
        idle_over_180s: 0,
        max_idle_s: 0,
        discarded: 0,
        unmanaged_hosts: {}
      };
      for (const t of tabs) summarizeTabInto(t, acc, now);
      return acc;
    }

    async function emitTelemetryFrame(reason, snap) {
      if (!ctx.sendTabTelemetry) return false;
      ctx.sendTabTelemetry({
        type: 'TAB_TELEMETRY',
        sample_reason: reason,
        ext_version: ctx.getExtVersion ? ctx.getExtVersion() : '',
        tabs: snap
      });
      lastTotal = snap.total;
      lastEmpty = snap.empty_count;
      return true;
    }

    async function maybeSample(now = Date.now(), forcePeriodic = false) {
      if (ctx.isWsConnected && !ctx.isWsConnected()) return null;
      const periodicDue = forcePeriodic || (now - lastPeriodicSentAt) >= PERIODIC_MS;
      const deltaAllowed = (now - lastDeltaSentAt) >= DELTA_COOLDOWN_MS;
      if (!periodicDue && !deltaAllowed) return null;
      const snap = await buildSnapshot(now);
      if (periodicDue) {
        lastPeriodicSentAt = now;
        lastDeltaSentAt = now;
        await emitTelemetryFrame('periodic', snap);
        return { reason: 'periodic', tabs: snap };
      }
      if (lastTotal !== -1 && (snap.total !== lastTotal || snap.empty_count !== lastEmpty)) {
        lastDeltaSentAt = now;
        await emitTelemetryFrame('tab_delta', snap);
        return { reason: 'tab_delta', tabs: snap };
      }
      return null;
    }

    return {
      noteCreated,
      noteTransition,
      noteActivity,
      noteClosed,
      onTabRemoved,
      buildSnapshot,
      maybeSample,
      getMeta: (tabId) => tabMeta.get(tabId) || null
    };
  }

  self.GautoTabTelemetry = {
    createTabTelemetry,
    classifyUrlKind,
    sanitizeHost,
    extractChatId
  };
})();
