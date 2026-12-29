import json
import pathlib
import time
from typing import Callable, Optional

from account_ctx import list_accounts
from task.exception_wake import EXCEPTION_WAKE_ROLE, EXCEPTION_WAKE_TITLE
from task.invariants import can_reclaim_lease, load_recent_devd_sid_ts
from task.meta_audit import META_STATE_FILE, META_TITLE
from task.parity import evaluate_sandbox_readiness
from task.reclamation import collect_in_progress_worker_ids, safe_reclaim_completed_task
from task.router import inspect_account
from task.sentinel import MINI_OBSERVER_ROLE, MINI_OBSERVER_TITLE
from task.service import cmd_rm
from task.store import TaskError, TaskStore, task_title_match_rank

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
        if _should_reclaim_completed_control(role, rec, ctx) and safe_reclaim_completed_task(store, tid, client_factory, now_ts=now_ts, recent_devd_sid_ts=devd_ts):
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


def _is_non_dormant_offline_row(row: object) -> bool:
    return (
        isinstance(row, dict)
        and bool(row.get("name"))
        and not row.get("running")
        and not row.get("dormant")
        and row.get("readiness_reason") != "dormant"
    )


def _apply_recovered_row(row: dict, fresh: dict) -> None:
    rd = evaluate_sandbox_readiness(fresh)
    row.update({
        "running": True,
        "dormant": False,
        "auth_state": fresh.get("auth_state", row.get("auth_state")),
        "active_leases": int(fresh.get("active_leases", row.get("active_leases") or 0)),
        "free_slots": int(fresh.get("free_slots", row.get("free_slots") or 0)),
        "readiness_reason": rd["readiness_reason"],
        "parity_ready": rd["parity_ready"],
    })


def refresh_recovered_patrol_accounts(
    root: pathlib.Path,
    entry: dict,
    client_factory: Callable,
    inspect_fn: Optional[Callable] = None,
) -> list:
    accounts = entry.get("accounts")
    targets = [r for r in accounts if _is_non_dormant_offline_row(r)] if isinstance(accounts, list) else []
    if not targets:
        return []
    by_name = {ctx.name: ctx for ctx in list_accounts(root=root)}
    probe = inspect_fn or inspect_account
    recovered = []
    for row in targets:
        ctx = by_name.get(str(row["name"]))
        if ctx is None:
            continue
        try:
            fresh = probe(ctx, client_factory=client_factory)
        except Exception:
            continue
        if isinstance(fresh, dict) and fresh.get("running"):
            _apply_recovered_row(row, fresh)
            recovered.append(str(row["name"]))
    return recovered
