"""Level-triggered orphan mission state reconciler with 0-token verified mechanical salvage."""

from datetime import datetime, timezone
import pathlib
import time
from typing import Callable, Mapping, Optional, Sequence

from swarm.git_ops import ensure_git_identity_env, run_git
from task.blocker_routing import is_routine_auto_mission
from task.integrator import apply_routine_auto_drop
from task.invariants import can_enter_verify, probe_worktree_verify_state
from task.store import _FileLock, parse_iso_ts

ORPHAN_RECONCILE_GRACE_SEC = 180
_DEAD_LEASE_STATUSES = frozenset({"RELEASED", "HALTED", "FAILED", "DEAD", "EXPIRED", "CLOSED", "NONE"})
_PROTECTED_SUFFIXES = ("ops/harnesscheck.py", "ops/verify-harness.sh", "tests/test_harness_gates.py")
_SAFE_ENV_BASENAMES = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})


def _iso_from_ts(now_ts: float) -> str:
    return datetime.fromtimestamp(float(now_ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def _parse_ts(raw: object) -> float:
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else float(parse_iso_ts(raw) or 0.0)

def _norm_rel(raw: object) -> str:
    rel = str(raw or "").strip().strip('"').replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.lstrip("/")

def _is_protected_path(rel: str) -> bool:
    if not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    is_env = base == ".env" or (base.startswith(".env.") and base not in _SAFE_ENV_BASENAMES)
    return is_env or rel == "secrets" or rel.startswith("secrets/") or "/secrets/" in rel or any(rel == s or rel.endswith("/" + s) for s in _PROTECTED_SUFFIXES)

def find_protected_salvage_paths(paths: Sequence[str]) -> list[str]:
    """Return any modified or untracked paths touching protected harness or secret locations."""
    return list(dict.fromkeys(r for r in (_norm_rel(p) for p in (paths or ())) if _is_protected_path(r)))

def _list_worktree_dirty_files(wt_path: pathlib.Path) -> list[str]:
    res = run_git(wt_path, ["status", "--porcelain", "--untracked-files=all"], check=False)
    if res.returncode != 0:
        return []
    raws = (ln[3:].strip() for ln in res.stdout.splitlines() if len(ln) >= 4)
    return list(dict.fromkeys(r for r in (_norm_rel(x.split(" -> ", 1)[-1]) for x in raws) if r))

def _collect_dirty_files(mission: Mapping, wt_state: Mapping) -> list[str]:
    files = list(dict.fromkeys(_norm_rel(x) for k in ("dirty_files", "modified_files", "untracked_files", "changed_files") for x in (wt_state.get(k) or ()) if _norm_rel(x)))
    wt_raw = str(wt_state.get("worktree_path") or mission.get("worktree_path") or "").strip()
    wt_path = pathlib.Path(wt_raw).expanduser() if wt_raw else None
    if wt_path is not None and wt_path.is_dir() and (wt_path / ".git").exists():
        files.extend(r for r in _list_worktree_dirty_files(wt_path) if r not in files)
    return files

def _default_salvage_commit(mission: Mapping, wt_state: Mapping) -> tuple[bool, str]:
    wt_raw = str(wt_state.get("worktree_path") or mission.get("worktree_path") or "").strip()
    wt_path = pathlib.Path(wt_raw).expanduser() if wt_raw else None
    if wt_path is None or not wt_path.is_dir():
        return False, "missing_worktree_path"
    add = run_git(wt_path, ["add", "-A"], check=False)
    if add.returncode != 0:
        return False, f"git_add_failed:{(add.stderr or add.stdout or '').strip()[:160]}"
    mid = str(mission.get("id") or "mission").strip()
    commit = run_git(wt_path, ["commit", "-m", f"chore(norn): mechanical salvage commit for verified {mid}"], check=False, env=ensure_git_identity_env())
    if commit.returncode != 0:
        run_git(wt_path, ["reset"], check=False)
        return False, f"commit_hook_failed:{(commit.stderr or commit.stdout or 'pre-commit hook failed').strip()[:160]}"
    return True, run_git(wt_path, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip() or "committed"

def _invoke_salvage_commit(mission: Mapping, wt_state: Mapping, salvage_commit_fn: Optional[Callable]) -> tuple[bool, str]:
    res = (salvage_commit_fn or _default_salvage_commit)(mission, wt_state)
    if isinstance(res, tuple) and len(res) >= 2:
        return bool(res[0]), str(res[1] or "")
    if isinstance(res, Mapping):
        ok = bool(res.get("ok"))
        return ok, str(res.get("commit_sha") or res.get("reason") or ("ok" if ok else "salvage_failed"))
    return bool(res), "committed" if res else "salvage_failed"

def _resolve_commit_count(mission: Mapping, wt_state: Mapping) -> Optional[int]:
    integ = mission.get("integration") if isinstance(mission.get("integration"), Mapping) else {}
    integ_count = integ.get("commit_count")
    if str(integ.get("reason") or "").strip() == "worktree_uncommitted_changes" and integ_count is not None:
        return int(integ_count)
    vals = (wt_state.get("commit_count"), wt_state.get("ahead_count"), integ_count)
    return next((int(v) for v in vals if v is not None), None)

def _drop_or_requeue_failed_mission(mission: dict, from_status: str, reason: str, now_iso: str) -> dict:
    mid = str(mission.get("id") or "").strip()
    if from_status == "NEEDS_MERGE" and is_routine_auto_mission(mission):
        cleanup = apply_routine_auto_drop(mission, reason=reason, now_iso=now_iso)
        return {"mission_id": mid, "action": "auto_dropped", "from": from_status, "to": "AUTO_DROPPED", "reason": reason, "cleanup": cleanup}
    attempts, max_attempts = int(mission.get("attempts") or 0), max(1, int(mission.get("max_attempts") or 3))
    if attempts < max_attempts:
        prev, note = str(mission.get("notes") or "").strip(), f"Reconciled {from_status}->PENDING ({reason})"
        mission.update({"status": "PENDING", "verified": False, "needs_verification": False, "reopen_reason": reason, "reconciled_at": now_iso, "notes": f"{prev} | {note}" if prev else note})
        act = "in_progress_requeued_pending" if from_status == "IN_PROGRESS" else "requeued_pending"
        return {"mission_id": mid, "action": act, "from": from_status, "to": "PENDING", "reason": reason, "attempts": attempts, "max_attempts": max_attempts}
    if is_routine_auto_mission(mission):
        cleanup = apply_routine_auto_drop(mission, reason=f"max_attempts_exhausted:{reason}", now_iso=now_iso)
        return {"mission_id": mid, "action": "auto_dropped", "from": from_status, "to": "AUTO_DROPPED", "reason": f"max_attempts_exhausted:{reason}", "cleanup": cleanup}
    halt_reason = f"max_attempts_exhausted:{reason}"
    mission.update({"status": "HALTED", "halt_reason": halt_reason, "last_halt_reason": halt_reason, "halted_at": now_iso, "needs_verification": False, "reconciled_at": now_iso})
    return {"mission_id": mid, "action": "halted_attempts_exhausted", "from": from_status, "to": "HALTED", "reason": reason, "attempts": attempts, "max_attempts": max_attempts}

def _attempt_verified_salvage(mission: dict, wt_state: Mapping, dirty_files: list[str], now_iso: str, salvage_commit_fn: Optional[Callable]) -> tuple[Optional[dict], str]:
    protected = find_protected_salvage_paths(dirty_files)
    if protected:
        return None, f"protected_paths:{','.join(protected[:5])}"
    ok, detail = _invoke_salvage_commit(mission, wt_state, salvage_commit_fn)
    if not ok:
        return None, detail or "salvage_commit_failed"
    integ = dict(mission.get("integration") or {})
    integ.update({"commit_count": 1, "salvaged": True, "salvaged_sha": detail, "ready_for_merge": True, "reason": "salvaged_ready_for_merge"})
    mission.update({"integration": integ, "salvage_ready_for_merge": True, "reconciled_at": now_iso})
    return {"mission_id": str(mission.get("id") or "").strip(), "action": "salvage_commit_ready_for_merge", "from": "NEEDS_MERGE", "to": "NEEDS_MERGE", "commit_sha": detail}, ""

def _reconcile_needs_merge(mission: dict, wt_state: Mapping, now_iso: str, salvage_commit_fn: Optional[Callable]) -> Optional[dict]:
    integ = mission.get("integration") if isinstance(mission.get("integration"), Mapping) else {}
    if mission.get("salvage_ready_for_merge") or (integ.get("salvaged") and int(integ.get("commit_count") or 0) >= 1):
        return None
    commit_count = _resolve_commit_count(mission, wt_state)
    if commit_count is None or commit_count > 0:
        return None
    dirty_files = _collect_dirty_files(mission, wt_state)
    if bool(mission.get("verified")):
        if not (bool(wt_state.get("dirty")) or dirty_files):
            return None
        act, fail_reason = _attempt_verified_salvage(mission, wt_state, dirty_files, now_iso, salvage_commit_fn)
        return act if act is not None else _drop_or_requeue_failed_mission(mission, "NEEDS_MERGE", fail_reason, now_iso)
    return _drop_or_requeue_failed_mission(mission, "NEEDS_MERGE", "unverified_zero_commit_needs_merge", now_iso)

def _is_live_lease(lease: object) -> bool:
    return isinstance(lease, Mapping) and str(lease.get("status") or "ACTIVE").strip().upper() not in _DEAD_LEASE_STATUSES

def _lease_matches_mission(lease: object, mid: str, role_filter: str) -> bool:
    if not _is_live_lease(lease) or not mid or (role_filter == "critic") != (str(lease.get("role") or "").strip().lower() == "critic"):
        return False
    return str(lease.get("mission_id") or "").strip() == mid or mid in str(lease.get("title") or "")

def _has_live_lease_for_mission(mission: Mapping, active_leases: Mapping[str, dict], *, role_filter: str) -> bool:
    key_id = str(mission.get("critic_task_id" if role_filter == "critic" else "last_task_id") or "").strip()
    if key_id and _is_live_lease((active_leases or {}).get(key_id)):
        return True
    mid = str(mission.get("id") or "").strip()
    return any(_lease_matches_mission(lease, mid, role_filter) for lease in (active_leases or {}).values())

def _beyond_grace(now_ts: float, *candidates: object) -> bool:
    anchor = next((ts for ts in (_parse_ts(c) for c in candidates) if ts > 0.0), 0.0)
    return anchor == 0.0 or (float(now_ts) - anchor) >= ORPHAN_RECONCILE_GRACE_SEC

def _release_critic_lock_entry(hist: object, key: str) -> None:
    if key and isinstance(hist, dict) and isinstance(hist.get(key), dict):
        hist[key] = {**hist[key], "task_id": "", "ts": 0}

def _find_stale_critic_entry(mission: Mapping, critic_history: Optional[Mapping]) -> tuple[str, Optional[Mapping]]:
    if not isinstance(critic_history, Mapping):
        return "", None
    from task.critic import CRITIC_MAX_DISPATCHES, critic_dedup_key
    key = critic_dedup_key(mission, "verify_pending")
    entry = critic_history.get(key)
    has_lock = isinstance(entry, Mapping) and bool(str(entry.get("task_id") or "").strip() or entry.get("ts"))
    return (key, entry) if has_lock and int(entry.get("dispatches") or 1) < CRITIC_MAX_DISPATCHES else ("", None)

def _has_live_critic(mission: Mapping, leases: Mapping[str, dict], entry_tid: str) -> bool:
    return (bool(entry_tid) and _is_live_lease(leases.get(entry_tid))) or _has_live_lease_for_mission(mission, leases, role_filter="critic")

def _clear_verify_lock(mission: dict, hist: object, dedup_key: str, now_iso: str) -> None:
    for key in ("critic_already_dispatched", "critic_task_id", "critic_dispatched_at"):
        mission.pop(key, None)
    _release_critic_lock_entry(hist, dedup_key)
    mission["critic_lock_cleared_at"] = now_iso

def _reconcile_verify_pending(mission: dict, ctx: Mapping) -> Optional[dict]:
    if mission.get("verified"):
        return None
    hist = ctx.get("critic_history")
    dedup_key, entry = _find_stale_critic_entry(mission, hist)
    if entry is None and not any(mission.get(k) for k in ("critic_already_dispatched", "critic_task_id", "critic_dispatched_at")):
        return None
    entry_tid = str(entry.get("task_id", "")).strip() if entry else ""
    if _has_live_critic(mission, ctx["active_leases"], entry_tid):
        return None
    entry_ts = entry.get("ts") if entry else None
    if not _beyond_grace(ctx["now_ts"], entry_ts, mission.get("critic_dispatched_at"), mission.get("completed_at"), mission.get("updated_at"), mission.get("last_run_at")):
        return None
    stale_tid = str(mission.get("critic_task_id") or entry_tid).strip()
    _clear_verify_lock(mission, hist, dedup_key, ctx["now_iso"])
    act = {"mission_id": str(mission.get("id", "")).strip(), "action": "cleared_stale_critic_lock", "from": "VERIFY_PENDING", "to": "VERIFY_PENDING", "stale_task_id": stale_tid}
    return {**act, "dedup_key": dedup_key} if dedup_key else act

def _reconcile_in_progress(mission: dict, ctx: Mapping) -> Optional[dict]:
    leases, probe, now_iso = ctx["active_leases"], ctx["worktree_probe"], ctx["now_iso"]
    if _has_live_lease_for_mission(mission, leases, role_filter="worker"):
        return None
    tid = str(mission.get("last_task_id") or "").strip()
    dead = leases.get(tid) if (tid and isinstance(leases, Mapping)) else None
    dead_ts = dead.get("released_at") or dead.get("updated_at") or dead.get("last_activity_at") if isinstance(dead, Mapping) else None
    if not _beyond_grace(ctx["now_ts"], dead_ts, mission.get("last_run_at"), mission.get("started_at"), mission.get("updated_at")):
        return None
    allowed, reason = can_enter_verify(mission, (probe(mission) if callable(probe) else {}) or {})
    if allowed:
        mission.update({"status": "VERIFY_PENDING", "needs_verification": True, "completed_at": now_iso, "reconciled_at": now_iso})
        mission.pop("critic_exhausted", None)
        return {"mission_id": str(mission.get("id") or "").strip(), "action": "in_progress_to_verify_pending", "from": "IN_PROGRESS", "to": "VERIFY_PENDING", "reason": reason}
    return _drop_or_requeue_failed_mission(mission, "IN_PROGRESS", reason, now_iso)

def _reconcile_one_mission(mission: dict, ctx: Mapping) -> Optional[dict]:
    status = str(mission.get("status") or "").strip().upper()
    if status in ("READY_TO_MERGE", "NEEDS_MERGE"):
        return _reconcile_needs_merge(mission, (ctx["worktree_probe"](mission) if callable(ctx["worktree_probe"]) else {}) or {}, ctx["now_iso"], ctx["salvage_commit_fn"])
    return _reconcile_verify_pending(mission, ctx) if status == "VERIFY_PENDING" else (_reconcile_in_progress(mission, ctx) if status == "IN_PROGRESS" else None)

def _reconcile_with_ctx(missions: list[dict], ctx: Mapping) -> list[dict]:
    return [act for m in (missions or ()) if isinstance(m, dict) for act in (_reconcile_one_mission(m, ctx),) if act is not None]

def reconcile_orphan_missions(missions: list[dict], *, active_leases: Mapping[str, dict], worktree_probe: Callable, now_ts: float, salvage_commit_fn: Optional[Callable] = None) -> list[dict]:
    """Level-triggered per-tick reconciler for orphan NEEDS_MERGE, VERIFY_PENDING, and IN_PROGRESS missions."""
    return _reconcile_with_ctx(missions, {"active_leases": active_leases, "worktree_probe": worktree_probe, "now_ts": now_ts, "now_iso": _iso_from_ts(now_ts), "salvage_commit_fn": salvage_commit_fn})

def _resolve_lease_status(rec: Mapping, live: Mapping) -> object:
    store_st = str(rec.get("status") or "").strip().upper()
    return store_st if store_st in _DEAD_LEASE_STATUSES else (live.get(str(rec.get("task_id") or "")) or rec.get("status"))

def _build_active_leases(store, tasks: list) -> dict[str, dict]:
    live = {str(t["task_id"]): str(t.get("status") or "") for t in (tasks or ()) if isinstance(t, dict) and t.get("task_id")}
    return {str(r["task_id"]): {**r, "status": _resolve_lease_status(r, live)} for r in store.list_tasks() if isinstance(r, dict) and r.get("task_id")}

def _clear_meta_critic_history(root: pathlib.Path, missions_by_id: dict, actions: list[dict]) -> None:
    from task.critic import critic_dedup_key
    from task.meta_audit import META_STATE_FILE, _update_meta_state
    keys = {str(a.get("dedup_key") or critic_dedup_key(missions_by_id[a["mission_id"]], "verify_pending")) for a in actions if a.get("action") == "cleared_stale_critic_lock" and (a.get("dedup_key") or a.get("mission_id") in missions_by_id)}
    if keys and (root / META_STATE_FILE).is_file():
        _update_meta_state(root / META_STATE_FILE, lambda st: [_release_critic_lock_entry(st.get("critic_history"), k) for k in keys])

def _integrate_salvaged_actions(store, actions: list[dict], client_factory: Callable) -> None:
    from task.mission import cmd_mission
    for act in actions:
        if act.get("action") == "salvage_commit_ready_for_merge" and act.get("mission_id"):
            res = cmd_mission(store, action="integrate", opts={"id": act["mission_id"], "notes": "Auto-integrated after 0-token verified mechanical salvage"}, client_factory=client_factory)
            act["integration_status"] = str(res.get("status") or "")

def run_patrol_orphan_reconciler(store, tasks: list, client_factory: Callable, now_ts: Optional[float] = None) -> list[dict]:
    """File-locked patrol tick entrypoint: reconciles orphans and hands salvaged NEEDS_MERGE to integrator."""
    from task.meta_audit import META_STATE_FILE, _read_state
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted
    mpath = store.root / DEFAULT_MISSIONS_FILE
    if not mpath.is_file():
        return []
    leases, ts_now = _build_active_leases(store, tasks), (time.time() if now_ts is None else float(now_ts))
    hist = _read_state(store.root / META_STATE_FILE).get("critic_history")
    ctx = {"active_leases": leases, "worktree_probe": probe_worktree_verify_state, "now_ts": ts_now, "now_iso": _iso_from_ts(ts_now), "salvage_commit_fn": None, "critic_history": dict(hist) if isinstance(hist, dict) else {}}
    with _FileLock(mpath.with_name(".missions.lock")):
        doc = read_missions(mpath)
        missions = doc.get("missions") if isinstance(doc, dict) else None
        if not isinstance(missions, list):
            return []
        actions = _reconcile_with_ctx(missions, ctx)
        by_id = {str(m.get("id") or ""): m for m in missions if isinstance(m, dict) and m.get("id")}
        if actions:
            write_missions_compacted(mpath, doc)
    _clear_meta_critic_history(store.root, by_id, actions)
    _integrate_salvaged_actions(store, actions, client_factory)
    return actions
