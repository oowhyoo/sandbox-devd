const chkEnabled = document.getElementById("chkEnabled");
const chkNotify = document.getElementById("chkNotify");
const chkTrusted = document.getElementById("chkTrusted");
const chkOnlyCmd = document.getElementById("chkOnlyCmd");
const chkPreventDiscard = document.getElementById("chkPreventDiscard");
const selDelay = document.getElementById("selDelay");
const statusDot = document.getElementById("statusDot");
const extVer = document.getElementById("extVer");
const updateBanner = document.getElementById("updateBanner");
const valApproved = document.getElementById("valApproved");
const valLiveTabs = document.getElementById("valLiveTabs");
const suspendedBanner = document.getElementById("suspendedBanner");
const suspendedCount = document.getElementById("suspendedCount");
const btnWakeSuspended = document.getElementById("btnWakeSuspended");
const btnScanAll = document.getElementById("btnScanAll");
const btnTestAlert = document.getElementById("btnTestAlert");
const btnInspect = document.getElementById("btnInspect");
const btnClearLogs = document.getElementById("btnClearLogs");
const logList = document.getElementById("logList");
const diagOut = document.getElementById("diagOut");

let currentSettings = {};

function formatTime(ts) {
  const d = new Date(ts);
  return d.toLocaleTimeString("zh-CN", { hour12: false });
}

function parseSemver(v) {
  return String(v || "0.0.0").split(".").map((n) => Number.parseInt(n, 10) || 0);
}

function isVersionNewer(diskVer, memVer) {
  const a = parseSemver(diskVer);
  const b = parseSemver(memVer);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) > (b[i] || 0);
  }
  return false;
}

async function checkDiskVersionUpdate() {
  const memVer = chrome.runtime.getManifest()?.version || "0.0.0";
  if (extVer) extVer.textContent = `v${memVer}`;
  if (!updateBanner) return;
  try {
    const resp = await fetch(chrome.runtime.getURL("manifest.json"), { cache: "no-store" });
    const disk = await resp.json();
    if (disk?.version && isVersionNewer(disk.version, memVer)) {
      updateBanner.textContent = `磁盘已同步至 v${disk.version}（当前运行 v${memVer}），请在 chrome://extensions/ 点击刷新生效。`;
      updateBanner.style.display = "block";
    } else {
      updateBanner.style.display = "none";
    }
  } catch (_) {}
}

function renderLogs(logs) {
  logList.innerHTML = "";
  if (!logs || logs.length === 0) {
    const empty = document.createElement("div");
    empty.className = "log-item";
    empty.style.color = "#64748b";
    empty.textContent = "暂无记录 — 当任意 Gemini 标签页弹出确认卡片时会自动点击并记录在此。";
    logList.appendChild(empty);
    return;
  }
  for (const item of logs) {
    const row = document.createElement("div");
    row.className = "log-item";

    const meta = document.createElement("div");
    meta.className = "log-meta";
    const verTag = item.extVersion ? ` v${item.extVersion}` : "";
    meta.textContent = `[${formatTime(item.ts)}] ${item.buttonText || "允许"} (${item.mode}${verTag})`;

    const title = document.createElement("div");
    title.style.color = "#e2e8f0";
    title.textContent = item.tabTitle || "Google Gemini";

    const snip = document.createElement("div");
    snip.className = "log-snip";
    snip.textContent = item.snippet || "";

    row.appendChild(meta);
    row.appendChild(title);
    if (item.snippet) row.appendChild(snip);
    logList.appendChild(row);
  }
}

async function saveSettingsPatch(patch) {
  currentSettings = { ...currentSettings, ...patch };
  await chrome.storage.local.set({ settings: currentSettings });
  statusDot.classList.toggle("off", !currentSettings.enabled);
}

