"""Event-driven host dispatcher wiring task/dag_kernel.py into zero-LLM scheduling (ADR-009).

Reacts immediately to lease/state file transitions via Linux inotify + self-pipe
(with a bounded fallback timeout so systemd timer acts purely as watchdog/keepalive),
maintains 2-3 concurrent non-conflicting workers deterministically via plan_dispatch,
and wakes semantic LLM brains strictly on the 4 ADR-009 WakeTrigger events.
"""

from contextlib import nullcontext
import ctypes
import ctypes.util
from dataclasses import dataclass
import fcntl
import json
import os
import pathlib
import random
import select
import time
from typing import Callable, Optional, Sequence

from account_ctx import list_accounts, read_account_status, resolve_account
from swarm.lease_client import UnixLeaseClient
from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    DispatchDecision,
    MissionNode,
    SchedulePlan,
    WakeEvent,
    WakeTrigger,
    account_from_dict,
    mission_from_dict,
    normalize_repo_key,
    plan_dispatch,
    resolve_ready_missions,
    select_account_and_model,
)
from task.memory import build_prompt_memory_block, record_mission_outcome
from task.mission import (
    DEFAULT_MISSIONS_FILE,
    _build_worker_prompt,
    build_done_id_stubs,
    check_worker_repo_readonly,
    compact_skipped_entry,
    guard_worker_repo,
    write_missions_compacted,
)
from task.repo_guard import should_use_worktree
from task.parity import enrich_dispatch_accounts
from task.quota import QuotaStore
from task.router import (
    build_account_budget,
    build_budget_policy,
    collect_in_flight_leases,
    latest_ext_version,
    list_account_snapshots,
    summarize_account_quota,
)
from task.service import cmd_new, cmd_read, cmd_rm
from task.spool import ensure_spool_dirs, process_spool_inbox
from task.store import TaskError, TaskStore, _FileLock, parse_iso_ts, utc_now_iso, write_json_atomic

DISPATCHER_STATE_FILE = "dispatcher_state.json"
DISPATCHER_LOCK_FILE = ".dispatcher.lock"
DISPATCHER_STALE_SEC = 300
PATROL_STATUS_FILE = "patrol_status.json"
DEFAULT_FALLBACK_TIMEOUT_SEC = 30.0
DEFAULT_WAKE_COOLDOWN_SEC = 180
DEFAULT_TARGET_CONCURRENCY = 0
DEFAULT_MAX_CONCURRENCY = 0
DEFAULT_USAGE_STALE_SEC = 1800
DEFAULT_DISPATCH_STAGGER_SEC = (0.5, 1.5)
SAME_ACCOUNT_STAGGER_BONUS_SEC = 1.0

_RUNNING_TASK_STATES = frozenset({"RUNNING", "ACTIVE", "THINKING", "TOOL_RUNNING", "WAITING_APPROVAL"})
_AUTHORIZED_WAKE_TRIGGERS = frozenset(WakeTrigger)
_IN_NONBLOCK = 0x00000800
_IN_CLOEXEC = 0x00080000
_IN_WATCH_MASK = 0x00000002 | 0x00000008 | 0x00000080 | 0x00000100


@dataclass(frozen=True)
class DispatcherConfig:
    target_concurrency: int = DEFAULT_TARGET_CONCURRENCY
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    fallback_timeout_sec: float = DEFAULT_FALLBACK_TIMEOUT_SEC
    wake_cooldown_sec: int = DEFAULT_WAKE_COOLDOWN_SEC
    auto_release_completed: bool = True
    dry_run: bool = False
    force: bool = False
    dispatch_stagger_sec: tuple = DEFAULT_DISPATCH_STAGGER_SEC


def _load_libc():
    try:
        name = ctypes.util.find_library("c") or "libc.so.6"
        return ctypes.CDLL(name, use_errno=True)
    except OSError:
        return None


def _drain_fd(fd: int) -> None:
    while True:
        try:
            if not os.read(fd, 4096):
                return
        except OSError:
            return


