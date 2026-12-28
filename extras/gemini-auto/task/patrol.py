import json
import pathlib
import time
from typing import Callable, Optional

from account_ctx import list_accounts, read_account_status
from app.diag_store import LogQuery, query_logs
from gauto_ops import reap_idle_vnc
from swarm.lease_client import UnixLeaseClient
from task.anomalies import (
    append_routine_yield_anomaly,
    build_task_tab_index,
    detect_dead_stream_stall_anomalies,
    detect_task_dead_stream_stall,
    extract_stuck_worker_tabs,
    is_active_reload_budget_diag,
)
from task.exception_wake import (
    EXCEPTION_WAKE_ROLE,
    EXCEPTION_WAKE_TITLE,
    collect_exception_triggers,
    prepare_supervision_anomalies,
    wake_exception_handler,
)
from task import approval_health as _ah
from task.blocker_routing import collect_needs_human_action
from task.ci_watch import poll_post_push_ci
from task.dag_kernel import compute_pacing_state
from task.dispatcher import DISPATCHER_STATE_FILE, detect_dispatcher_stale_anomaly
from task.lease_gc import TERMINAL_MISSION_STATES, reclaim_halted_terminal_tasks, reconcile_live_leases, release_task_lease_quietly
from task.memory import get_memory_summary, run_memory_maintenance
from task.meta_audit import META_STATE_FILE, META_TITLE, _count_mission_demand, maybe_trigger_reactive_meta_audit
from task.sentinel import MINI_OBSERVER_ROLE, MINI_OBSERVER_TITLE, evaluate_l05_sentinel, filter_sentinel_after_supervision, resolve_logged_runnable_demand, run_escalation_ladder
from task.mission import DEFAULT_MISSIONS_FILE, read_missions, read_missions_with_archive, run_mission_tick
from task.parity import build_parity_readiness_map, format_patrol_account_row, is_dormant_sandbox, run_idle_parity_gate, wake_dormant_sandboxes
from task.policy_recovery import handle_patrol_policy_taint
from task.portfolio_patrol import run_portfolio_patrol
from task.quota import QuotaStore, detect_quota_signal
from task.invariants import can_reclaim_lease, load_recent_devd_sid_ts
from task.reconciler import run_patrol_orphan_reconciler
from task.reclamation import (
    collect_in_progress_worker_ids,
    reclaim_mission_leases, reclaim_saturated_sandbox_leases,
    safe_reclaim_completed_task, safe_reclaim_terminal_mission_task,
)
from task.snapshot import write_snapshot_file
from task.repo_guard import cleanup_clean_worktree, inspect_repo_state
from task.router import (
    build_account_budget, build_budget_policy, collect_in_flight_leases,
    detect_ext_version_drift, latest_ext_version, list_account_snapshots, parse_ext_version,
    summarize_account_quota,
)
from task.service import cmd_ls, cmd_prune, cmd_read, cmd_rm
from task.skills_sync import auto_sync_idle_sandboxes
from task.spool import process_spool_inbox
from task.store import TaskError, TaskStore, _FileLock, task_title_match_rank, utc_now_iso, write_json_atomic, write_text_atomic
from task.watchers import build_watchers_summary
from task.vnc_ux import clear_recovered_captcha_cooldowns, is_account_challenged, reconcile_challenge_vnc, recover_cleared_challenge_missions, recovered_challenge_mission_ids

PATROL_LOG_MAX_LINES = 200
STALE_TMP_AGE_SEC = 3600
DEFAULT_PATROL_IDLE = "10m"


def _refresh_account_usage(acct, client_factory: Callable, force: bool = False, max_age_sec: int = 300) -> Optional[dict]:
    client = client_factory(acct.sock_path)
    if not hasattr(client, "get_usage"):
        return None
    code, doc = client.get_usage(force=force, max_age_sec=max_age_sec)
    if code == 200 and isinstance(doc.get("usage"), dict):
        return doc["usage"]
    return None


def _account_quota_entry(acct, qstore: QuotaStore, refresh: bool, client_factory: Callable) -> dict:
    summary = qstore.summarize_account(acct.name)
    st_doc = read_account_status(acct)
    usage = st_doc.get("usage") if isinstance(st_doc.get("usage"), dict) else None
    if refresh and st_doc.get("running") and st_doc.get("auth_state") == "OK" and not is_account_challenged(st_doc)[0]:
        live = _refresh_account_usage(acct, client_factory, force=True, max_age_sec=0)
        if live is not None:
            usage = live
    summary["chrome_usage"] = usage
    return summary


