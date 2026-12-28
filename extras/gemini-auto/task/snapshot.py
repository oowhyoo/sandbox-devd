"""One-shot observability helpers for `gtask snapshot` and `gauto tabs`."""

import json
import pathlib

from account_ctx import AccountContext, list_accounts, load_account, read_account_status, resolve_root
from swarm.lease_client import UnixLeaseClient
from task.blocker_routing import collect_needs_human_action
from task.dispatcher import DISPATCHER_STATE_FILE
from task.meta_audit import META_STATE_FILE, compute_system_efficiency_metrics
from task.mission import DEFAULT_MISSIONS_FILE, read_done_ids, read_missions
from task.parity import is_dormant_sandbox
from task.schedule import is_time_deferred
from task.router import inspect_account
from task.service import cmd_ls
from task.store import TaskStore, _FileLock, find_active_task_by_role, utc_now_iso, write_json_atomic
from task.vnc_ux import describe_human_action, is_account_challenged, read_vnc_ux_state

SNAPSHOT_FILE = "snapshot.json"
_KNOWN_MISSION_STATUSES = ("DONE", "IN_PROGRESS", "PENDING", "VERIFY_PENDING", "NEEDS_MERGE", "PARKED_NEEDS_DECISION", "PROMOTED", "HALTED")
_META_SENTINEL_TITLE = "Meta-System Observer"
_META_SENTINEL_ROLE = "meta_audit"
_PATROL_STATUS_FILE = "patrol_status.json"


def normalize_tab_entry(tab: dict) -> dict:
    """Normalize a raw status.json tab entry into a stable observability record."""
    is_hub = bool(tab.get("is_hub") or tab.get("role") == "HUB")
    role = str(tab.get("role") or ("HUB" if is_hub else "PASSIVE"))
    entry = {
        "role": role,
        "title": str(tab.get("title") or ""),
        "url": str(tab.get("url") or ""),
        "intended_url": str(tab.get("intended_url") or ""),
        "dom_state": str(tab.get("dom_state") or ""),
        "state": str(tab.get("state") or ""),
        "lease_id": tab.get("lease_id"),
        "is_hub": is_hub,
        "is_task_chat": bool(tab.get("is_task_chat")),
        "active_streams": int(tab.get("active_streams") or 0),
        "quiet_sec": tab.get("quiet_sec"),
    }
    if role == "HUB":
        entry["sample_age_s"] = tab.get("sample_age_s")
        entry["sidebar_total"] = tab.get("sidebar_total")
        hot = tab.get("sidebar_hot")
        entry["sidebar_hot_count"] = len(hot) if isinstance(hot, list) else 0
    return entry


def _count_tab_roles(tabs: list) -> dict:
    counts = {"HUB": 0, "PASSIVE": 0, "LEASED": 0}
    for t in tabs:
        role = str(t.get("role") or "OTHER")
        counts[role] = counts.get(role, 0) + 1
    return counts


def _target_accounts(account: str = "", root=None) -> list:
    if account:
        return [load_account(account, root=root)]
    return list_accounts(root=root)


def _extract_normalized_tabs(st: dict) -> list:
    raw_tabs = st.get("tabs") if isinstance(st.get("tabs"), list) else []
    return [normalize_tab_entry(t) for t in raw_tabs if isinstance(t, dict)]


def collect_sandbox_tabs(account: str = "", root=None) -> dict:
    """Collect normalized live browser tabs from status.json across one or all sandboxes."""
    accounts = _target_accounts(account=account, root=root)
    sandboxes = []
    total_tabs = 0
    for ctx in accounts:
        st = read_account_status(ctx)
        tabs = _extract_normalized_tabs(st)
        total_tabs += len(tabs)
        sandboxes.append({
            "name": ctx.name,
            "vnc_port": ctx.vnc_port,
            "running": bool(st.get("running")),
            "mode": str(st.get("mode") or "stopped"),
            "ws_connected": st.get("ws_connected"),
            "auth_state": str(st.get("auth_state") or "UNKNOWN"),
            "stop_reason": st.get("stop_reason"),
            "ext_version": st.get("ext_version"),
            "updated_at": st.get("updated_at"),
            "active_leases": int(st.get("active_leases") or 0),
            "tab_count": len(tabs),
            "role_counts": _count_tab_roles(tabs),
            "tabs": tabs,
        })
    return {
        "ok": True,
        "sandbox_count": len(sandboxes),
        "tab_count": total_tabs,
        "sandboxes": sandboxes,
    }


