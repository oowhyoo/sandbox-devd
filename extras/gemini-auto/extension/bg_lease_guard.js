(() => {
  'use strict';

  const CHAT_PATH_RE = /\/app\/([A-Za-z0-9_-]+)(?:\/?$|\?|#)/;
  const UPLOAD_ROOT_PREFIX = '/data/state/uploads/';

  function makeRpcError(httpStatus, code, message) {
    const err = new Error(message || code);
    err.httpStatus = httpStatus;
    err.code = code;
    return err;
  }

  function extractChatId(raw) {
    const m = CHAT_PATH_RE.exec(String(raw || ''));
    return m ? m[1] : '';
  }

  function isCanonicalChatUrl(raw) {
    return Boolean(extractChatId(raw));
  }

  function normBaseUrl(raw) {
    return String(raw || '').split('#')[0].split('?')[0].replace(/\/+$/, '');
  }

  function isBareAppUrl(raw, appOrigin) {
    const base = normBaseUrl(raw);
    const hub = normBaseUrl(`${String(appOrigin || 'https://gemini.google.com')}/app`);
    return Boolean(base) && base === hub;
  }

  function mergeChatUrl(cur, next) {
    const a = String(cur || '').trim();
    const b = String(next || '').trim();
    if (isCanonicalChatUrl(a)) return a;
    if (isCanonicalChatUrl(b)) return b;
    return b || a;
  }

  function normalizeChatUrl(raw, origin) {
    let parsed;
    try {
      parsed = new URL(String(raw || '').trim());
    } catch (_) {
      throw makeRpcError(400, 'ERR_INVALID_CHAT_URL', `invalid chat_url: ${raw}`);
    }
    if (parsed.origin !== origin) {
      throw makeRpcError(400, 'ERR_INVALID_CHAT_URL', `chat_url origin must be ${origin}`);
    }
    const m = /^\/app\/([A-Za-z0-9_-]+)\/?$/.exec(parsed.pathname);
    if (!m) {
      throw makeRpcError(400, 'ERR_INVALID_CHAT_URL', `chat_url path must be /app/<id>: ${parsed.pathname}`);
    }
    return `${origin}/app/${m[1]}`;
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

  function detectLeaseDrift(leaseChatUrl, liveUrl) {
    const expectedChatId = extractChatId(leaseChatUrl);
    const live = String(liveUrl || '').trim();
    const actualChatId = extractChatId(live);
    if (!expectedChatId || !live || expectedChatId === actualChatId) {
      return { drifted: false, expectedChatId, actualChatId, bareApp: false };
    }
    return { drifted: true, expectedChatId, actualChatId, bareApp: isBareAppUrl(live) };
  }

  function checkActuationUrl(liveUrl, opts = {}) {
    const { mode = 'send', expectedUrl = '', appOrigin = 'https://gemini.google.com' } = opts;
    if (mode === 'create') {
      if (isBareAppUrl(liveUrl, appOrigin)) return { ok: true, expectedChatId: '', actualChatId: '' };
      return {
        ok: false,
        code: 'ERR_LEASE_URL_MISMATCH',
        reason: `create_lease_tab_not_bare_app:${String(liveUrl || '')}`,
        expectedChatId: '',
        actualChatId: extractChatId(liveUrl)
      };
    }
    const expectedChatId = extractChatId(expectedUrl);
    if (!expectedChatId) {
      return {
        ok: false,
        code: 'ERR_LEASE_URL_MISMATCH',
        reason: `send_turn_missing_canonical_lease_url:${String(expectedUrl || '')}`,
        expectedChatId: '',
        actualChatId: extractChatId(liveUrl)
      };
    }
    const actualChatId = extractChatId(liveUrl);
    if (actualChatId !== expectedChatId) {
      return {
        ok: false,
        code: 'ERR_LEASE_URL_MISMATCH',
        reason: `send_turn_url_drift:expected=${expectedChatId},actual=${actualChatId || 'bare_or_other'}`,
        expectedChatId,
        actualChatId
      };
    }
    return { ok: true, expectedChatId, actualChatId };
  }

  const CREATE_DRIFT_GRACE_MS = 5000;
  const SOFT_SYNC_DRIFT_GRACE_MS = 4000;

  function noteLeaseDrift(ctx, persistLeases, lid, lease, tabId, liveUrl) {
    const d = detectLeaseDrift(lease.chatUrl, liveUrl);
    if (!d.drifted) return false;
    const now = Date.now();
    if (d.bareApp) {
      const inCreateGrace = lease.turnSeq === 1 && (now - (Number(lease.createdAt) || 0)) < CREATE_DRIFT_GRACE_MS;
      const lastSyncTs = Number(ctx.getPoolRec?.(tabId)?.lastSyncTs) || 0;
      const inSoftSyncGrace = lastSyncTs > 0 && (now - lastSyncTs) < SOFT_SYNC_DRIFT_GRACE_MS;
      if (inCreateGrace || inSoftSyncGrace) return true;
    }
    const canHeal = d.bareApp && isCanonicalChatUrl(lease.chatUrl) && !lease.dispatching
      && (Number(lease.driftHealCount) || 0) < 2
      && (now - (Number(lease.lastDriftHealTs) || 0)) >= 15000;
    if (!lease.drifted || canHeal) {
      lease.drifted = true;
      if (canHeal) {
        lease.driftHealCount = (Number(lease.driftHealCount) || 0) + 1;
        lease.lastDriftHealTs = now;
        if (chrome?.tabs?.update) chrome.tabs.update(tabId, { url: lease.chatUrl }).catch(() => {});
      }
      ctx.emitDiag?.('lease_tab_drifted', 'warn', {
        lease_id: lid, tab_id: tabId, expected_url: lease.chatUrl, actual_url: String(liveUrl || ''),
        bare_app: d.bareApp, auto_heal: canHeal
      });
      persistLeases();
      ctx.markDirty();
    }
    return true;
  }

  async function healBareAppBeforeSend(ctx, tabId, leaseId, expectedUrl, deadlineMs, sleepFn) {
    const expectedChatId = extractChatId(expectedUrl);
    if (!expectedChatId || !chrome?.tabs?.get || !chrome?.tabs?.update) return false;
    const live = await chrome.tabs.get(tabId).catch(() => null);
    if (!live || !isBareAppUrl(live.url || '', ctx.getAppOrigin())) return false;
    ctx.emitDiag?.('lease_send_bare_app_heal', 'info', {
      lease_id: leaseId, tab_id: tabId, expected_url: expectedUrl, actual_url: String(live.url || '')
    });
    await chrome.tabs.update(tabId, { url: expectedUrl }).catch(() => {});
    const maxEnd = Date.now() + 12000;
    const end = deadlineMs ? Math.min(maxEnd, deadlineMs) : maxEnd;
    while (Date.now() < end) {
      await sleepFn(200);
      const cur = await chrome.tabs.get(tabId).catch(() => null);
      if (extractChatId(cur?.url || '') === expectedChatId && cur?.status !== 'loading') return true;
    }
    return true;
  }

  async function assertTabMatchesLease(ctx, tabId, leaseId, mode, expectedUrl, title) {
    const live = await chrome.tabs.get(tabId).catch(() => null);
    const chk = checkActuationUrl(live?.url || '', { mode, expectedUrl, appOrigin: ctx.getAppOrigin() });
    if (!chk.ok) {
      ctx.emitDiag?.('wrong_session_inject_blocked', 'error', {
        lease_id: leaseId, tab_id: tabId, mode,
        expected_url: String(expectedUrl || ''), actual_url: String(live?.url || ''),
        title: String(title || ''), reason: chk.reason
      });
      throw makeRpcError(409, 'ERR_LEASE_URL_MISMATCH', chk.reason);
    }
    return chk;
  }

  function shouldBlockTurnComplete(lease, rec) {
    if (!lease || !rec || lease.turnSeq < 1) return false;
    if (rec.url) {
      const liveChatId = extractChatId(rec.url);
      const expectedChatId = extractChatId(lease.chatUrl);
      if (!liveChatId || (expectedChatId && liveChatId !== expectedChatId)) return true;
    }
    return Number(rec.respCount || 0) <= Number(lease.baselineRespCount || 0) && !(rec.latestResponse || '').trim();
  }

  function raceMs(promise, ms, label = 'TAB_MSG_TIMEOUT') {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(label)), Math.max(1, ms));
      Promise.resolve(promise).then(
        (val) => { clearTimeout(timer); resolve(val); },
        (err) => { clearTimeout(timer); reject(err); }
      );
    });
  }

  self.GautoLeaseGuard = {
    raceMs,
    extractChatId,
    isCanonicalChatUrl,
    isBareAppUrl,
    mergeChatUrl,
    normalizeChatUrl,
    validateUploadFiles,
    detectLeaseDrift,
    checkActuationUrl,
    noteLeaseDrift,
    healBareAppBeforeSend,
    assertTabMatchesLease,
    shouldBlockTurnComplete
  };
})();