def cmd_quota(store: TaskStore, action: str = "status", opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    qstore = QuotaStore(root=store.root)
    act = str(action or "status").strip().lower()
    if act == "status":
        refresh = bool(cfg.get("refresh"))
        accounts = {
            acct.name: _account_quota_entry(acct, qstore, refresh, client_factory)
            for acct in list_accounts(root=store.root)
        }
        return {"ok": True, "action": "status", "accounts": accounts}
    account = str(cfg.get("account") or "").strip()
    if not account:
        raise TaskError("ERR_INVALID_ARGS", "Account name is required", 2)
    model = str(cfg.get("model") or "").strip().lower()
    if act == "cooldown":
        mins = int(cfg.get("minutes") or 30)
        reason = str(cfg.get("reason") or "quota_5h").strip()
        entry = qstore.mark_cooldown(account, model or "*", minutes=mins, reason=reason)
        return {"ok": True, "action": "cooldown", "cooldown": entry}
    if act == "clear":
        removed = qstore.clear_cooldown(account, model=model)
        return {"ok": True, "action": "clear", "account": account, "removed": removed}
    raise TaskError("ERR_INVALID_ARGS", f"Unknown quota action: {act!r}", 2)


_SAFE_STANDBY_REASONS = {"", "ttl_expired", "idle_timeout"}


def _try_wake_sandbox(acct, client_factory: Callable) -> Optional[dict]:
    st_doc = read_account_status(acct)
    if str(st_doc.get("mode") or "") != "standby":
        return None
    reason = str(st_doc.get("stop_reason") or "").lower()
    if reason not in _SAFE_STANDBY_REASONS:
        return None
    code, doc = client_factory(acct.sock_path).wake_supervisor()
    if code == 200 and doc.get("ok"):
        return {"account": acct.name, "prev_reason": reason or "standby"}
    return None


def _refresh_guards_and_usage(root, snaps: list, client_factory: Callable) -> list:
    woken = []
    by_name = {a.name: a for a in list_accounts(root=root)}
    for s in snaps:
        challenged = is_account_challenged(s)[0]
        acct = by_name.get(s["name"]) if (s.get("running") and s.get("auth_state") == "OK" and not challenged) else None
        if acct is None:
            continue
        hit = _try_wake_sandbox(acct, client_factory)
        if hit:
            woken.append(hit)
        _refresh_account_usage(acct, client_factory, force=False, max_age_sec=300)
    return woken


HEALTH_WINDOW_SEC = 3600
SIDENAV_FAIL_ALERT_THRESHOLD = 5


def _count_orphan_passive_tabs(st_doc: dict) -> int:
    tabs = st_doc.get("tabs") if isinstance(st_doc.get("tabs"), list) else []
    has_hub = any(t.get("role") == "HUB" for t in tabs if isinstance(t, dict))
    if not has_hub:
        return 0
    count = 0
    for tab in tabs:
        if not isinstance(tab, dict) or tab.get("role") != "PASSIVE":
            continue
        url = str(tab.get("url") or "").split("#")[0].split("?")[0].rstrip("/")
        if url.endswith("/app"):
            count += 1
    return count


def _collect_diag_health(acct_name: str, state_dir: pathlib.Path, now_ts: float, st_doc=None, active_chat_ids=None, *, ext_lagging: bool = False) -> list:
    rows = query_logs(state_dir, LogQuery(errors_only=True, since_sec=HEALTH_WINDOW_SEC, limit=500), now=now_ts)
    return _ah.summarize_diag_health(
        acct_name, rows, HEALTH_WINDOW_SEC,
        st_doc=st_doc, ext_lagging=ext_lagging, now_ts=now_ts,
        sidenav_thresh=SIDENAV_FAIL_ALERT_THRESHOLD,
        active_reload_fn=is_active_reload_budget_diag, active_chat_ids=active_chat_ids,
    )


def _check_sandbox_health(
    root,
    snaps: list,
    now_ts: Optional[float] = None,
    store: Optional[TaskStore] = None,
) -> list:
    ts_now = time.time() if now_ts is None else float(now_ts)
    by_name = {a.name: a for a in list_accounts(root=root)}
    task_index = build_task_tab_index(store) if store is not None else None
    anomalies = []
    ext_versions = {}
    latest_ext = latest_ext_version(snaps)
    for s in snaps:
        acct = by_name.get(s["name"]) if s.get("running") else None
        if acct is None:
            continue
        st_doc = read_account_status(acct)
        ext_ver = str(s.get("ext_version") or st_doc.get("ext_version") or "").strip()
        ext_versions[acct.name] = ext_ver
        ext_lagging = bool(latest_ext and parse_ext_version(ext_ver) < latest_ext)
        if st_doc.get("running") and st_doc.get("ws_connected") is False:
            anomalies.append({"account": acct.name, "kind": "ws_disconnected", "count": 1, "window_sec": 0})
        orphans = _count_orphan_passive_tabs(st_doc)
        if orphans > 0:
            anomalies.append({"account": acct.name, "kind": "orphan_passive_app_tab", "count": orphans, "window_sec": 0})
        anomalies.extend(detect_dead_stream_stall_anomalies(acct.name, st_doc, task_index=task_index))
        anomalies.extend(_ah.detect_unmounted_flagged_chats(acct.name, st_doc, now_ts=ts_now))
        anomalies.extend(_collect_diag_health(acct.name, acct.state_dir, ts_now, st_doc, _ah.collect_active_chat_ids(acct.name, st_doc, task_index), ext_lagging=ext_lagging))
    anomalies.extend(detect_ext_version_drift(ext_versions))
    return anomalies


def _mission_done_start_rec(item: object, starts: dict) -> tuple:
    if not isinstance(item, dict) or item.get("status") != "DONE":
        return "", None
    mid = str(item.get("id") or "").strip()
    if not mid:
        return "", None
    raw = starts.get(mid) or item.get("quota_start")
    return (mid, raw) if isinstance(raw, dict) else ("", None)


_ACTIVE_START_STATES = frozenset({"IN_PROGRESS", "VERIFY_PENDING", "READY_TO_MERGE", "NEEDS_MERGE"})


def _roi_keep_and_pending(missions: list, starts: dict) -> tuple:
    keep = {m["id"].strip() for m in missions if isinstance(m, dict) and m.get("status") in _ACTIVE_START_STATES and isinstance(m.get("id"), str) and m["id"].strip()}
    pending = [(item, mid, sr) for item in missions for mid, sr in (_mission_done_start_rec(item, starts),) if mid]
    keep.update(mid for _, mid, _ in pending)
    return keep, pending


def _reconcile_completed_mission_roi(root: pathlib.Path, snaps: list, qstore: QuotaStore) -> list:
    missions = read_missions_with_archive(root)
    if not missions:
        return []
    usage_by_acct = {s["name"]: s.get("usage") for s in snaps if isinstance(s, dict) and s.get("name")}
    keep_ids, pending = _roi_keep_and_pending(missions, qstore.load().get("mission_starts") or {})
    qstore.prune_inactive_mission_starts(keep_ids)
    recorded = []
    for item, mid, sr in pending:
        acct = str(sr.get("account") or "").strip()
        opts = {"model": sr.get("model") or item.get("model"), "start_usage": sr, "attempt": int(item.get("attempts") or 1)}
        rec = qstore.record_mission_done(mid, acct, end_usage=usage_by_acct.get(acct), opts=opts)
        if rec:
            recorded.append(rec)
    return recorded


def _repo_anomalies_from_state(st: dict) -> list:
    anomalies = []
    if st.get("commit_blocked"):
        anomalies.append({
            "account": "host",
            "kind": "repo_commit_blocked_harness_drift",
            "repo": st["git_root"],
            "branch": st["branch"],
            "merge_base_ref": st["merge_base_ref"],
            "merge_base_sha": st["merge_base_sha"],
            "local_main_sha": st["local_main_sha"],
            "drift_files": st["harness_drift_files"],
            "staged_count": st["staged_count"],
            "count": len(st["harness_drift_files"]),
            "window_sec": 0,
        })
    if st.get("dirty"):
        anomalies.append({
            "account": "host",
            "kind": "repo_dirty_working_tree",
            "repo": st["git_root"],
            "branch": st["branch"],
            "staged_count": st["staged_count"],
            "unstaged_count": st["unstaged_count"],
            "count": st["staged_count"] + st["unstaged_count"],
            "window_sec": 0,
        })
    return anomalies


def _check_mission_repos(root: pathlib.Path) -> tuple:
    doc = read_missions(root / DEFAULT_MISSIONS_FILE)
    if not doc:
        return [], []
    seen = set()
    summaries = []
    anomalies = []
    for item in doc.get("missions") or []:
        if not isinstance(item, dict) or item.get("status") not in ("IN_PROGRESS", "PENDING"):
            continue
        repo_raw = str(item.get("repo") or "").strip()
        if not repo_raw:
            continue
        st = inspect_repo_state(repo_raw)
        if not st.get("is_git") or st["git_root"] in seen:
            continue
        seen.add(st["git_root"])
        summaries.append({
            "repo": st["git_root"],
            "branch": st["branch"],
            "head_sha": st["head_sha"],
            "dirty": st["dirty"],
            "staged_count": st["staged_count"],
            "unstaged_count": st["unstaged_count"],
            "commit_blocked": st["commit_blocked"],
            "commit_block_reason": st["commit_block_reason"],
            "merge_base_ref": st["merge_base_ref"],
            "merge_base_sha": st["merge_base_sha"],
            "local_main_sha": st["local_main_sha"],
            "harness_drift_files": st["harness_drift_files"],
        })
        anomalies.extend(_repo_anomalies_from_state(st))
    return summaries, anomalies


def _cleanup_terminal_worktrees(root: pathlib.Path) -> list:
    missions = read_missions_with_archive(root)
    if not missions:
        return []
    cleaned = []
    for item in missions:
        if item.get("status") not in ("DONE", "PARKED_NEEDS_DECISION", "PROMOTED"):
            continue
        wt_path = str(item.get("worktree_path") or "").strip()
        repo_raw = str(item.get("repo") or "").strip()
        if wt_path and repo_raw and cleanup_clean_worktree(repo_raw, wt_path):
            cleaned.append(str(item.get("id") or wt_path))
    return cleaned


def _record_sandbox_halts(snaps: list, qstore: QuotaStore, vnc_by_acct: Optional[dict] = None) -> list:
    clear_recovered_captcha_cooldowns(qstore, snaps)
    alerts = []
    for s in snaps:
        if is_dormant_sandbox(s):
            continue
        challenged, fallback = is_account_challenged(s)
        if challenged:
            reason = str(s.get("recent_halt_reason") or "").lower() or fallback
            vinfo = (vnc_by_acct or {}).get(s["name"]) or {}
            alerts.append({"account": s["name"], "reason": reason, "vnc_port": s.get("vnc_port"), "vnc_url": vinfo.get("vnc_url")})
    return alerts


def _inspect_active_tasks(store: TaskStore, qstore: QuotaStore, client_factory: Callable) -> tuple:
    active = cmd_ls(store, show_all=False, client_factory=client_factory).get("tasks") or []
    summaries = []
    quota_hits = []
    for task in active:
        tid = str(task.get("task_id") or "")
        try:
            snap = cmd_read(store, tid, full=True, client_factory=client_factory)
        except TaskError as exc:
            summaries.append({"task_id": tid, "account": task.get("account"), "status": "ERROR", "error": exc.code})
            continue
        sig = detect_quota_signal(snap.get("latest_response") or "")
        if sig:
            model = str(snap.get("model") or "neon")
            qstore.mark_cooldown(snap["account"], model, minutes=60, reason=f"quota_5h:{sig}")
            quota_hits.append({"task_id": tid, "account": snap["account"], "model": model, "signal": sig})
        taint = handle_patrol_policy_taint(store.root, snap)
        summaries.append({
            "task_id": tid,
            "account": snap.get("account"),
            "model": snap.get("model"),
            "status": "POLICY_TAINTED" if taint else snap.get("status"),
            "turn_seq": snap.get("turn_seq"),
            "halt_reason": (taint.get("reason") or "policy_tainted") if taint else (snap.get("halt_reason") or ""),
        })
    return summaries, quota_hits


_safe_reclaim_completed_task = safe_reclaim_completed_task
_safe_reclaim_terminal_mission_task = safe_reclaim_terminal_mission_task


_CONTROL_ROLE_TITLES = (
    ("meta_audit", META_TITLE),
    (MINI_OBSERVER_ROLE, MINI_OBSERVER_TITLE),
    (EXCEPTION_WAKE_ROLE, EXCEPTION_WAKE_TITLE),
)


def _read_json_dict(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _live_lease_ids_by_account(root: pathlib.Path, client_factory: Callable) -> dict:
    live = {}
    for acct in list_accounts(root=root):
        try:
            st, doc = client_factory(acct.sock_path).list_leases()
        except Exception:
            continue
        if st == 200 and isinstance(doc, dict) and doc.get("ok"):
            live[acct.name] = {str(i.get("lease_id")) for i in (doc.get("leases") or []) if isinstance(i, dict) and i.get("lease_id")}
    return live


def _control_role_of_task(rec: dict, tracked_ids: dict) -> str:
    role = str(rec.get("role") or "").strip().lower()
    if role in ("oneshot", "sync_skills"):
        return "oneshot"
    if role in ("meta_audit", MINI_OBSERVER_ROLE, "observer", "brain", "critic", "quota_harvester", EXCEPTION_WAKE_ROLE, "commit_worker") or role.startswith("brain:"):
        return "brain" if role.startswith("brain:") else role
    title_lc = str(rec.get("title") or rec.get("requested_title") or "").strip().lower()
    if title_lc.startswith(("sync-skills", "skill sync", "skill archive synchronization")):
        return "oneshot"
    tid = str(rec.get("task_id") or "")
    for r, title in _CONTROL_ROLE_TITLES:
        if (tid and tracked_ids.get(r) == tid) or task_title_match_rank(rec, title, role=r) > 0:
            return r
    return ""


def _resolve_role_current_id(role: str, tracked_id: str, all_tasks: list, tracked_ids: dict) -> str:
    if tracked_id:
        return tracked_id
    role_tasks = [r for r in all_tasks if _control_role_of_task(r, tracked_ids) == role]
    for rec in reversed(role_tasks):
        if rec.get("status") == "ACTIVE":
            return str(rec.get("task_id") or "")
    return str(role_tasks[-1].get("task_id") or "") if role_tasks else ""


def _current_control_ids(root: pathlib.Path, all_tasks: list) -> tuple:
    tracked_ids = {"meta_audit": str(_read_json_dict(root / META_STATE_FILE).get("last_task_id") or "")}
    return tracked_ids, {"meta_audit": _resolve_role_current_id("meta_audit", tracked_ids["meta_audit"], all_tasks, tracked_ids)}


def _release_halted_task(store: TaskStore, tid: str, client_factory: Callable) -> bool:
    try:
        cmd_rm(store, tid, client_factory=client_factory)
    except TaskError:
        return False
    return True

def _halted_lease_anomaly(rec: dict) -> dict:
    return {"account": str(rec.get("account") or ""), "kind": "orphaned_halted_lease", "task_id": str(rec.get("task_id") or ""), "lease_id": str(rec.get("lease_id") or ""), "halt_reason": str(rec.get("halt_reason") or ""), "count": 1, "window_sec": 0}


def _is_superseded_control(role: str, tid: str, current_ids: dict) -> bool:
    if role in ("brain", MINI_OBSERVER_ROLE, "observer", "critic", "quota_harvester", EXCEPTION_WAKE_ROLE, "commit_worker"):
        return True
    return role == "meta_audit" and bool(current_ids.get(role)) and tid != current_ids.get(role)


def _should_reclaim_completed_control(role: str, rec: dict, ctx: dict) -> bool:
    raw_role = str(rec.get("role") or "").strip().lower()
    if raw_role == "worker" or str(rec.get("task_id") or "") in (ctx.get("in_progress_workers") or ()):
        return False
    return role in ("meta_audit", MINI_OBSERVER_ROLE, "observer", "brain", "critic", "quota_harvester", EXCEPTION_WAKE_ROLE, "oneshot", "commit_worker") or (
        bool(rec.get("auto_release")) and raw_role in ("", "oneshot", "sync_skills")
    )


def _reclaim_completed_control_leases(store: TaskStore, all_tasks: list, ctx: dict, client_factory: Callable) -> list:
    reclaimed = []
    now_ts = time.time() if ctx.get("now_ts") is None else float(ctx["now_ts"])
    devd_ts = load_recent_devd_sid_ts(now_ts=now_ts) if ctx.get("recent_devd_sid_ts") is None else ctx["recent_devd_sid_ts"]
    for rec in all_tasks:
        tid = str(rec.get("task_id") or "")
        if not tid or tid in ctx["done"] or rec.get("status") != "ACTIVE":
            continue
        role = _control_role_of_task(rec, ctx["tracked"])
        live_st = str(ctx["live_status"].get(tid) or "").strip().upper()
        if not can_reclaim_lease(role, {"status": live_st}, rec, now_ts=now_ts, recent_devd_sid_ts=devd_ts)[0]:
            continue
        if _should_reclaim_completed_control(role, rec, ctx) and _safe_reclaim_completed_task(store, tid, client_factory, now_ts=now_ts, recent_devd_sid_ts=devd_ts):
            reclaimed.append(tid)
            ctx["done"].add(tid)
    return reclaimed


def _is_halted_with_live_lease(rec: dict, tid: str, ctx: dict) -> bool:
    if rec.get("status") != "HALTED" and ctx["live_status"].get(tid) != "HALTED":
        return False
    lid = str(rec.get("lease_id") or "")
    return bool(lid and lid in ctx["live_leases"].get(str(rec.get("account") or ""), set()))


def _audit_halted_leases(store: TaskStore, all_tasks: list, ctx: dict, client_factory: Callable) -> tuple:
    reclaimed = []
    anomalies = []
    for rec in all_tasks:
        tid = str(rec.get("task_id") or "")
        if not tid or tid in ctx["done"] or not _is_halted_with_live_lease(rec, tid, ctx):
            continue
        role = _control_role_of_task(rec, ctx["tracked"])
        if _is_superseded_control(role, tid, ctx["current"]) and _release_halted_task(store, tid, client_factory):
            reclaimed.append(tid)
            ctx["done"].add(tid)
            continue
        anomalies.append(_halted_lease_anomaly(rec))
    return reclaimed, anomalies


def _reclaim_control_and_audit_halted_leases(store: TaskStore, tasks: list, already_reclaimed: set, client_factory: Callable, cfg: Optional[dict] = None) -> tuple:
    all_tasks = store.list_tasks()
    tracked_ids, current_ids = _current_control_ids(store.root, all_tasks)
    now_ts = time.time()
    ctx = {
        "tracked": tracked_ids, "current": current_ids, "done": set(already_reclaimed),
        "live_status": {str(t.get("task_id") or ""): str(t.get("status") or "") for t in tasks},
        "live_leases": _live_lease_ids_by_account(store.root, client_factory),
        "in_progress_workers": collect_in_progress_worker_ids(store.root),
        "now_ts": now_ts,
        "recent_devd_sid_ts": load_recent_devd_sid_ts(now_ts=now_ts),
    }
    completed_reclaimed = _reclaim_completed_control_leases(store, all_tasks, ctx, client_factory)
    halted_reclaimed, halted_anomalies = _audit_halted_leases(store, all_tasks, ctx, client_factory)
    return completed_reclaimed + halted_reclaimed, halted_anomalies


_reclaim_finished_mission_leases = reclaim_mission_leases


def _cleanup_stale_tmp_files(root: pathlib.Path, max_age_sec: int = STALE_TMP_AGE_SEC) -> int:
    if not root.is_dir():
        return 0
    now_ts = time.time()
    removed = 0
    for item in root.iterdir():
        name = item.name
        if not (name.startswith("tmp") or ".tmp." in name):
            continue
        try:
            if item.is_symlink() or not item.is_file():
                continue
            if (now_ts - item.stat().st_mtime) < max_age_sec:
                continue
            item.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _compact_repo_health_for_log(items: list) -> list:
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        drift = item.get("harness_drift_files")
        cnt = item.get("harness_drift_count")
        if cnt is None:
            cnt = len(drift) if isinstance(drift, list) else 0
        row = {"repo": pathlib.Path(str(item.get("repo") or "")).name or str(item.get("repo") or "")}
        if cnt:
            row["harness_drift_count"] = int(cnt)
        out.append(row)
    return out


def _compact_log_counts(entry: dict) -> dict:
    out = {}
    for src, dst in (("health_anomalies", "anomaly_count"), ("stuck_worker_tabs", "stuck_worker_count"), ("quota_alerts", "quota_alert_count")):
        val = entry.get(src)
        if isinstance(val, list) and val:
            out[dst] = len(val)
    sup = entry.get("supervised")
    disp = sup.get("dispatched") if isinstance(sup, dict) else None
    if isinstance(disp, list) and disp:
        out["dispatched_count"] = len(disp)
    return out


def _compact_patrol_log_entry(entry: dict) -> dict:
    comp = {
        "ok": bool(entry.get("ok", True)),
        "ts": str(entry.get("ts") or ""),
        "runnable_demand": resolve_logged_runnable_demand(entry),
        "reclaimed_count": int(entry.get("reclaimed_count") or 0),
    }
    if isinstance(entry.get("accounts"), list):
        comp["accounts"] = [{"name": str(a.get("name") or ""), "turns_5h": int(a.get("turns_5h") or 0)} for a in entry["accounts"] if isinstance(a, dict)]
    if isinstance(entry.get("active_tasks"), list):
        comp["active_tasks"] = [{"status": str(t.get("status") or "")} for t in entry["active_tasks"] if isinstance(t, dict)]
    if isinstance(entry.get("repo_health"), list) and entry["repo_health"]:
        comp["repo_health"] = _compact_repo_health_for_log(entry["repo_health"])
    comp.update(_compact_log_counts(entry))
    return comp


def _append_patrol_log(root: pathlib.Path, entry: dict) -> None:
    log_path = root / "patrol_log.jsonl"
    compact_entry = _compact_patrol_log_entry(entry)
    with _FileLock(root / ".patrol.lock"):
        lines = []
        if log_path.is_file():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
        lines.append(json.dumps(compact_entry, ensure_ascii=False, separators=(",", ":")))
        lines = lines[-PATROL_LOG_MAX_LINES:]
        write_text_atomic(log_path, "\n".join(lines) + "\n")
        write_json_atomic(root / "patrol_status.json", entry)
        _cleanup_stale_tmp_files(root)


def _maybe_run_portfolio(store: TaskStore, snaps: list, cfg: dict) -> Optional[dict]:
    if not cfg.get("portfolio"):
        return None
    p_opts = cfg.get("portfolio_opts") if isinstance(cfg.get("portfolio_opts"), dict) else {}
    return run_portfolio_patrol(store, snaps, opts=p_opts)


def _collect_patrol_human_actions(root: pathlib.Path, snaps: list, sandbox_alerts: list, health_anomalies: list, supervised: Optional[dict]) -> list:
    mdoc = read_missions(root / DEFAULT_MISSIONS_FILE) or {}
    blocked = supervised.get("repo_blocked") if isinstance(supervised, dict) else []
    active_snaps = [s for s in snaps if not is_dormant_sandbox(s)]
    return collect_needs_human_action({"sandboxes": active_snaps, "sandbox_alerts": sandbox_alerts, "health_anomalies": health_anomalies, "repo_blocked": blocked or [], "missions": mdoc.get("missions") or []})


def _append_dispatcher_stale(root: pathlib.Path, anomalies: list) -> None:
    hit = detect_dispatcher_stale_anomaly(root)
    if hit is not None:
        anomalies.append(hit)


def _build_patrol_quota_view(root: pathlib.Path, snaps: list, active_tasks: Optional[list] = None) -> tuple:
    now_ts = time.time()
    live_statuses = {str(t.get("task_id") or ""): str(t.get("status") or "").upper() for t in (active_tasks or []) if isinstance(t, dict) and t.get("task_id")}
    in_flight = collect_in_flight_leases(root, live_statuses=live_statuses)
    latest_ext = latest_ext_version(snaps)
    policy = build_budget_policy(root=root, now_ts=now_ts)
    budgets = [
        build_account_budget(s, latest_ext=latest_ext, now_ts=now_ts, in_flight_meta=in_flight.get(s["name"]))
        for s in snaps
    ]
    by_name = {b.name: summarize_account_quota(b, policy) for b in budgets}
    p = compute_pacing_state(budgets, policy)
    pacing = {
        "state": p.state,
        "effective_concurrency": p.effective_concurrency,
        "target_concurrency": p.target_concurrency,
        "reason": p.reason,
        "weighted_remaining_units": p.weighted_remaining_units,
        "model_5h_costs": dict(policy.model_5h_costs),
    }
    deferrals = []
    dpath = root / DISPATCHER_STATE_FILE
    if dpath.is_file():
        try:
            ddoc = json.loads(dpath.read_text(encoding="utf-8"))
            if isinstance(ddoc, dict) and isinstance(ddoc.get("deferred_missions"), list):
                deferrals = ddoc["deferred_missions"]
        except (OSError, json.JSONDecodeError):
            pass
    return by_name, pacing, deferrals


def _run_patrol_supervision(store: TaskStore, cfg: dict, state: tuple, client_factory: Callable) -> tuple:
    health_anomalies, stuck_worker_tabs, acct_quota, pacing_summary, quota_hits, all_reclaimed, sentinel_res = state
    if not cfg.get("supervise"):
        return None, None, None, None, None, None, sentinel_res
    from task.epic_gate import reconcile_epics_final_gate
    from task.merge_queue import drain_merge_queue, prune_resolved_dirty_anomalies

    primary_commit = drain_merge_queue(store, opts=cfg.get("primary_commit_opts"), client_factory=client_factory)
    prune_resolved_dirty_anomalies(health_anomalies, primary_commit.get("committed_repos") or [])
    rot_stalls, wake_anoms = prepare_supervision_anomalies(store, health_anomalies, stuck_worker_tabs, acct_quota, client_factory)
    all_reclaimed.extend(rot_stalls)
    supervised = run_mission_tick(store, client_factory=client_factory)
    sentinel_res = filter_sentinel_after_supervision(sentinel_res, supervised)
    epic_gate = reconcile_epics_final_gate(store, opts=cfg.get("epic_opts"), client_factory=client_factory)
    exc_triggers = collect_exception_triggers(wake_anoms, supervised)
    exception_wake = None
    if exc_triggers:
        exc_ctx = {"health_anomalies": wake_anoms[:5], "pacing": pacing_summary, "quota_alerts": quota_hits}
        exception_wake = wake_exception_handler(store, exc_triggers, opts={"context": exc_ctx}, client_factory=client_factory)
    from task.meta_efficacy import has_ready_p0_mission
    ladder_ctx = {"sentinel": sentinel_res, "supervised": supervised, "wake_anoms": wake_anoms, "reactive_fn": maybe_trigger_reactive_meta_audit}
    reactive_meta, mini_observer = run_escalation_ladder(store, ladder_ctx, client_factory=client_factory)
    if has_ready_p0_mission(store.root):
        supervised = run_mission_tick(store, force=True, client_factory=client_factory)
    return supervised, exception_wake, reactive_meta, mini_observer, epic_gate, primary_commit, sentinel_res

def _attach_vnc_state(snaps: list, vnc_ux: dict) -> None:
    for s in snaps:
        vinfo = vnc_ux["by_account"].get(s.get("name")) or {}
        s["needs_human_action"], s["vnc_url"] = bool(vinfo.get("needs_human_action")), vinfo.get("vnc_url")


def _refresh_snap_quotas(snaps: list, qstore: QuotaStore, quota_hits: list) -> None:
    if quota_hits:
        for s in snaps:
            s["quota"] = qstore.summarize_account(s["name"])


def _resolve_parity_opts(cfg: dict, client_factory: Callable) -> dict:
    parity_opts = dict(cfg.get("parity_opts") or {})
    if client_factory is not UnixLeaseClient and "auto_reload" not in parity_opts and "restart_fn" not in parity_opts:
        parity_opts["auto_reload"] = False
    return parity_opts


def _resolve_dormant_wake_opts(cfg: dict, client_factory: Callable) -> dict:
    wake_opts = dict(cfg.get("dormant_wake_opts") or {})
    if client_factory is not UnixLeaseClient and "auto_wake" not in wake_opts and "start_fn" not in wake_opts:
        wake_opts["auto_wake"] = False
    return wake_opts


def cmd_patrol(store: TaskStore, opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    qstore = QuotaStore(root=store.root)
    lease_gc = reconcile_live_leases(store, client_factory=client_factory)
    snaps = list_account_snapshots(root=store.root, client_factory=client_factory)
    vnc_ux = reconcile_challenge_vnc(store.root, snaps, opts=cfg.get("vnc_opts"))
    _attach_vnc_state(snaps, vnc_ux)
    sandbox_alerts = _record_sandbox_halts(snaps, qstore, vnc_by_acct=vnc_ux["by_account"])
    challenge_recovered = recover_cleared_challenge_missions(store, snaps)
    captcha_missions_recovered = recovered_challenge_mission_ids(challenge_recovered)
    health_anomalies = _check_sandbox_health(store.root, snaps, store=store)
    prev_cands = _read_json_dict(store.root / "patrol_status.json").get("unmounted_flagged_candidates") or {}
    health_anomalies, unmounted_cands = _ah.confirm_unmounted_flagged_chats(health_anomalies, prev_cands, time.time())
    stuck_worker_tabs = extract_stuck_worker_tabs(health_anomalies)
    _reconcile_completed_mission_roi(store.root, snaps, qstore)
    repo_health, repo_anomalies = _check_mission_repos(store.root)
    health_anomalies.extend(repo_anomalies)
    ci_watch = poll_post_push_ci(store, opts=cfg.get("ci_watch_opts"))
    health_anomalies.extend(ci_watch.get("anomalies") or [])
    woken = _refresh_guards_and_usage(store.root, snaps, client_factory)
    vnc_stopped = reap_idle_vnc(snaps, runner=cfg["vnc_runner"]) if cfg.get("vnc_runner") else (reap_idle_vnc(snaps) if client_factory is UnixLeaseClient else [])
    tasks, quota_hits = _inspect_active_tasks(store, qstore, client_factory)
    control_reclaimed, halted_anomalies = _reclaim_control_and_audit_halted_leases(store, tasks, set(), client_factory, cfg=cfg)
    pruned = cmd_prune(store, idle_spec=str(cfg.get("idle") or DEFAULT_PATROL_IDLE), client_factory=client_factory)
    pruned_ids = list(pruned.get("reclaimed_ids") or [])
    stuck_worker_ids = {str(a.get("task_id") or "") for a in stuck_worker_tabs if a.get("task_id")}
    base_reclaimed = set(control_reclaimed) | set(pruned_ids)
    mission_reclaimed = _reclaim_finished_mission_leases(store, tasks, base_reclaimed, client_factory, stuck_worker_ids=stuck_worker_ids)
    _refresh_snap_quotas(snaps, qstore, quota_hits)
    saturated_reclaimed = reclaim_saturated_sandbox_leases(store, snaps, tasks, base_reclaimed | set(mission_reclaimed), client_factory)
    health_anomalies.extend(halted_anomalies)
    worktrees_cleaned = _cleanup_terminal_worktrees(store.root)
    mem_maint, mem_summary = run_memory_maintenance(root=store.root), get_memory_summary(root=store.root)
    all_reclaimed = list(dict.fromkeys(list(lease_gc.get("reaped_task_ids") or []) + pruned_ids + mission_reclaimed + control_reclaimed + saturated_reclaimed))
    routine_pool_yield = append_routine_yield_anomaly(store.root, health_anomalies)
    spool_summary = process_spool_inbox(store.root)
    orphan_reconciled = run_patrol_orphan_reconciler(store, tasks, client_factory)
    readiness_map = build_parity_readiness_map(snaps)
    parity = run_idle_parity_gate(store.root, snaps, opts=_resolve_parity_opts(cfg, client_factory))
    skills_sync = auto_sync_idle_sandboxes(store, snaps, opts=cfg.get("skills_sync_opts"), client_factory=client_factory)
    acct_quota, pacing_summary, routing_deferrals = _build_patrol_quota_view(store.root, snaps, active_tasks=tasks)
    portfolio_patrol, runnable_demand = _maybe_run_portfolio(store, snaps, cfg), _count_mission_demand(store.root)[2]
    dormant_woken = wake_dormant_sandboxes(store.root, snaps, runnable_demand, opts=_resolve_dormant_wake_opts(cfg, client_factory))
    sentinel_res = evaluate_l05_sentinel(store.root, {"snaps": snaps, "acct_quota": acct_quota, "health_anomalies": health_anomalies, "tasks": tasks, "runnable_demand": runnable_demand, "submit_events": lease_gc.get("reaped")})
    supervised, exception_wake, reactive_meta, mini_observer, epic_gate, primary_commit, sentinel_res = _run_patrol_supervision(
        store, cfg, (health_anomalies, stuck_worker_tabs, acct_quota, pacing_summary, quota_hits, all_reclaimed, sentinel_res), client_factory,
    )
    _append_dispatcher_stale(store.root, health_anomalies)
    needs_human = _collect_patrol_human_actions(store.root, snaps, sandbox_alerts, health_anomalies, supervised)
    entry = {
        "ok": True,
        "ts": utc_now_iso(),
        "accounts": [format_patrol_account_row(s, acct_quota, readiness_map) for s in snaps],
        "parity": parity,
        "skills_sync": skills_sync,
        "pacing": pacing_summary,
        "routing_deferrals": routing_deferrals,
        "sandbox_alerts": sandbox_alerts,
        "captcha_missions_recovered": captcha_missions_recovered,
        "needs_human_action": needs_human or vnc_ux["needs_human_action"],
        "vnc_actions": vnc_ux["actions"],
        "challenge_missions_recovered": challenge_recovered,
        "health_anomalies": health_anomalies,
        "unmounted_flagged_candidates": unmounted_cands,
        "routine_pool_yield": routine_pool_yield,
        "stuck_worker_tabs": stuck_worker_tabs,
        "repo_health": repo_health,
        "guards_woken": woken,
        "dormant_woken": dormant_woken,
        "vnc_stopped": vnc_stopped,
        "active_tasks": tasks,
        "quota_alerts": quota_hits,
        "runnable_demand": runnable_demand,
        "sentinel": sentinel_res,
        "mission_roi": qstore.summarize_mission_roi(),
        "memory": {**mem_summary, "pruned_ids": mem_maint["prune"]["pruned_ids"], "rehabilitated_ids": mem_maint["prune"].get("rehabilitated_ids", [])},
        "reclaimed_count": len(all_reclaimed),
        "reclaimed_ids": all_reclaimed,
        "lease_gc": lease_gc,
        "mission_reclaimed_ids": mission_reclaimed,
        "control_reclaimed_ids": control_reclaimed,
        "saturated_reclaimed_ids": saturated_reclaimed,
        "worktrees_cleaned": worktrees_cleaned,
        "portfolio_patrol": portfolio_patrol,
        "supervised": supervised,
        "exception_wake": exception_wake,
        "reactive_meta": reactive_meta,
        "mini_observer": mini_observer,
        "epic_gate": epic_gate,
        "primary_commit": primary_commit,
        "ci_watch": ci_watch,
        "orphan_reconciled": orphan_reconciled,
        "spool": spool_summary,
        "watchers_summary": build_watchers_summary(store.root),
    }
    _append_patrol_log(store.root, entry)
    write_snapshot_file(store, client_factory=client_factory)
    return entry