def _compact_usage(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    keys = ("plan", "current_pct", "current_reset", "weekly_pct", "weekly_reset", "fetched_at")
    return {k: raw[k] for k in keys if k in raw and raw[k] is not None}


def _maybe_refresh_usage(ctx: AccountContext, snap: dict, refresh_usage: bool, client_factory):
    usage = snap.get("usage")
    if not (refresh_usage and snap.get("running") and snap.get("auth_state") == "OK") or is_account_challenged(snap)[0]:
        return usage
    try:
        res = client_factory(ctx.sock_path).get_usage(force=False, max_age_sec=300)
        if isinstance(res, dict) and isinstance(res.get("usage"), dict):
            return res["usage"]
    except Exception:
        pass
    return usage


def _compact_quota(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    if isinstance(raw.get("turns_5h"), dict):
        out["turns_5h"] = raw["turns_5h"]
    if isinstance(raw.get("cooldowns"), list):
        out["cooldowns"] = raw["cooldowns"]
    roi = raw.get("mission_roi")
    if isinstance(roi, dict):
        out["mission_roi"] = {k: roi[k] for k in ("completed", "avg_delta_5h_pct", "avg_delta_weekly_pct") if k in roi}
    return out


def _effective_free_slots(snap: dict, running: bool) -> int:
    if not running or str(snap.get("auth_state") or "").upper() != "OK":
        return 0
    return int(snap.get("free_slots") or 0)


def _inspect_snapshot_sandbox(ctx: AccountContext, refresh_usage: bool, client_factory=UnixLeaseClient, vnc_state: dict = None) -> tuple:
    snap = inspect_account(ctx, client_factory=client_factory)
    st = read_account_status(ctx)
    running = bool(snap.get("running"))
    dormant = is_dormant_sandbox(snap)
    usage = _maybe_refresh_usage(ctx, snap, refresh_usage, client_factory)
    tabs = [] if dormant else _extract_normalized_tabs(st)
    merged_doc = {**st, **snap, "stop_reason": st.get("stop_reason") or snap.get("recent_halt_reason")}
    human = {"needs_human_action": False, "vnc_url": None} if dormant else describe_human_action(ctx.name, ctx.vnc_port, merged_doc, vnc_state=vnc_state)
    mode = "dormant" if dormant else (str(st.get("mode") or "guard") if running else "stopped")
    row = {
        "name": ctx.name,
        "vnc_port": ctx.vnc_port,
        "vnc_url": human["vnc_url"],
        "needs_human_action": human["needs_human_action"],
        "running": running,
        "dormant": dormant,
        "mode": mode,
        "ws_connected": st.get("ws_connected"),
        "auth_state": str(snap.get("auth_state") or "UNKNOWN"),
        "stop_reason": st.get("stop_reason"),
        "signed_in_account": snap.get("signed_in_account") or "",
        "ext_version": snap.get("ext_version") or st.get("ext_version"),
        "active_leases": int(snap.get("active_leases") or 0),
        "free_slots": _effective_free_slots(snap, running),
        "recent_halt_reason": snap.get("recent_halt_reason") or "",
        "usage": _compact_usage(usage),
        "quota": _compact_quota(snap.get("quota")),
        "updated_at": st.get("updated_at"),
        "tab_count": len(tabs),
        "role_counts": _count_tab_roles(tabs),
    }
    return row, tabs


def _read_json_optional(path: pathlib.Path):
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _pending_snapshot_row(m: dict) -> dict:
    row = {
        "id": m.get("id", ""),
        "title": m.get("title", ""),
        "priority": m.get("priority", 100),
        "depends_on": list(m.get("depends_on") or []),
    }
    if m.get("run_at"):
        row["run_at"] = str(m["run_at"])
        if is_time_deferred(m["run_at"]):
            row["time_deferred"] = True
    if m.get("recur"):
        row["recur"] = str(m["recur"])
    return row


def _bucket_mission_rows(missions: list, counts: dict) -> tuple:
    in_progress, pending, scheduled = [], [], []
    for m in missions:
        status = str(m.get("status") or "PENDING").upper()
        counts[status if status in counts else "OTHER"] += 1
        if status == "IN_PROGRESS":
            in_progress.append({
                "id": m.get("id", ""),
                "title": m.get("title", ""),
                "priority": m.get("priority", 100),
                "account": m.get("last_account", ""),
                "task_id": m.get("last_task_id", ""),
            })
        elif status == "PENDING":
            row = _pending_snapshot_row(m)
            pending.append(row)
            if row.get("run_at"):
                scheduled.append(row)
    pending.sort(key=lambda item: (item["priority"], str(item["id"])))
    scheduled.sort(key=lambda item: (str(item.get("run_at") or ""), str(item["id"])))
    return in_progress, pending, scheduled


def _summarize_missions_snapshot(root: pathlib.Path) -> dict:
    doc = read_missions(root / DEFAULT_MISSIONS_FILE)
    counts = {k: 0 for k in _KNOWN_MISSION_STATUSES}
    counts["OTHER"] = 0
    if not doc:
        return {"configured": False, "total": 0, "counts": counts, "in_progress": [], "next_pending": [], "scheduled": [], "scheduled_deferred": 0}
    missions = [m for m in (doc.get("missions") or []) if isinstance(m, dict)]
    in_progress, pending, scheduled = _bucket_mission_rows(missions, counts)
    present_ids = {str(m.get("id") or "").strip() for m in missions}
    archived_done = [did for did in read_done_ids(doc) if did not in present_ids]
    counts["DONE"] += len(archived_done)
    return {
        "configured": True,
        "total": len(missions) + len(archived_done),
        "done_archived": len(archived_done),
        "counts": counts,
        "in_progress": in_progress,
        "next_pending": pending[:5],
        "scheduled": scheduled[:10],
        "scheduled_deferred": sum(1 for s in scheduled if s.get("time_deferred")),
    }


def _compact_session_ref(rec):
    if not isinstance(rec, dict):
        return None
    return {
        "task_id": rec.get("task_id", ""),
        "account": rec.get("account", ""),
        "status": rec.get("status", ""),
        "lease_id": rec.get("lease_id", ""),
        "model": rec.get("model", ""),
        "chat_url": rec.get("chat_url", ""),
    }


def _compact_anomaly_row(item: dict) -> dict:
    keep = ("account", "kind", "count", "task_id", "lease_id", "repo", "stale_sec", "reason", "idle_sec")
    return {k: item[k] for k in keep if k in item and item[k] not in (None, "")}


def _snapshot_patrol(root: pathlib.Path) -> dict:
    doc = _read_json_optional(root / _PATROL_STATUS_FILE)
    eff = compute_system_efficiency_metrics(root)
    compact_eff = {
        k: eff[k]
        for k in ("samples", "avg_concurrency", "demand_avg_concurrency", "idle_ratio", "demand_idle_ratio", "quiescent", "efficiency_alert")
        if k in eff
    }
    if not doc:
        return {"configured": False, "ts": "", "health_anomalies": [], "needs_human_action": [], "efficiency": compact_eff, "quota_alerts": []}
    raw_anoms = doc.get("health_anomalies") if isinstance(doc.get("health_anomalies"), list) else []
    raw_qalerts = doc.get("quota_alerts") if isinstance(doc.get("quota_alerts"), list) else []
    raw_human = doc.get("needs_human_action") if isinstance(doc.get("needs_human_action"), list) else []
    return {
        "configured": True,
        "ts": str(doc.get("ts") or ""),
        "health_anomalies": [_compact_anomaly_row(a) for a in raw_anoms[:10] if isinstance(a, dict)],
        "needs_human_action": raw_human[:10],
        "efficiency": compact_eff,
        "quota_alerts": raw_qalerts[:5],
    }


def _snapshot_dispatcher(root: pathlib.Path) -> dict:
    state = _read_json_optional(root / DISPATCHER_STATE_FILE)
    if not state:
        return {"configured": False, "updated_at": "", "total_cycles": 0, "deferred_count": 0}
    pacing = state.get("pacing") if isinstance(state.get("pacing"), dict) else {}
    deferred = state.get("deferred_missions") if isinstance(state.get("deferred_missions"), list) else []
    out = {
        "configured": True,
        "updated_at": str(state.get("updated_at") or ""),
        "total_cycles": int(state.get("total_cycles") or 0),
        "last_projected_concurrency": int(state.get("last_projected_concurrency") or 0),
        "last_dispatched_count": int(state.get("last_dispatched_count") or 0),
        "last_wake_count": int(state.get("last_wake_count") or 0),
        "pacing": {k: pacing[k] for k in ("state", "effective_concurrency", "target_concurrency", "reason") if k in pacing},
        "deferred_count": len(deferred),
    }
    if isinstance(state.get("exception_wake"), dict):
        out["exception_wake"] = state["exception_wake"]
    if isinstance(state.get("blocker_fingerprints"), dict):
        out["blocker_fingerprints"] = state["blocker_fingerprints"]
    return out


def _snapshot_meta_triage(root: pathlib.Path, store: TaskStore) -> dict:
    state = _read_json_optional(root / META_STATE_FILE)
    tracked_id = str((state or {}).get("last_task_id") or "")
    active = find_active_task_by_role(store, _META_SENTINEL_ROLE, _META_SENTINEL_TITLE, tracked_id=tracked_id)
    if not state:
        return {"configured": False, "enabled": False, "active_session": _compact_session_ref(active)}
    return {
        "configured": True,
        "enabled": bool(state.get("enabled", True)),
        "runs_completed": int(state.get("runs_completed") or 0),
        "max_runs": int(state.get("max_runs") or 0),
        "last_run_at": str(state.get("last_run_at") or ""),
        "last_reason": str(state.get("last_reason") or ""),
        "last_task_id": tracked_id,
        "active_session": _compact_session_ref(active),
    }


def _compact_snapshot_tab(acct: str, t: dict) -> dict:
    out = {
        "account": acct,
        "role": t["role"],
        "title": t["title"][:64],
        "url": t["url"],
        "dom_state": t["dom_state"] or t["state"],
    }
    if t.get("lease_id"):
        out["lease_id"] = t["lease_id"]
    if t.get("active_streams"):
        out["active_streams"] = t["active_streams"]
    if t["role"] == "HUB" and t.get("sidebar_hot_count"):
        out["sidebar_hot_count"] = t["sidebar_hot_count"]
    return out


def _compact_task_row(rec: dict) -> dict:
    out = {
        "task_id": rec.get("task_id", ""),
        "account": rec.get("account", ""),
        "role": rec.get("role", ""),
        "model": rec.get("model", ""),
        "status": rec.get("status", ""),
        "lease_id": rec.get("lease_id", ""),
        "title": str(rec.get("title") or "")[:64],
        "turn_seq": int(rec.get("turn_seq") or 0),
        "lease_status": rec.get("lease_status", ""),
    }
    if rec.get("is_generating"):
        out["is_generating"] = True
    return out


def _collect_snapshot_human_actions(root: pathlib.Path, sandboxes: list, patrol: dict) -> list:
    mdoc = read_missions(root / DEFAULT_MISSIONS_FILE) or {}
    actions = collect_needs_human_action({
        "existing": patrol.get("needs_human_action") or [],
        "sandboxes": sandboxes,
        "health_anomalies": patrol.get("health_anomalies") or [],
        "missions": mdoc.get("missions") or [],
    })
    seen = {str(a.get("account") or a.get("target") or "") for a in actions}
    for sb in sandboxes or []:
        if sb.get("needs_human_action") and sb.get("vnc_url") and sb.get("name") not in seen:
            actions.append({
                "account": sb["name"],
                "target": sb["name"],
                "reason": "captcha_challenge",
                "vnc_port": sb.get("vnc_port"),
                "vnc_url": sb["vnc_url"],
                "action_hint": "Solve active CAPTCHA challenge via VNC; never bypass CAPTCHA.",
            })
    return actions


def _build_snapshot_summary(sandboxes: list, flat_tabs: list, active_tasks: list, missions: dict, needs_human: list) -> dict:
    return {
        "sandboxes_total": len(sandboxes),
        "sandboxes_running": sum(1 for s in sandboxes if s["running"]),
        "sandboxes_dormant": sum(1 for s in sandboxes if s.get("dormant")),
        "needs_human_action": len(needs_human),
        "needs_human_action_count": len(needs_human),
        "tabs_total": len(flat_tabs),
        "leases_active": sum(s["active_leases"] for s in sandboxes),
        "free_slots_total": sum(s["free_slots"] for s in sandboxes if s["running"] and str(s.get("auth_state") or "").upper() == "OK"),
        "active_tasks": len(active_tasks),
        "missions_total": missions["total"],
        "missions_done": missions["counts"]["DONE"],
        "missions_in_progress": missions["counts"]["IN_PROGRESS"],
        "missions_pending": missions["counts"]["PENDING"],
    }

def cmd_snapshot(
    store: TaskStore,
    account: str = "",
    refresh_usage: bool = False,
    client_factory=UnixLeaseClient,
) -> dict:
    """Return a single compact one-shot view of sandboxes, tabs, tasks, missions, patrol, dispatcher, and Meta-Triage."""
    root = resolve_root(store.root)
    accounts = _target_accounts(account=account, root=root)
    vnc_state = read_vnc_ux_state(root)
    inspected = [_inspect_snapshot_sandbox(ctx, refresh_usage, client_factory, vnc_state=vnc_state) for ctx in accounts]
    sandboxes = [row for row, _ in inspected]
    flat_tabs = [_compact_snapshot_tab(row["name"], t) for row, tabs in inspected for t in tabs]
    ls_res = cmd_ls(store, account=account, show_all=False, client_factory=client_factory)
    active_tasks = [_compact_task_row(r) for r in (ls_res.get("tasks") or [])]
    missions = _summarize_missions_snapshot(root)
    patrol = _snapshot_patrol(root)
    dispatcher = _snapshot_dispatcher(root)
    meta_triage = _snapshot_meta_triage(root, store)
    needs_human = _collect_snapshot_human_actions(root, sandboxes, patrol)
    summary = _build_snapshot_summary(sandboxes, flat_tabs, active_tasks, missions, needs_human)
    return {
        "ok": True,
        "generated_at": utc_now_iso(),
        "summary": summary,
        "needs_human_action": needs_human,
        "sandboxes": sandboxes,
        "tabs": flat_tabs,
        "tasks": active_tasks,
        "missions": missions,
        "patrol": patrol,
        "dispatcher": dispatcher,
        "meta_triage": meta_triage,
    }


def write_snapshot_file(
    store: TaskStore,
    client_factory=UnixLeaseClient,
    refresh_usage: bool = False,
) -> dict:
    """Compute compact fleet snapshot and atomically persist it to snapshot.json."""
    snap = cmd_snapshot(store, account="", refresh_usage=refresh_usage, client_factory=client_factory)
    root = resolve_root(store.root)
    with _FileLock(root / ".snapshot.lock"):
        write_json_atomic(root / SNAPSHOT_FILE, snap)
    return snap


def _ws_label(ws_connected) -> str:
    if ws_connected is True:
        return "OK"
    if ws_connected is False:
        return "DOWN"
    return "?"


def _fmt_tab_line(t: dict, prefix: str = "    ") -> str:
    dom = t.get("dom_state") or t.get("state") or "?"
    lease = f" {t['lease_id']}" if t.get("lease_id") else ""
    title = (t.get("title") or "").replace("\n", " ").strip()[:48]
    url = t.get("url") or ""
    return f"{prefix}[{t['role']}]{lease} {dom} | {title or '(untitled)'} | {url}"


def format_tabs_text(doc: dict) -> str:
    """Format `gauto tabs` output cleanly for terminal reading."""
    sandboxes = doc.get("sandboxes") or []
    if not sandboxes:
        return "[gauto] No account sandboxes registered."
    lines = [f"[gauto] Live browser tabs ({doc.get('tab_count', 0)} across {len(sandboxes)} sandbox(es)):"]
    for sb in sandboxes:
        ws = _ws_label(sb.get("ws_connected"))
        ext = f" ext={sb['ext_version']}" if sb.get("ext_version") else ""
        state = "running" if sb.get("running") else "stopped"
        rc = sb.get("role_counts") or {}
        lines.append(
            f"  {sb['name']} ({state} ws={ws} auth={sb.get('auth_state')}{ext} "
            f"tabs={sb['tab_count']} H:{rc.get('HUB', 0)}/P:{rc.get('PASSIVE', 0)}/L:{rc.get('LEASED', 0)}):"
        )
        if not sb["tabs"]:
            lines.append("    (no open tabs)")
        lines.extend(_fmt_tab_line(t) for t in sb["tabs"])
    return "\n".join(lines)


def _fmt_usage_brief(usage: dict) -> str:
    if not usage:
        return "usage=n/a"
    c = usage.get("current_pct")
    w = usage.get("weekly_pct")
    rst = usage.get("current_reset") or ""
    pct_str = f"{c}%/{w}%" if c is not None and w is not None else f"{c}%"
    return f"usage={pct_str}" + (f" ({rst})" if rst else "")


def _fmt_snapshot_sandboxes(sandboxes: list, tabs: list) -> list:
    lines = ["Sandboxes & Tabs:"]
    by_acct = {}
    for t in tabs:
        by_acct.setdefault(str(t.get("account") or ""), []).append(t)
    for sb in sandboxes:
        ws = _ws_label(sb.get("ws_connected"))
        ext = sb.get("ext_version") or "?"
        state = "running" if sb["running"] else ("dormant" if sb.get("dormant") else "stopped")
        human_tag = f" | NEEDS_HUMAN_ACTION: {sb['vnc_url']}" if sb.get("needs_human_action") and sb.get("vnc_url") else ""
        lines.append(
            f"  - {sb['name']} | {state} ws={ws} auth={sb['auth_state']} "
            f"ext={ext} | {_fmt_usage_brief(sb.get('usage') or {})} | "
            f"leases={sb['active_leases']} free={sb['free_slots']}{human_tag}"
        )
        sb_tabs = sb.get("tabs") if isinstance(sb.get("tabs"), list) else by_acct.get(sb["name"], [])
        lines.extend(_fmt_tab_line(t) for t in sb_tabs)
    return lines


def _fmt_snapshot_tasks(tasks: list) -> list:
    lines = [f"Active Tasks ({len(tasks)}):"]
    for t in tasks:
        role = f" [{t['role']}]" if t.get("role") else ""
        model = t.get("model") or "?"
        title = t.get("title") or ""
        lines.append(f"  - {t['task_id']} | {t['account']} | {model}{role} | {t['status']} | {title}")
    return lines


def _fmt_snapshot_missions(m: dict) -> str:
    mc = m.get("counts") or {}
    active_list = [f"{x['id']}({x.get('task_id') or '?'})" for x in (m.get("in_progress") or [])]
    in_prog = ", ".join(active_list) if active_list else "none"
    sched = f" SCHEDULED_WAIT={m['scheduled_deferred']}" if m.get("scheduled_deferred") else ""
    return (
        f"Missions: total={m.get('total', 0)} DONE={mc.get('DONE', 0)} "
        f"IN_PROGRESS={mc.get('IN_PROGRESS', 0)} [{in_prog}] PENDING={mc.get('PENDING', 0)}{sched}"
    )


def _fmt_snapshot_plane(disp: dict, patrol: dict, meta: dict) -> str:
    m_sess = meta.get("active_session") or {}
    m_state = "ON" if meta.get("enabled") else "OFF"
    pacing = (disp.get("pacing") or {}).get("state") or "n/a"
    anoms = len(patrol.get("health_anomalies") or [])
    qalerts = len(patrol.get("quota_alerts") or [])
    return (
        f"Control Plane: dispatcher=cycles:{disp.get('total_cycles', 0)} pacing={pacing} | "
        f"patrol=anomalies:{anoms} quota_alerts:{qalerts} | "
        f"meta-triage={m_state} "
        f"(runs={meta.get('runs_completed', 0)}/{meta.get('max_runs', 0)} active={m_sess.get('task_id') or 'none'})"
    )


def _fmt_snapshot_control_plane(doc: dict) -> list:
    lines = _fmt_snapshot_tasks(doc.get("tasks") or [])
    lines.append(_fmt_snapshot_missions(doc.get("missions") or {}))
    lines.append(_fmt_snapshot_plane(doc.get("dispatcher") or {}, doc.get("patrol") or {}, doc.get("meta_triage") or {}))
    human = doc.get("needs_human_action") or []
    if human:
        items = ", ".join(f"{h.get('blocker_type')}:{h.get('target')}" for h in human[:5] if isinstance(h, dict))
        lines.append(f"Needs Human Action ({len(human)}): {items}")
    return lines


def format_snapshot_text(doc: dict) -> str:
    """Format `gtask snapshot` into a compact one-shot human summary."""
    s = doc.get("summary") or {}
    header = (
        f"[gtask] Snapshot ({doc.get('generated_at', '')}) | "
        f"sandboxes={s.get('sandboxes_running', 0)}/{s.get('sandboxes_total', 0)} "
        f"tabs={s.get('tabs_total', 0)} leases={s.get('leases_active', 0)} free={s.get('free_slots_total', 0)} "
        f"tasks={s.get('active_tasks', 0)} missions={s.get('missions_done', 0)}/{s.get('missions_total', 0)} done"
    )
    lines = [header]
    lines.extend(_fmt_snapshot_sandboxes(doc.get("sandboxes") or [], doc.get("tabs") or []))
    lines.extend(_fmt_snapshot_control_plane(doc))
    return "\n".join(lines)
