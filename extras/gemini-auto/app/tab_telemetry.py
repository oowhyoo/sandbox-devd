"""Tab telemetry memory collector, JSONL store, and tab-report aggregator."""

import json
import math
import os
import pathlib
import re
import time
import urllib.parse
from typing import Optional

TELEMETRY_FILENAME = "tab_telemetry.jsonl"
EVENTS_FILENAME = "events.jsonl"
MAX_TELEMETRY_BYTES = 4_000_000
COMPACT_TARGET_BYTES = 2_000_000
RETENTION_SEC = 7 * 86400
ROLE_KEYS = ("leased", "warm", "passive", "history", "usage", "orphan_hub", "blank", "auth", "other")
_CHROME_BASENAMES = frozenset({"chrome", "chromium", "chromium-browser"})
_CHAT_PATH_RE = re.compile(r"/app/([a-zA-Z0-9_-]{4,})")
_CLOSE_EVENT_REASON_MAP = {
    "orphan_hub_tab_closed": "orphan_hub",
    "non_task_tab_closed": "non_task",
    "idle_passive_tab_closed": "idle_passive",
    "stale_auth_tab_closed": "stale_auth",
    "duplicate_tab_closed": "duplicate",
    "warm_tab_recycled": "warm_recycled",
    "lease_released": "lease_released",
    "lease_reclaimed": "lease_reclaimed",
    "usage_tab_closed": "usage_done",
    "external_tab_closed": "external_closed",
}
_PASSIVE_CLOSE_REASONS = frozenset({"idle_passive", "non_task"})


def _read_cgroup_memory(cgroup_root: pathlib.Path) -> tuple:
    current_mb, anon_mb = None, None
    try:
        raw = (cgroup_root / "memory.current").read_text(encoding="utf-8").strip()
        if raw.isdigit():
            current_mb = round(int(raw) / 1048576.0, 1)
    except OSError:
        pass
    try:
        for line in (cgroup_root / "memory.stat").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "anon" and parts[1].isdigit():
                anon_mb = round(int(parts[1]) / 1048576.0, 1)
                break
    except OSError:
        pass
    return current_mb, anon_mb


def _classify_chrome_cmdline(cmdline_bytes: bytes) -> Optional[str]:
    parts = [p for p in cmdline_bytes.decode("utf-8", errors="replace").split("\x00") if p]
    if not parts:
        return None
    if os.path.basename(parts[0]).lower() not in _CHROME_BASENAMES:
        return None
    for arg in parts[1:]:
        if arg.startswith("--type="):
            ptype = arg.split("=", 1)[1].strip().lower()
            if ptype == "renderer":
                return "renderer"
            if ptype == "gpu-process":
                return "gpu"
            return "other"
    return "browser"


