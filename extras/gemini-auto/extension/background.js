const DEFAULT_SETTINGS = {
  enabled: true,
  delayMs: 200,
  onlyCommandCards: false,
  useTrustedFallback: true,
  preventDiscard: true,
  notifyOnComplete: true,
  notifyMinSec: 5
};

const MAX_LOGS = 30;
const CONTENT_FILES = ["reflex_core.js", "content.js", "notifier.js"];
const debuggerBusy = new Set();
let logWriteQueue = Promise.resolve();

async function getState() {
  const data = await chrome.storage.local.get({
    settings: DEFAULT_SETTINGS,
    totalApproved: 0,
    logs: []
  });
  return {
    settings: { ...DEFAULT_SETTINGS, ...(data.settings || {}) },
    totalApproved: data.totalApproved || 0,
    logs: Array.isArray(data.logs) ? data.logs : []
  };
}

async function updateBadge() {
  const { settings, totalApproved } = await getState();
  if (!settings.enabled) {
    await chrome.action.setBadgeText({ text: "OFF" });
    await chrome.action.setBadgeBackgroundColor({ color: "#64748b" });
  } else {
    const label = totalApproved > 0 ? String(totalApproved) : "ON";
    await chrome.action.setBadgeText({ text: label });
    await chrome.action.setBadgeBackgroundColor({ color: "#10b981" });
  }
}

async function protectAndInjectAllTabs(injectScript = false) {
  const { settings } = await getState();
  const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  for (const tab of tabs) {
    if (!tab.id) continue;
    if (settings.preventDiscard) {
      chrome.tabs.update(tab.id, { autoDiscardable: false }).catch(() => {});
    }
    if (injectScript) {
      chrome.scripting.executeScript({ target: { tabId: tab.id }, files: CONTENT_FILES }).catch(() => {});
    }
  }
}

async function broadcastScan(reason = "manual") {
  const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  let notified = 0;
  for (const tab of tabs) {
    if (!tab.id) continue;
    try {
      await chrome.tabs.sendMessage(tab.id, { type: "GAA_SCAN", reason });
      notified++;
    } catch (_) {
      try {
        await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: CONTENT_FILES });
        notified++;
      } catch (_) {}
    }
  }
  return { totalTabs: tabs.length, notified };
}