class LeaseEventWatcher:
    """Wait/poll-free OS event watcher using Linux inotify + self-pipe fallback."""

    def __init__(self, watch_dirs: Sequence[pathlib.Path]):
        self._watch_dirs = [pathlib.Path(d) for d in watch_dirs if d]
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._inotify_fd: Optional[int] = None
        self._watch_descriptors: list = []
        self._stopped = False
        self._init_inotify()

    @property
    def has_inotify(self) -> bool:
        return self._inotify_fd is not None and bool(self._watch_descriptors)

    @property
    def stopped(self) -> bool:
        return self._stopped

    def _init_inotify(self) -> None:
        libc = _load_libc()
        if libc is None or not hasattr(libc, "inotify_init1"):
            return
        fd = int(libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC))
        if fd < 0:
            return
        self._inotify_fd = fd
        for directory in self._watch_dirs:
            if directory.is_dir():
                wd = int(libc.inotify_add_watch(fd, os.fsencode(str(directory)), _IN_WATCH_MASK))
                if wd >= 0:
                    self._watch_descriptors.append(wd)

    def notify(self) -> None:
        try:
            os.write(self._wake_w, b"1")
        except OSError:
            pass

    def stop(self) -> None:
        self._stopped = True
        self.notify()

    def wait_for_event(self, timeout_sec: float = DEFAULT_FALLBACK_TIMEOUT_SEC) -> str:
        if self._stopped:
            return "stopped"
        fds = [self._wake_r] + ([self._inotify_fd] if self._inotify_fd is not None else [])
        readable, _, _ = select.select(fds, [], [], max(0.01, float(timeout_sec)))
        if not readable:
            return "timeout"
        reason = "fs_event"
        if self._wake_r in readable:
            _drain_fd(self._wake_r)
            reason = "stopped" if self._stopped else "notify"
        if self._inotify_fd is not None and self._inotify_fd in readable:
            _drain_fd(self._inotify_fd)
        return reason

    def close(self) -> None:
        for fd in (self._wake_r, self._wake_w, self._inotify_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._inotify_fd = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def _read_json_dict(path: pathlib.Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def _load_efficiency(root: pathlib.Path) -> Optional[dict]:
    patrol = _read_json_dict(root / PATROL_STATUS_FILE)
    eff = patrol.get("efficiency") if patrol else None
    return eff if isinstance(eff, dict) else None


def _release_lease_quietly(store: TaskStore, task_id: str, client_factory: Callable) -> None:
    try:
        cmd_rm(store, task_id, client_factory=client_factory)
    except TaskError:
        pass


def _record_outcome_once(
    mission: dict,
    helped: bool,
    root: pathlib.Path,
    failure_event: Optional[dict] = None,
) -> bool:
    if mission.get("memory_outcome_recorded"):
        return False
    pb_ids = [str(pid) for pid in (mission.get("memory_playbook_ids") or []) if str(pid)]
    if not pb_ids and (helped or failure_event is None):
        return False
    record_mission_outcome(pb_ids, helped=helped, root=root, failure_event=failure_event)
    mission["memory_outcome_recorded"] = True
    return True


def _build_failure_event(mission: dict, kind: str, summary: str) -> dict:
    return {
        "kind": kind,
        "mission_id": str(mission.get("id") or ""),
        "task_id": str(mission.get("last_task_id") or ""),
        "repo": str(mission.get("repo") or ""),
        "summary": summary,
        "tags": list(mission.get("tags") or []) if isinstance(mission.get("tags"), list) else [],
    }


def _read_lease_status(store: TaskStore, task_id: str, client_factory: Callable) -> tuple:
    try:
        snap = cmd_read(store, task_id, full=False, client_factory=client_factory)
        return str(snap.get("status") or "").upper(), str(snap.get("halt_reason") or "")
    except TaskError:
        return "RELEASED", "task_missing"


def _transition_completed_mission(
    store: TaskStore,
    mission: dict,
    task_id: str,
    cfg: DispatcherConfig,
    client_factory: Callable,
) -> dict:
    mission.update({"status": "VERIFY_PENDING", "needs_verification": True, "completed_at": utc_now_iso()})
    if not cfg.dry_run:
        _record_outcome_once(mission, True, store.root)
        if cfg.auto_release_completed:
            _release_lease_quietly(store, task_id, client_factory)
    return {"mission_id": str(mission.get("id") or ""), "task_id": task_id, "from": "IN_PROGRESS", "to": "VERIFY_PENDING", "lease_status": "TURN_COMPLETED"}


def _reconcile_single_mission(
    store: TaskStore,
    mission: dict,
    cfg: DispatcherConfig,
    client_factory: Callable,
) -> Optional[dict]:
    mid = str(mission.get("id") or "")
    task_id = str(mission.get("last_task_id") or "")
    if not task_id:
        return None
    status, halt_reason = _read_lease_status(store, task_id, client_factory)
    if status in _RUNNING_TASK_STATES:
        return None
    if status == "TURN_COMPLETED":
        return _transition_completed_mission(store, mission, task_id, cfg, client_factory)
    if status == "HALTED":
        mission.update({"status": "HALTED", "last_halt_reason": halt_reason})
        if not cfg.dry_run:
            _record_outcome_once(mission, False, store.root, _build_failure_event(mission, "halt_anomaly", halt_reason or f"mission {mid} halted"))
        return {"mission_id": mid, "task_id": task_id, "from": "IN_PROGRESS", "to": "HALTED", "lease_status": status}
    attempts = int(mission.get("attempts") or 0)
    next_st = "HALTED" if attempts >= max(1, int(mission.get("max_attempts") or 3)) else "PENDING"
    mission["status"] = next_st
    if next_st == "HALTED" and not cfg.dry_run:
        _record_outcome_once(mission, False, store.root, _build_failure_event(mission, "task_failure", halt_reason or f"mission {mid} failed ({status})"))
    return {"mission_id": mid, "task_id": task_id, "from": "IN_PROGRESS", "to": next_st, "lease_status": status}


def _reconcile_terminal_memory_outcomes(doc: dict, root: pathlib.Path, dry_run: bool) -> bool:
    if dry_run:
        return False
    changed = False
    for mission in doc.get("missions") or []:
        if not isinstance(mission, dict) or mission.get("memory_outcome_recorded") is not False:
            continue
        st = str(mission.get("status") or "").upper()
        if st == "DONE":
            changed = _record_outcome_once(mission, True, root) or changed
        elif st in ("FAILED", "PARKED_NEEDS_DECISION"):
            note = str(mission.get("last_halt_reason") or mission.get("notes") or f"mission {mission.get('id', '')} {st.lower()}")
            changed = _record_outcome_once(mission, False, root, _build_failure_event(mission, "task_failure", note)) or changed
    return changed


def reconcile_running_missions(
    store: TaskStore,
    doc: dict,
    cfg: DispatcherConfig,
    client_factory: Callable = UnixLeaseClient,
) -> list:
    transitions = []
    for mission in doc.get("missions") or []:
        if not isinstance(mission, dict) or str(mission.get("status") or "").upper() != "IN_PROGRESS":
            continue
        tr = _reconcile_single_mission(store, mission, cfg, client_factory)
        if tr is not None:
            transitions.append(tr)
    return transitions


def _build_wake_prompt(event: WakeEvent, root: pathlib.Path) -> str:
    mids = ", ".join(event.mission_ids) or "fleet"
    mpath = root / DEFAULT_MISSIONS_FILE
    if event.trigger == WakeTrigger.DAG_DECOMPOSITION:
        return f"[ADR-009 Wake: dag_decomposition] Decompose epic mission(s) {mids} in {mpath} into atomic DAG nodes with explicit depends_on, lock_scope/worktree, and done_criteria; clear needs_decomposition once split."
    if event.trigger == WakeTrigger.ANTI_LAZINESS_VERIFICATION:
        return f"[ADR-009 Wake: anti_laziness_verification] Audit completed mission(s) {mids} in {mpath}: verify diffs, tests, harness gates, and root-cause completeness. Transition verified missions to DONE or reopen to PENDING."
    if event.trigger == WakeTrigger.DEADLOCK_EXCEPTION:
        return f"[ADR-009 Wake: deadlock_exception] Resolve blocked/deadlocked mission(s) {mids} in {mpath} (reason={event.reason}). Break cycles, fix missing dependencies, or park unrecoverable items."
    return f"[ADR-009 Wake: paradigm_rfc_reflection] Sustained efficiency alert ({event.reason}). Inspect {root / PATROL_STATUS_FILE} and {mpath}, then draft a structural RFC/ADR improvement."


def _wake_dedup_key(event: WakeEvent) -> str:
    return f"{event.trigger.value}:{','.join(event.mission_ids)}"


def _should_fire_wake(event: WakeEvent, state: dict, cfg: DispatcherConfig, now_ts: float) -> bool:
    if event.trigger not in _AUTHORIZED_WAKE_TRIGGERS:
        return False
    if cfg.force:
        return True
    last_wakes = state.get("last_wake_ts") if isinstance(state.get("last_wake_ts"), dict) else {}
    return (now_ts - float(last_wakes.get(_wake_dedup_key(event)) or 0.0)) >= max(0, int(cfg.wake_cooldown_sec))


def _dispatch_single_wake(
    store: TaskStore,
    event: WakeEvent,
    choice: tuple,
    cfg: DispatcherConfig,
    client_factory: Callable,
) -> dict:
    acct_name, eff_model, downshifted = choice
    entry = {
        "trigger": event.trigger.value,
        "mission_ids": list(event.mission_ids),
        "account": acct_name,
        "model": eff_model,
        "downshifted": downshifted,
        "dry_run": cfg.dry_run,
    }
    if not cfg.dry_run:
        opts = {
            "account": acct_name,
            "auto": False,
            "model": eff_model,
            "fallback": False,
            "reuse": False,
            "title": f"GTask Brain ({event.trigger.value})",
            "role": f"brain:{event.trigger.value}",
            "idle": "1h",
            "max_steers": 8,
            "prompt": _build_wake_prompt(event, store.root),
        }
        entry["task_id"] = cmd_new(store, opts, client_factory=client_factory).get("task_id", "")
    return entry


def dispatch_wake_events(
    store: TaskStore,
    wake_events: Sequence[WakeEvent],
    accounts: Sequence[AccountBudget],
    cfg: DispatcherConfig,
    client_factory: Callable = UnixLeaseClient,
) -> list:
    state_path = store.root / DISPATCHER_STATE_FILE
    state = _read_json_dict(state_path) or {}
    last_wakes = dict(state.get("last_wake_ts") or {}) if isinstance(state.get("last_wake_ts"), dict) else {}
    now_ts = time.time()
    policy = build_budget_policy(store.root, target_concurrency=cfg.target_concurrency, max_concurrency=cfg.max_concurrency, now_ts=now_ts)
    results = []
    for event in wake_events:
        if not _should_fire_wake(event, state, cfg, now_ts):
            results.append({"trigger": event.trigger.value, "mission_ids": list(event.mission_ids), "skipped": True, "reason": "wake_cooldown"})
            continue
        choice = select_account_and_model(MissionNode(id=f"wake:{event.trigger.value}", model=event.recommended_model), accounts, policy)
        if choice is None:
            results.append({"trigger": event.trigger.value, "mission_ids": list(event.mission_ids), "skipped": True, "reason": "quota_unavailable"})
            continue
        results.append(_dispatch_single_wake(store, event, choice, cfg, client_factory))
        if not cfg.dry_run:
            last_wakes[_wake_dedup_key(event)] = int(now_ts)
    if not cfg.dry_run:
        state["last_wake_ts"] = last_wakes
        write_json_atomic(state_path, state)
    return results


def _account_usage(root: pathlib.Path, account: str) -> Optional[dict]:
    if not account:
        return None
    try:
        st = read_account_status(resolve_account(explicit=account, root=root))
    except Exception:
        return None
    return st.get("usage") if isinstance(st.get("usage"), dict) else None


def _execute_worker_dispatch(
    store: TaskStore,
    mission: dict,
    decision: DispatchDecision,
    repo_ctx: dict,
    client_factory: Callable,
) -> dict:
    wt_info = repo_ctx.get("worktree")
    repo_state = repo_ctx.get("repo_state")
    mem = build_prompt_memory_block(mission, root=store.root)
    opts = {
        "account": decision.account, "auto": False, "model": decision.model, "fallback": False, "reuse": False,
        "title": f"Mission {decision.mission_id}: {mission.get('title', '')}".strip(),
        "role": "worker", "idle": "2h", "max_steers": 6,
        "prompt": _build_worker_prompt(mission, store.root, worktree=wt_info, repo_state=repo_state, memory_block=mem["text"]),
    }
    res = cmd_new(store, opts, client_factory=client_factory)
    qstart = QuotaStore(root=store.root).record_mission_start(
        decision.mission_id, decision.account, decision.model, _account_usage(store.root, decision.account)
    )
    mission.update({
        "status": "IN_PROGRESS", "attempts": int(mission.get("attempts") or 0) + 1,
        "last_task_id": str(res.get("task_id") or ""), "last_account": decision.account,
        "last_model": decision.model, "last_run_at": utc_now_iso(), "lock_key": decision.lock_key,
        "quota_start": qstart, "memory_playbook_ids": mem["playbook_ids"], "memory_outcome_recorded": False,
    })
    out = {
        "mission_id": decision.mission_id, "account": decision.account, "model": decision.model,
        "downshifted": decision.downshifted, "lock_key": decision.lock_key, "task_id": mission["last_task_id"],
        "reason": decision.reason, "quota_start": qstart, "memory_playbook_ids": mem["playbook_ids"],
    }
    if repo_state and repo_state.get("commit_deferred"):
        out["commit_deferred"] = True
    if wt_info:
        mission["worktree_path"] = wt_info["worktree_path"]
        mission["worktree_branch"] = wt_info["branch"]
        out["worktree_path"] = wt_info["worktree_path"]
        out["worktree_branch"] = wt_info["branch"]
    return out


def _serialize_pacing(plan: SchedulePlan, policy: BudgetPolicy) -> dict:
    p = plan.pacing
    out = {
        "state": p.state if p else "normal",
        "effective_concurrency": p.effective_concurrency if p else policy.target_concurrency,
        "target_concurrency": p.target_concurrency if p else policy.target_concurrency,
        "reason": p.reason if p else "healthy_headroom",
        "model_5h_costs": dict(policy.model_5h_costs),
    }
    if p and p.account_limits:
        out["account_limits"] = dict(p.account_limits)
    return out


def _serialize_plan(plan: SchedulePlan, policy: Optional[BudgetPolicy] = None) -> dict:
    skipped_out = []
    for s in plan.skipped:
        row = {"mission_id": s.mission_id, "reason": s.reason, "detail": s.detail}
        if s.next_refresh_at:
            row["next_refresh_at"] = s.next_refresh_at
        skipped_out.append(row)
    return {
        "dispatches": [
            {
                "mission_id": d.mission_id, "account": d.account, "model": d.model, "downshifted": d.downshifted,
                "lock_key": d.lock_key, "reason": d.reason, "projected_5h_pct": d.projected_5h_pct,
                "mins_to_5h_reset": d.mins_to_5h_reset,
            }
            for d in plan.dispatches
        ],
        "skipped": skipped_out,
        "wake_events": [
            {"trigger": w.trigger.value, "mission_ids": list(w.mission_ids), "recommended_model": w.recommended_model, "reason": w.reason}
            for w in plan.wake_events
        ],
        "cycles": [list(c) for c in plan.cycles], "missing_deps": {k: list(v) for k, v in plan.missing_deps.items()},
        "active_locks": list(plan.active_locks), "projected_concurrency": plan.projected_concurrency,
        "pacing": _serialize_pacing(plan, policy or BudgetPolicy()),
    }


def _save_dispatcher_state(root: pathlib.Path, summary: dict) -> None:
    path = root / DISPATCHER_STATE_FILE
    existing = _read_json_dict(path) or {}
    plan_doc = summary.get("plan") if isinstance(summary.get("plan"), dict) else {}
    deferred = [s for s in (plan_doc.get("skipped") or []) if s.get("reason") == "DEFERRED_QUOTA_WAIT"]
    existing.update({
        "updated_at": utc_now_iso(),
        "last_projected_concurrency": summary.get("projected_concurrency", 0),
        "last_dispatched_count": len(summary.get("dispatched") or []),
        "last_wake_count": len(summary.get("wakes_dispatched") or []),
        "pacing": summary.get("pacing") or plan_doc.get("pacing") or {},
        "deferred_missions": deferred,
        "scheduling_llm_tokens": 0,
        "total_cycles": int(existing.get("total_cycles") or 0) + 1,
    })
    write_json_atomic(path, existing)


def _compute_stagger_delay(account: str, seen_accounts: set, stagger_range: tuple) -> float:
    lo = max(0.0, float(stagger_range[0])) if len(stagger_range) >= 1 else 0.0
    hi = max(lo, float(stagger_range[1])) if len(stagger_range) >= 2 else lo
    if hi <= 0.0:
        return 0.0
    bonus = SAME_ACCOUNT_STAGGER_BONUS_SEC if account in seen_accounts else 0.0
    return round(random.uniform(lo + bonus, hi + bonus), 3)


def _maybe_stagger_dispatch(has_prior: bool, account: str, seen_accounts: set, cfg: DispatcherConfig, sleep_fn: Callable) -> None:
    if not has_prior:
        return
    delay = _compute_stagger_delay(account, seen_accounts, cfg.dispatch_stagger_sec)
    if delay > 0.0:
        sleep_fn(delay)


def _apply_plan_dispatches(store: TaskStore, doc: dict, plan: SchedulePlan, cfg: DispatcherConfig, runtime: dict) -> tuple:
    by_id = {str(m["id"]): m for m in (doc.get("missions") or []) if isinstance(m, dict) and m.get("id")}
    client_factory, sleep_fn = runtime["client_factory"], runtime.get("sleep_fn") or time.sleep
    dispatched, repo_blocked, seen_accounts = [], [], set()
    for dec in plan.dispatches:
        mission = by_id.get(dec.mission_id)
        if mission is None:
            continue
        if cfg.dry_run:
            dispatched.append({"mission_id": dec.mission_id, "account": dec.account, "model": dec.model, "downshifted": dec.downshifted, "lock_key": dec.lock_key, "dry_run": True})
            continue
        skip_out, wt_info, repo_state = guard_worker_repo(doc, mission, store.root)
        if skip_out is not None:
            repo_blocked.append(compact_skipped_entry(skip_out))
            continue
        _maybe_stagger_dispatch(bool(dispatched), dec.account, seen_accounts, cfg, sleep_fn)
        seen_accounts.add(dec.account)
        dispatched.append(_execute_worker_dispatch(store, mission, dec, {"worktree": wt_info, "repo_state": repo_state}, client_factory))
    return dispatched, repo_blocked


def _shared_running_repos(missions: Sequence) -> set:
    return {
        normalize_repo_key(str(m.get("repo") or ""))
        for m in missions
        if isinstance(m, dict)
        and str(m.get("status") or "").upper() == "IN_PROGRESS"
        and not m.get("worktree") and not m.get("worktree_path") and not m.get("read_only")
    }


def _resolve_indexed_item(doc: dict, cfg: dict, item: dict, shared_repos: set) -> tuple:
    if str(item.get("status") or "PENDING").upper() != "PENDING":
        return item, None
    skip_out, repo_state = check_worker_repo_readonly(doc, item)
    if skip_out is not None:
        return None, compact_skipped_entry(skip_out)
    auto_wt = bool(cfg.get("use_worktrees")) or normalize_repo_key(str(item.get("repo") or "")) not in shared_repos
    if auto_wt and repo_state.get("is_git") and should_use_worktree(repo_state, cfg, item) and not item.get("worktree"):
        return dict(item, worktree=True), None
    return item, None


def _index_missions_with_repo_guard(doc: dict) -> tuple:
    missions = doc.get("missions") or []
    nodes, repo_blocked, cfg, shared = [], [], doc.get("config") or {}, _shared_running_repos(missions)
    for item in missions:
        if not isinstance(item, dict):
            continue
        eff_item, blocked = _resolve_indexed_item(doc, cfg, item, shared)
        if blocked is not None:
            repo_blocked.append(blocked)
        elif eff_item is not None:
            nodes.append(mission_from_dict(eff_item))
    nodes.extend(mission_from_dict(stub) for stub in build_done_id_stubs(doc))
    return nodes, repo_blocked


def _plan_locked_missions(
    store: TaskStore,
    conf: DispatcherConfig,
    runtime: dict,
    efficiency: Optional[dict],
) -> Optional[tuple]:
    mpath, client_factory = store.root / DEFAULT_MISSIONS_FILE, runtime["client_factory"]
    lock_ctx = nullcontext() if conf.dry_run else _FileLock(store.root / ".missions.lock")
    with lock_ctx:
        doc = _read_json_dict(mpath)
        if doc is None:
            return None
        transitions = reconcile_running_missions(store, doc, conf, client_factory=client_factory)
        mem_changed = _reconcile_terminal_memory_outcomes(doc, store.root, conf.dry_run)
        now_ts = time.time()
        nodes, repo_blocked = _index_missions_with_repo_guard(doc)
        snaps = list_account_snapshots(root=store.root, client_factory=client_factory)
        in_flight, latest_ext = collect_in_flight_leases(store.root), latest_ext_version(snaps)
        accounts = [build_account_budget(s, latest_ext=latest_ext, now_ts=now_ts, in_flight_meta=in_flight.get(s["name"])) for s in snaps]
        policy = build_budget_policy(store.root, target_concurrency=conf.target_concurrency, max_concurrency=conf.max_concurrency, now_ts=now_ts)
        eff = _load_efficiency(store.root) if efficiency is None else efficiency
        plan = plan_dispatch(nodes, accounts, policy=policy, efficiency=eff, now_ts=now_ts)
        dispatched, post_blocked = _apply_plan_dispatches(store, doc, plan, conf, runtime)
        repo_blocked.extend(post_blocked)
        if not conf.dry_run and (transitions or dispatched or mem_changed):
            write_missions_compacted(mpath, doc)
    return transitions, dispatched, repo_blocked, plan, (accounts, snaps), policy


class _NonBlockingFileLock:
    def __init__(self, lock_path: pathlib.Path):
        self.lock_path = pathlib.Path(lock_path)
        self._fd: Optional[int] = None
        self.acquired = False

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return self
        self._fd = fd
        self.acquired = True
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def detect_dispatcher_stale_anomaly(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    max_age_sec: int = DISPATCHER_STALE_SEC,
) -> Optional[dict]:
    doc = _read_json_dict(pathlib.Path(root) / DEFAULT_MISSIONS_FILE)
    raw = doc.get("missions") if doc else None
    if not isinstance(raw, list):
        return None
    all_nodes = [mission_from_dict(m) for m in raw if isinstance(m, dict)]
    all_nodes.extend(mission_from_dict(s) for s in build_done_id_stubs(doc))
    ready, _ = resolve_ready_missions(all_nodes)
    if not ready:
        return None
    state = _read_json_dict(pathlib.Path(root) / DISPATCHER_STATE_FILE) or {}
    updated_raw = str(state.get("updated_at") or "")
    updated_ts = parse_iso_ts(updated_raw)
    ref_now = time.time() if now_ts is None else float(now_ts)
    threshold = max(1, int(max_age_sec))
    if updated_ts is not None and (ref_now - updated_ts) <= threshold:
        return None
    return {
        "account": "host",
        "kind": "dispatcher_stale",
        "runnable_count": len(ready),
        "runnable_mission_ids": [n.id for n in ready[:10]],
        "updated_at": updated_raw,
        "stale_sec": int(ref_now - updated_ts) if updated_ts is not None else -1,
        "threshold_sec": threshold,
        "count": len(ready),
        "window_sec": threshold,
    }


def _dispatch_once_unlocked(
    store: TaskStore,
    conf: DispatcherConfig,
    runtime: dict,
    efficiency: Optional[dict],
) -> dict:
    locked = _plan_locked_missions(store, conf, runtime, efficiency)
    if locked is None:
        return {"ok": True, "configured": False, "dispatched": [], "wakes_dispatched": [], "scheduling_llm_turns": 0}
    transitions, dispatched, repo_blocked, plan, (accounts, snaps), policy = locked
    wakes_out = dispatch_wake_events(store, plan.wake_events, accounts, conf, client_factory=runtime["client_factory"])
    plan_doc = _serialize_plan(plan, policy)
    summary = {
        "ok": True, "configured": True, "dry_run": conf.dry_run, "scheduling_llm_turns": 0,
        "transitions": transitions, "dispatched": dispatched, "repo_blocked": repo_blocked,
        "wakes_dispatched": wakes_out, "projected_concurrency": plan.projected_concurrency,
        "pacing": plan_doc["pacing"],
        "accounts": enrich_dispatch_accounts([summarize_account_quota(a, policy) for a in accounts], snaps),
        "plan": plan_doc,
    }
    if repo_blocked:
        summary["skipped_blocked"] = repo_blocked
        if not dispatched and not transitions:
            summary["reason"] = "all_missions_repo_blocked" if len(repo_blocked) > 1 else repo_blocked[0]["reason"]
    if not conf.dry_run:
        summary["spool"] = process_spool_inbox(store.root)
        _save_dispatcher_state(store.root, summary)
    return summary


def dispatch_once(store: TaskStore, cfg: Optional[DispatcherConfig] = None, client_factory: Callable = UnixLeaseClient, efficiency: Optional[dict] = None, sleep_fn: Callable = time.sleep) -> dict:
    conf = cfg or DispatcherConfig()
    runtime = {"client_factory": client_factory, "sleep_fn": sleep_fn}
    if conf.dry_run:
        return _dispatch_once_unlocked(store, conf, runtime, efficiency)
    with _NonBlockingFileLock(store.root / DISPATCHER_LOCK_FILE) as guard:
        if not guard.acquired:
            return {"ok": True, "configured": True, "skipped": True, "reason": "dispatcher_busy", "dispatched": [], "wakes_dispatched": [], "scheduling_llm_turns": 0}
        return _dispatch_once_unlocked(store, conf, runtime, efficiency)


def build_default_watch_dirs(root: pathlib.Path) -> list:
    return [pathlib.Path(root), ensure_spool_dirs(root)["inbox"]] + [ctx.state_dir for ctx in list_accounts(root)]


def run_event_loop(store: TaskStore, cfg: Optional[DispatcherConfig] = None, watcher: Optional[LeaseEventWatcher] = None, client_factory: Callable = UnixLeaseClient, max_cycles: int = 0) -> dict:
    conf = cfg or DispatcherConfig()
    owns_watcher = watcher is None
    active_watcher = watcher or LeaseEventWatcher(build_default_watch_dirs(store.root))
    stats = {"cycles": 0, "event_wakeups": 0, "timeout_wakeups": 0, "total_dispatched": 0, "total_wakes": 0, "scheduling_llm_turns": 0}
    last_result: dict = {}
    try:
        while not active_watcher.stopped:
            last_result = dispatch_once(store, cfg=conf, client_factory=client_factory)
            stats["cycles"] += 1
            stats["total_dispatched"] += len(last_result.get("dispatched") or [])
            stats["total_wakes"] += sum(1 for w in (last_result.get("wakes_dispatched") or []) if not w.get("skipped"))
            if max_cycles > 0 and stats["cycles"] >= max_cycles:
                break
            reason = active_watcher.wait_for_event(conf.fallback_timeout_sec)
            if reason == "stopped":
                break
            stats["timeout_wakeups" if reason == "timeout" else "event_wakeups"] += 1
    finally:
        if owns_watcher:
            active_watcher.close()
    return {"ok": True, "has_inotify": active_watcher.has_inotify, **stats, "last_cycle": last_result}


def _build_dispatcher_config(act: str, opts: dict) -> DispatcherConfig:
    target = max(0, int(opts["target_concurrency"])) if opts.get("target_concurrency") is not None else DEFAULT_TARGET_CONCURRENCY
    max_conc = max(0, int(opts["max_concurrency"])) if opts.get("max_concurrency") is not None else target
    fallback = max(0.1, float(opts.get("fallback_timeout_sec") or DEFAULT_FALLBACK_TIMEOUT_SEC))
    return DispatcherConfig(target_concurrency=target, max_concurrency=max_conc, fallback_timeout_sec=fallback, dry_run=(act == "status" or bool(opts.get("dry_run"))), force=bool(opts.get("force", False)))


def cmd_dispatch(store: TaskStore, action: str = "status", opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    o, act = opts or {}, str(action or "status").strip().lower()
    cfg = _build_dispatcher_config(act, o)
    if act in ("status", "once"):
        res = dispatch_once(store, cfg=cfg, client_factory=client_factory)
        if act == "status":
            res["state"] = _read_json_dict(store.root / DISPATCHER_STATE_FILE) or {}
        res["action"] = act
        return res
    if act == "run":
        res = run_event_loop(store, cfg=cfg, client_factory=client_factory, max_cycles=max(0, int(o.get("max_cycles") or 0)))
        res["action"] = "run"
        return res
    raise TaskError("ERR_INVALID_ARGS", f"Unknown dispatch action {act!r} (use status | once | run)", 2)