def _parse_kb_fields(text: str, wanted: tuple) -> dict:
    found = {}
    for line in text.splitlines():
        for key in wanted:
            if line.startswith(key + ":"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    found[key] = int(parts[1]) / 1024.0
                break
    return found


def _read_pid_memory(pid_dir: pathlib.Path) -> Optional[tuple]:
    try:
        smaps = (pid_dir / "smaps_rollup").read_text(encoding="utf-8", errors="replace")
        vals = _parse_kb_fields(smaps, ("Pss", "Pss_Anon", "Rss"))
        if "Pss" in vals or "Rss" in vals:
            pss = vals.get("Pss", vals.get("Rss", 0.0))
            return pss, vals.get("Pss_Anon", 0.0), vals.get("Rss", pss), False
    except OSError:
        pass
    try:
        status = (pid_dir / "status").read_text(encoding="utf-8", errors="replace")
        vals = _parse_kb_fields(status, ("VmRSS",))
        if "VmRSS" in vals:
            rss = vals["VmRSS"]
            return rss, 0.0, rss, True
    except OSError:
        pass
    return None


def _inspect_proc_entry(entry: pathlib.Path) -> Optional[tuple]:
    if not entry.name.isdigit():
        return None
    try:
        cmdline = (entry / "cmdline").read_bytes()
    except OSError:
        return None
    role = _classify_chrome_cmdline(cmdline)
    if not role:
        return None
    mem = _read_pid_memory(entry)
    return (role, mem) if mem is not None else None


def collect_memory_metrics(
    proc_root: Optional[pathlib.Path] = None,
    cgroup_root: Optional[pathlib.Path] = None,
) -> dict:
    p_root = proc_root or pathlib.Path("/proc")
    c_root = cgroup_root or pathlib.Path("/sys/fs/cgroup")
    cg_cur, cg_anon = _read_cgroup_memory(c_root)
    buckets = {"browser": 0.0, "renderer": 0.0, "gpu": 0.0, "other": 0.0}
    renderer_anon, total_rss, renderer_count, used_fallback = 0.0, 0.0, 0, False
    try:
        entries = list(p_root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        hit = _inspect_proc_entry(entry)
        if hit is None:
            continue
        role, (pss, anon, rss, is_fb) = hit
        used_fallback = used_fallback or is_fb
        buckets[role] += pss
        total_rss += rss
        if role == "renderer":
            renderer_count += 1
            renderer_anon += anon
    return {
        "cgroup_current_mb": cg_cur,
        "cgroup_anon_mb": cg_anon,
        "chrome_pss_mb": round(sum(buckets.values()), 1),
        "chrome_rss_mb": round(total_rss, 1),
        "renderer_count": renderer_count,
        "renderer_pss_mb": round(buckets["renderer"], 1),
        "renderer_anon_mb": round(renderer_anon, 1),
        "browser_pss_mb": round(buckets["browser"], 1),
        "gpu_pss_mb": round(buckets["gpu"], 1),
        "other_pss_mb": round(buckets["other"], 1),
        "source": "status_rss_fallback" if used_fallback else "smaps_rollup",
    }


def _sanitize_host_key(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return "other"
    low = s.lower()
    if low.startswith("about:"):
        return low.split("?", 1)[0].split("#", 1)[0][:32]
    if low.startswith("chrome://") or low.startswith("chrome-extension://"):
        parsed = urllib.parse.urlsplit(low)
        return f"{parsed.scheme}://{parsed.netloc}"[:64] if parsed.netloc else parsed.scheme
    if "://" in low:
        parsed = urllib.parse.urlsplit(low)
        return (parsed.hostname or parsed.scheme or "other")[:64]
    return low.split("/", 1)[0].split("?", 1)[0][:64] or "other"


def _nonneg_int(mapping: dict, key: str) -> int:
    try:
        return max(0, int(mapping.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _sanitize_hosts(raw_hosts) -> dict:
    if not isinstance(raw_hosts, dict):
        return {}
    hosts: dict = {}
    for k, v in raw_hosts.items():
        hk = _sanitize_host_key(k)
        hosts[hk] = hosts.get(hk, 0) + _nonneg_int({"v": v}, "v")
    return hosts


def sanitize_tabs_payload(tabs: Optional[dict]) -> Optional[dict]:
    if not isinstance(tabs, dict):
        return None
    raw_roles = tabs.get("by_role") if isinstance(tabs.get("by_role"), dict) else {}
    return {
        "total": _nonneg_int(tabs, "total"),
        "managed": _nonneg_int(tabs, "managed"),
        "unmanaged": _nonneg_int(tabs, "unmanaged"),
        "by_role": {k: _nonneg_int(raw_roles, k) for k in ROLE_KEYS},
        "empty_count": _nonneg_int(tabs, "empty_count"),
        "idle_over_60s": _nonneg_int(tabs, "idle_over_60s"),
        "idle_over_180s": _nonneg_int(tabs, "idle_over_180s"),
        "max_idle_s": _nonneg_int(tabs, "max_idle_s"),
        "discarded": _nonneg_int(tabs, "discarded"),
        "unmanaged_hosts": _sanitize_hosts(tabs.get("unmanaged_hosts")),
    }


def _parse_json_dict(line: str) -> Optional[dict]:
    if not line.strip():
        return None
    try:
        rec = json.loads(line)
    except Exception:
        return None
    return rec if isinstance(rec, dict) else None


def compact_telemetry_file(
    telemetry_file: pathlib.Path,
    now: float,
    retention_sec: int = RETENTION_SEC,
    target_bytes: int = COMPACT_TARGET_BYTES,
) -> None:
    if not telemetry_file.is_file():
        return
    try:
        lines = telemetry_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    cutoff = now - retention_sec if retention_sec > 0 else 0.0
    kept = []
    for line in lines:
        rec = _parse_json_dict(line)
        if rec is None:
            continue
        if cutoff > 0 and float(rec.get("epoch") or 0.0) < cutoff:
            continue
        kept.append(line)
    payload = ("\n".join(kept) + "\n").encode("utf-8") if kept else b""
    if len(payload) > target_bytes:
        tail = payload[-target_bytes:]
        nl = tail.find(b"\n")
        payload = tail[nl + 1:] if (0 <= nl < len(tail) - 1) else tail
    tmp = telemetry_file.with_suffix(".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, telemetry_file)


def append_telemetry_record(
    state_dir: pathlib.Path,
    record: dict,
    now: Optional[float] = None,
    max_bytes: int = MAX_TELEMETRY_BYTES,
    target_bytes: int = COMPACT_TARGET_BYTES,
) -> dict:
    ts_now = time.time() if now is None else float(now)
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts_now)),
        "epoch": round(ts_now, 2),
        "v": 1,
        **record,
    }
    if "tabs" in rec:
        rec["tabs"] = sanitize_tabs_payload(rec["tabs"])
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        tfile = state_dir / TELEMETRY_FILENAME
        with tfile.open("a", encoding="utf-8") as f:
            f.write(line)
        if tfile.stat().st_size > max_bytes:
            compact_telemetry_file(tfile, ts_now, retention_sec=RETENTION_SEC, target_bytes=target_bytes)
    except OSError:
        pass
    return rec


def prune_telemetry_if_needed(
    state_dir: pathlib.Path,
    now: Optional[float] = None,
    retention_sec: int = RETENTION_SEC,
) -> None:
    tfile = state_dir / TELEMETRY_FILENAME
    if not tfile.is_file():
        return
    ts_now = time.time() if now is None else float(now)
    try:
        compact_telemetry_file(tfile, ts_now, retention_sec=retention_sec)
    except OSError:
        pass


def record_bridge_telemetry(
    state_dir: pathlib.Path,
    frame: dict,
    bridge_meta: dict,
    now: Optional[float] = None,
    mem_collector=collect_memory_metrics,
) -> dict:
    reason = str(frame.get("sample_reason") or "periodic")
    tabs = frame.get("tabs") if isinstance(frame.get("tabs"), dict) else None
    rec = {
        "sample_reason": reason,
        "ext_version": frame.get("ext_version") or bridge_meta.get("ext_version"),
        "mode": str(bridge_meta.get("mode") or "guard"),
        "passive_guard": bool(bridge_meta.get("passive_guard")),
        "tabs": tabs,
        "mem": mem_collector(),
    }
    return append_telemetry_record(state_dir, rec, now=now)


def _read_jsonl_window(path: pathlib.Path, cutoff: float) -> list:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        rec = _parse_json_dict(line)
        if rec is None:
            continue
        if cutoff > 0 and float(rec.get("epoch") or 0.0) < cutoff:
            continue
        out.append(rec)
    out.sort(key=lambda r: float(r.get("epoch") or 0.0))
    return out


def _percentile(vals: list, pct: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(math.ceil(pct * len(s))) - 1))
    return round(float(s[idx]), 2)


def _avg_max(vals: list) -> dict:
    nums = [float(v) for v in vals if v is not None and not isinstance(v, bool)]
    if not nums:
        return {"avg": None, "max": None}
    return {"avg": round(sum(nums) / len(nums), 2), "max": round(max(nums), 2)}


def _ols_slope(pairs: list) -> Optional[float]:
    if len(pairs) < 10:
        return None
    xs = [float(x) for x, _ in pairs]
    ys = [float(y) for _, y in pairs]
    if len(set(xs)) < 2:
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 0.0:
        return None
    numer = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return round(numer / denom, 2)


def _sample_weights_min(rows: list) -> list:
    if not rows:
        return []
    if len(rows) == 1:
        return [1.0]
    dts = []
    for i in range(len(rows) - 1):
        dt = float(rows[i + 1].get("epoch") or 0.0) - float(rows[i].get("epoch") or 0.0)
        dts.append(min(max(dt, 1.0), 120.0) / 60.0)
    dts.append(sorted(dts)[len(dts) // 2])
    return dts


def _extract_chat_id(url: str) -> str:
    m = _CHAT_PATH_RE.search(str(url or ""))
    return m.group(1) if m else ""


def _record_long_empty(long_empty: dict, ev: dict) -> None:
    if ev.get("had_chat") is not False:
        return
    age = _nonneg_int(ev, "age_s")
    if age < 600:
        return
    key = (str(ev.get("role") or "UNKNOWN"), str(ev.get("origin") or "unknown"))
    cur = long_empty.get(key) or {"role": key[0], "origin": key[1], "count": 0, "max_age_s": 0}
    cur["count"] += 1
    cur["max_age_s"] = max(cur["max_age_s"], age)
    long_empty[key] = cur


def _is_reopen_churn(ev: dict, ep: float, passive_closed_ts: dict) -> bool:
    if str(ev.get("kind") or "") not in ("tab_opened", "tab_rotated", "lease_tab_created"):
        return False
    cid = _extract_chat_id(ev.get("new_url") or ev.get("url") or "")
    if not cid or cid not in passive_closed_ts:
        return False
    if 0.0 <= (ep - passive_closed_ts[cid]) <= 60.0:
        passive_closed_ts.pop(cid, None)
        return True
    return False


def _track_passive_close(ev: dict, reason: str, ep: float, passive_closed_ts: dict) -> int:
    if reason not in _PASSIVE_CLOSE_REASONS:
        return 0
    cid = _extract_chat_id(ev.get("url") or "")
    if cid:
        passive_closed_ts[cid] = ep
    return 1


def _summarize_events(events: list) -> tuple:
    by_reason, passive_closed_ts, long_empty = {}, {}, {}
    warm_claimed, warm_recycled, closed_passive_count, reopen_count = 0, 0, 0, 0
    for ev in events:
        kind = str(ev.get("kind") or "")
        ep = float(ev.get("epoch") or 0.0)
        warm_claimed += int(kind == "warm_tab_claimed")
        warm_recycled += int(kind == "warm_tab_recycled")
        reason = str(ev.get("close_reason") or _CLOSE_EVENT_REASON_MAP.get(kind) or "")
        if reason:
            by_reason[reason] = by_reason.get(reason, 0) + 1
            closed_passive_count += _track_passive_close(ev, reason, ep, passive_closed_ts)
            _record_long_empty(long_empty, ev)
        elif _is_reopen_churn(ev, ep, passive_closed_ts):
            reopen_count += 1
    warm_denom = warm_claimed + warm_recycled
    closures = {
        "by_reason": by_reason,
        "warm_claimed": warm_claimed,
        "warm_recycled": warm_recycled,
        "warm_hit_rate": round(warm_claimed / warm_denom, 4) if warm_denom > 0 else None,
        "reopen_churn_60s": {
            "count": reopen_count,
            "closed_passive_count": closed_passive_count,
            "rate": round(reopen_count / closed_passive_count, 4) if closed_passive_count > 0 else None,
        },
    }
    long_list = sorted(long_empty.values(), key=lambda x: (-x["count"], -x["max_age_s"], x["role"]))
    return closures, long_list


def _summarize_capacity_and_roles(ext_rows: list) -> tuple:
    weights = _sample_weights_min(ext_rows)
    totals, empties = [], []
    total_tab_min, empty_tab_min = 0.0, 0.0
    role_mins = {k: 0.0 for k in ROLE_KEYS}
    for row, w in zip(ext_rows, weights):
        tabs = row["tabs"]
        t_tot = _nonneg_int(tabs, "total")
        t_emp = _nonneg_int(tabs, "empty_count")
        totals.append(t_tot)
        empties.append(t_emp)
        total_tab_min += t_tot * w
        empty_tab_min += t_emp * w
        by_role = tabs.get("by_role") or {}
        for rk in ROLE_KEYS:
            role_mins[rk] += _nonneg_int(by_role, rk) * w
    capacity = {
        "tabs_total": {**_avg_max(totals), "p95": _percentile(totals, 0.95)},
        "empty_count": {**_avg_max(empties), "p95": _percentile(empties, 0.95)},
        "total_tab_minutes": round(total_tab_min, 2),
        "empty_tab_minutes": round(empty_tab_min, 2),
        "empty_tab_ratio": round(empty_tab_min / total_tab_min, 4) if total_tab_min > 0 else None,
    }
    return capacity, {k: round(v, 2) for k, v in role_mins.items()}


def build_tab_report(
    state_dir: pathlib.Path,
    since_sec: int = 86400,
    now: Optional[float] = None,
    account: str = "",
) -> dict:
    ts_now = time.time() if now is None else float(now)
    cutoff = (ts_now - since_sec) if since_sec > 0 else 0.0
    rows = _read_jsonl_window(state_dir / TELEMETRY_FILENAME, cutoff)
    events = _read_jsonl_window(state_dir / EVENTS_FILENAME, cutoff)
    ext_rows = [r for r in rows if isinstance(r.get("tabs"), dict)]
    capacity, role_mins = _summarize_capacity_and_roles(ext_rows)
    mems = [r.get("mem") for r in rows if isinstance(r.get("mem"), dict)]
    reg_pairs = [
        (int(r["tabs"]["total"]), float(r["mem"]["renderer_pss_mb"]))
        for r in ext_rows
        if isinstance(r.get("mem"), dict) and r["mem"].get("renderer_pss_mb") is not None
    ]
    memory = {
        "cgroup_current_mb": _avg_max([m.get("cgroup_current_mb") for m in mems]),
        "cgroup_anon_mb": _avg_max([m.get("cgroup_anon_mb") for m in mems]),
        "chrome_pss_mb": _avg_max([m.get("chrome_pss_mb") for m in mems]),
        "renderer_pss_mb": _avg_max([m.get("renderer_pss_mb") for m in mems]),
        "mb_per_tab": _ols_slope(reg_pairs),
    }
    closures, long_empty = _summarize_events(events)
    return {
        "account": account,
        "since_sec": int(since_sec),
        "samples": len(rows),
        "ext_samples": len(ext_rows),
        "no_ext_samples": len(rows) - len(ext_rows),
        "capacity": capacity,
        "memory": memory,
        "role_tab_minutes": role_mins,
        "closures": closures,
        "long_lived_empty_tabs": long_empty,
    }


def _fmt_num(val, suffix: str = "") -> str:
    return "-" if val is None else f"{val}{suffix}"


def _fmt_pct(val) -> str:
    return "-" if val is None else f"{round(float(val) * 100, 1)}%"


def _fmt_avg_max(bucket: Optional[dict]) -> str:
    b = bucket or {}
    return f"{_fmt_num(b.get('avg'))}/{_fmt_num(b.get('max'))}"


def _fmt_cap_stat(bucket: Optional[dict]) -> str:
    b = bucket or {}
    return f"avg={_fmt_num(b.get('avg'))} p95={_fmt_num(b.get('p95'))} max={_fmt_num(b.get('max'))}"


def _fmt_role_mins(roles: dict) -> str:
    parts = [f"{k}={roles[k]}" for k in ROLE_KEYS if roles.get(k)]
    return ", ".join(parts) if parts else "none"


def _fmt_reason_counts(reasons: dict) -> str:
    parts = [f"{k}={v}" for k, v in sorted(reasons.items())]
    return ", ".join(parts) if parts else "none"


def format_tab_report_text(report: dict) -> str:
    cap = report.get("capacity") or {}
    mem = report.get("memory") or {}
    clo = report.get("closures") or {}
    churn = clo.get("reopen_churn_60s") or {}
    warm_tot = int(clo.get("warm_claimed", 0)) + int(clo.get("warm_recycled", 0))
    lines = [
        f"=== Tab Telemetry Report [{report.get('account') or 'default'}] (since={report.get('since_sec')}s, samples={report.get('samples')}, ext={report.get('ext_samples')}) ===",
        f"Capacity: tabs {_fmt_cap_stat(cap.get('tabs_total'))} | empty {_fmt_cap_stat(cap.get('empty_count'))} | empty_ratio={_fmt_pct(cap.get('empty_tab_ratio'))}",
        f"Memory (MiB): cgroup={_fmt_avg_max(mem.get('cgroup_current_mb'))} anon={_fmt_avg_max(mem.get('cgroup_anon_mb'))} chrome_pss={_fmt_avg_max(mem.get('chrome_pss_mb'))} renderer_pss={_fmt_avg_max(mem.get('renderer_pss_mb'))} | mb_per_tab={_fmt_num(mem.get('mb_per_tab'))}",
        "Role tab-min: " + _fmt_role_mins(report.get("role_tab_minutes") or {}),
        f"Closures: {_fmt_reason_counts(clo.get('by_reason') or {})} | warm_hit_rate={_fmt_pct(clo.get('warm_hit_rate'))} ({clo.get('warm_claimed', 0)}/{warm_tot}) | reopen_churn_60s={churn.get('count', 0)}/{churn.get('closed_passive_count', 0)} ({_fmt_pct(churn.get('rate'))})",
    ]
    long_empty = report.get("long_lived_empty_tabs") or []
    if long_empty:
        le_parts = [f"{x['role']}/{x['origin']}: {x['count']} (max {x['max_age_s']}s)" for x in long_empty]
        lines.append("Long-lived empty (>=600s): " + ", ".join(le_parts))
    return "\n".join(lines)


def format_multi_account_report_text(reports: list) -> str:
    return "\n\n".join(format_tab_report_text(r) for r in reports)