function appendLog(entry) {
  logWriteQueue = logWriteQueue
    .then(async () => {
      const { totalApproved, logs } = await getState();
      await chrome.storage.local.set({
        totalApproved: totalApproved + 1,
        logs: [entry, ...logs].slice(0, MAX_LOGS)
      });
      await updateBadge();
    })
    .catch(() => {});
  return logWriteQueue;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function clearNotificationsForTab(tabId) {
  if (!tabId || !chrome.notifications?.getAll) return;
  const all = await chrome.notifications.getAll();
  const prefix = `gaa-alert-${tabId}-`;
  for (const id of Object.keys(all || {})) {
    if (id.startsWith(prefix)) {
      await chrome.notifications.clear(id).catch(() => {});
    }
  }
}

async function raiseTaskAlert(tab, msg) {
  if (!tab?.id) return { ok: false, reason: "no_tab" };
  await clearNotificationsForTab(tab.id);
  const isWarn = msg.kind === "attention";
  const pageTitle = (msg.pageTitle || tab.title || "Gemini").slice(0, 60);
  const title = isWarn ? "Gemini 需要手动确认" : "Gemini 任务已完成";
  const body = isWarn
    ? `${msg.reason || "自动审批未生效"}${msg.snippet ? `\n${msg.snippet}` : ""}`
    : `${pageTitle}${msg.durationSec ? `（耗时约 ${msg.durationSec} 秒）` : ""}`;

  const notifId = `gaa-alert-${tab.id}-${tab.windowId || 0}-${Date.now()}`;
  await chrome.notifications.create(notifId, {
    type: "basic",
    iconUrl: "icons/icon128.png",
    title,
    message: body,
    silent: true,
    requireInteraction: true,
    priority: 2
  });

  if (tab.windowId) {
    chrome.windows.update(tab.windowId, { drawAttention: true }).catch(() => {});
  }
  return { ok: true, notifId };
}

async function performTrustedClick(tabId, uid) {
  if (!tabId || debuggerBusy.has(tabId)) {
    return { ok: false, reason: "busy_or_no_tab" };
  }
  debuggerBusy.add(tabId);
  const target = { tabId };
  let attached = false;
  try {
    await chrome.debugger.attach(target, "1.3");
    attached = true;

    const sel = JSON.stringify(`[data-gaa-uid="${uid}"]`);
    const prepExpr = `(() => {
      const el = document.querySelector(${sel});
      if (!el || !el.isConnected || el.disabled || el.getAttribute('aria-disabled') === 'true') return null;
      const host = el.closest('gem-button');
      if (host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true')) return null;
      el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return null;
      return { x: Math.max(1, Math.round(r.left + r.width / 2)), y: Math.max(1, Math.round(r.top + r.height / 2)) };
    })()`;

    const evalRes = await chrome.debugger.sendCommand(target, "Runtime.evaluate", {
      expression: prepExpr,
      returnByValue: true
    });
    const pt = evalRes?.result?.value;
    if (!pt) {
      return { ok: false, reason: "button_gone_or_hidden" };
    }

    for (const pkt of [
      { type: "mouseMoved", x: pt.x, y: pt.y, button: "none" },
      { type: "mousePressed", x: pt.x, y: pt.y, button: "left", buttons: 1, clickCount: 1 },
      { type: "mouseReleased", x: pt.x, y: pt.y, button: "left", buttons: 0, clickCount: 1 }
    ]) {
      await chrome.debugger.sendCommand(target, "Input.dispatchMouseEvent", pkt);
    }

    await sleep(250);
    const verifyExpr = `(() => {
      const el = document.querySelector(${sel});
      if (!el || !el.isConnected || el.disabled || el.getAttribute('aria-disabled') === 'true') return true;
      const host = el.closest('gem-button');
      if (host && (host.classList.contains('gem-button-disabled') || host.getAttribute('aria-disabled') === 'true')) return true;
      const r = el.getBoundingClientRect();
      return r.width <= 0 || r.height <= 0;
    })()`;
    const verRes = await chrome.debugger.sendCommand(target, "Runtime.evaluate", {
      expression: verifyExpr,
      returnByValue: true
    });
    return Boolean(verRes?.result?.value) ? { ok: true, point: pt } : { ok: false, reason: "click_unverified" };
  } catch (err) {
    return { ok: false, reason: String(err?.message || err) };
  } finally {
    if (attached) {
      try {
        await chrome.debugger.detach(target);
      } catch (_) {}
    }
    debuggerBusy.delete(tabId);
  }
}

function parseSuspendedGeminiUrl(rawUrl) {
  if (!rawUrl || !rawUrl.startsWith("chrome-extension://") || !rawUrl.includes("suspended")) {
    return null;
  }
  try {
    const u = new URL(rawUrl);
    const targetUrl = u.searchParams.get("url") || u.searchParams.get("uri") || "";
    if (targetUrl.startsWith("https://gemini.google.com/")) {
      return targetUrl;
    }
  } catch (_) {}
  return null;
}

async function getTabsOverview() {
  const allTabs = await chrome.tabs.query({});
  const liveTabs = [];
  const suspendedTabs = [];
  for (const t of allTabs) {
    const url = t.url || "";
    if (url.startsWith("https://gemini.google.com/")) {
      liveTabs.push({ id: t.id, windowId: t.windowId, title: t.title || url, url, active: t.active });
    } else {
      const orig = parseSuspendedGeminiUrl(url);
      if (orig) {
        suspendedTabs.push({ id: t.id, windowId: t.windowId, title: t.title || orig, originalUrl: orig });
      }
    }
  }
  return { liveTabs, suspendedTabs };
}

chrome.runtime.onInstalled.addListener(async () => {
  const current = await chrome.storage.local.get("settings");
  if (!current.settings) {
    await chrome.storage.local.set({ settings: DEFAULT_SETTINGS, totalApproved: 0, logs: [] });
  }
  chrome.alarms.create("gaa-heartbeat", { periodInMinutes: 0.5 });
  await updateBadge();
  await protectAndInjectAllTabs(true);
});

chrome.runtime.onStartup.addListener(async () => {
  chrome.alarms.create("gaa-heartbeat", { periodInMinutes: 0.5 });
  await updateBadge();
  await protectAndInjectAllTabs(true);
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "gaa-heartbeat") {
    const { settings } = await getState();
    if (settings.enabled) {
      await protectAndInjectAllTabs(false);
      await broadcastScan("alarm");
    }
  }
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && (changes.settings || changes.totalApproved)) {
    updateBadge();
  }
});

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  const url = tab?.url || "";
  if (!url.startsWith("https://gemini.google.com/")) return;
  const { settings } = await getState();
  if (settings.preventDiscard && tab.autoDiscardable !== false) {
    chrome.tabs.update(tabId, { autoDiscardable: false }).catch(() => {});
  }
  if (settings.enabled && (changeInfo.status === "complete" || changeInfo.title)) {
    chrome.tabs.sendMessage(tabId, { type: "GAA_SCAN", reason: "tabUpdated" }).catch(() => {});
  }
});