async function refreshOverview() {
  const res = await chrome.runtime.sendMessage({ type: "GAA_GET_OVERVIEW" });
  if (!res?.ok) return;
  currentSettings = res.settings;

  chkEnabled.checked = !!currentSettings.enabled;
  chkNotify.checked = currentSettings.notifyOnComplete !== false;
  chkTrusted.checked = !!currentSettings.useTrustedFallback;
  chkOnlyCmd.checked = !!currentSettings.onlyCommandCards;
  chkPreventDiscard.checked = !!currentSettings.preventDiscard;
  selDelay.value = String(currentSettings.delayMs ?? 200);
  statusDot.classList.toggle("off", !currentSettings.enabled);

  valApproved.textContent = String(res.totalApproved || 0);
  valLiveTabs.textContent = String((res.liveTabs || []).length);

  const suspCount = (res.suspendedTabs || []).length;
  if (suspCount > 0) {
    suspendedCount.textContent = String(suspCount);
    suspendedBanner.style.display = "block";
  } else {
    suspendedBanner.style.display = "none";
  }

  renderLogs(res.logs || []);
}

chkEnabled.addEventListener("change", () => saveSettingsPatch({ enabled: chkEnabled.checked }));
chkNotify.addEventListener("change", () => saveSettingsPatch({ notifyOnComplete: chkNotify.checked }));
chkTrusted.addEventListener("change", () => saveSettingsPatch({ useTrustedFallback: chkTrusted.checked }));
chkOnlyCmd.addEventListener("change", () => saveSettingsPatch({ onlyCommandCards: chkOnlyCmd.checked }));
chkPreventDiscard.addEventListener("change", () => saveSettingsPatch({ preventDiscard: chkPreventDiscard.checked }));
selDelay.addEventListener("change", () => saveSettingsPatch({ delayMs: Number(selDelay.value) }));

btnScanAll.addEventListener("click", async () => {
  btnScanAll.textContent = "扫描中...";
  const res = await chrome.runtime.sendMessage({ type: "GAA_SCAN_ALL_NOW" });
  btnScanAll.textContent = `已扫描 ${res?.notified ?? 0} 页`;
  setTimeout(() => {
    btnScanAll.textContent = "立即扫描";
    refreshOverview();
  }, 900);
});

btnTestAlert.addEventListener("click", async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id || !(tab.url || "").startsWith("https://gemini.google.com/")) {
    diagOut.style.display = "block";
    diagOut.textContent = "请先切到一个已打开的 https://gemini.google.com 标签页再测试提醒。";
    return;
  }
  try {
    await chrome.tabs.sendMessage(tab.id, { type: "GAA_TEST_ALERT", kind: "completed" });
    btnTestAlert.textContent = "已触发";
    setTimeout(() => { btnTestAlert.textContent = "测试提醒"; }, 900);
  } catch (err) {
    diagOut.style.display = "block";
    diagOut.textContent = "无法连接当前页脚本（可刷新一次页面或点左侧立即扫描）：" + String(err);
  }
});

btnWakeSuspended.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "GAA_WAKE_SUSPENDED" });
  setTimeout(refreshOverview, 600);
});

btnClearLogs.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "GAA_CLEAR_LOGS" });
  await refreshOverview();
});

btnInspect.addEventListener("click", async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  diagOut.style.display = "block";
  if (!tab?.id || !(tab.url || "").startsWith("https://gemini.google.com/")) {
    diagOut.textContent = "请先切换到一个已打开的 https://gemini.google.com 标签页再点此诊断。";
    return;
  }
  try {
    const res = await chrome.tabs.sendMessage(tab.id, { type: "GAA_INSPECT_DOM" });
    const json = JSON.stringify(res?.report || res, null, 2);
    diagOut.textContent = json;
    await navigator.clipboard.writeText(json).catch(() => {});
  } catch (err) {
    diagOut.textContent = "无法连接当前页脚本（可刷新一次页面或点左侧立即扫描）：" + String(err);
  }
});

refreshOverview();
checkDiskVersionUpdate();