chrome.tabs.onActivated.addListener(async ({ tabId, windowId }) => {
  await clearNotificationsForTab(tabId).catch(() => {});
  if (windowId) chrome.windows.update(windowId, { drawAttention: false }).catch(() => {});
  chrome.tabs.sendMessage(tabId, { type: "GAA_DISMISS_ALERT" }).catch(() => {});
});

chrome.tabs.onRemoved.addListener((tabId) => {
  clearNotificationsForTab(tabId).catch(() => {});
});

chrome.notifications.onClicked.addListener(async (notifId) => {
  const parts = String(notifId || "").split("-");
  if (parts.length >= 4 && parts[0] === "gaa" && parts[1] === "alert") {
    const tabId = Number(parts[2]);
    const windowId = Number(parts[3]);
    if (windowId > 0) {
      await chrome.windows.update(windowId, { focused: true, drawAttention: false }).catch(() => {});
    }
    if (tabId > 0) {
      await chrome.tabs.update(tabId, { active: true }).catch(() => {});
      await chrome.tabs.sendMessage(tabId, { type: "GAA_DISMISS_ALERT" }).catch(() => {});
    }
  }
  await chrome.notifications.clear(notifId).catch(() => {});
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    if (msg?.type === "GAA_RECORD_CLICK") {
      await appendLog({
        ts: Date.now(),
        tabId: sender?.tab?.id || null,
        tabTitle: sender?.tab?.title || msg.pageTitle || "Gemini",
        url: sender?.tab?.url || msg.url || "",
        buttonText: msg.buttonText || "",
        mode: msg.mode || "DOM",
        snippet: (msg.snippet || "").slice(0, 140)
      });
      sendResponse({ ok: true });
      return;
    }

    if (msg?.type === "GAA_TRUSTED_CLICK") {
      const tabId = sender?.tab?.id;
      const res = await performTrustedClick(tabId, msg.uid);
      if (res.ok) {
        await appendLog({
          ts: Date.now(),
          tabId,
          tabTitle: sender?.tab?.title || "Gemini",
          url: sender?.tab?.url || "",
          buttonText: msg.buttonText || "",
          mode: "CDP-Trusted",
          snippet: (msg.snippet || "").slice(0, 140)
        });
      }
      sendResponse(res);
      return;
    }

    if (msg?.type === "GAA_TASK_ALERT") {
      sendResponse(await raiseTaskAlert(sender?.tab, msg));
      return;
    }

    if (msg?.type === "GAA_CLEAR_ALERT") {
      const tab = sender?.tab;
      if (tab?.id) await clearNotificationsForTab(tab.id);
      if (tab?.windowId) chrome.windows.update(tab.windowId, { drawAttention: false }).catch(() => {});
      sendResponse({ ok: true });
      return;
    }

    if (msg?.type === "GAA_SCAN_ALL_NOW") {
      sendResponse({ ok: true, ...(await broadcastScan("popup")) });
      return;
    }

    if (msg?.type === "GAA_GET_OVERVIEW") {
      sendResponse({ ok: true, ...(await getState()), ...(await getTabsOverview()) });
      return;
    }

    if (msg?.type === "GAA_WAKE_SUSPENDED") {
      const { suspendedTabs } = await getTabsOverview();
      for (const st of suspendedTabs) {
        if (st.id && st.originalUrl) {
          await chrome.tabs.update(st.id, { url: st.originalUrl }).catch(() => {});
        }
      }
      sendResponse({ ok: true, woken: suspendedTabs.length });
      return;
    }

    if (msg?.type === "GAA_CLEAR_LOGS") {
      logWriteQueue = logWriteQueue
        .then(async () => {
          await chrome.storage.local.set({ totalApproved: 0, logs: [] });
          await updateBadge();
        })
        .catch(() => {});
      await logWriteQueue;
      sendResponse({ ok: true });
      return;
    }

    sendResponse({ ok: false, reason: "unknown_message" });
  })();
  return true;
});
