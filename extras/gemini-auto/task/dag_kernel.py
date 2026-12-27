"""Pure deterministic DAG scheduler, mutex lock table, and quota budgeter (ADR-009).

Zero I/O, zero network, zero subprocesses, and zero global mutable state.
"""

from dataclasses import dataclass, replace
from enum import Enum
import posixpath
from typing import Mapping, Optional, Sequence
from task.blocker_routing import compute_blocker_fingerprint, compute_deadlock_fingerprint, is_human_authority_blocker, is_routine_auto_mission
from task.schedule import is_time_deferred

from task.tier_quota import (
    DEFAULT_5H_IMMINENT_MINS,
    DEFAULT_DEFER_REFRESH_SEC,
    DEFAULT_DOWNSHIFT_5H_PCT,
    DEFAULT_DOWNSHIFT_WEEKLY_PCT,
    DEFAULT_ELASTIC_5H_MAX_PCT,
    DEFAULT_HARD_5H_PCT,
    DEFAULT_HARD_WEEKLY_PCT,
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_MAX_TURNS_5H,
    DEFAULT_MODEL_5H_COSTS,
    DEFAULT_PACING_5H_PCT,
    DEFAULT_SOFT_5H_PCT,
    DEFAULT_SOFT_WEEKLY_PCT,
    DEFAULT_TARGET_CONCURRENCY,
    DEFAULT_TIER_WEIGHT,
    DEFAULT_ULTRA_TIER_WEIGHT,
    IN_FLIGHT_REFRESH_SEC,
    MAX_WORKER_LEASES,
    AccountBudget,
    BudgetPolicy,
    PacingSummary,
    account_rank_key,
    compute_account_slot_limit,
    compute_control_in_flight_burn,
    compute_in_flight_burn,
    compute_next_refresh_at,
    compute_pacing_state,
    compute_projected_5h_pct,
    compute_remaining_pro_units,
    compute_worker_in_flight_burn,
    compute_worker_projected_5h_pct,
    default_tier_weight,
    has_projected_headroom,
    is_5h_imminent,
    is_expiring_5h_elastic,
    model_5h_cost,
    routing_reason_for_account,
)

MIN_HEALTHY_CONCURRENCY = 1.5
MAX_HEALTHY_IDLE_RATIO = 0.25

_FAILED_UPSTREAM_STATES = frozenset({"FAILED", "BLOCKED", "HALTED", "DEADLOCKED", "PARKED_NEEDS_DECISION", "NEEDS_MERGE"})
_EXCEPTION_STATES = frozenset({"HALTED", "DEADLOCKED", "FAILED"})
_DEMAND_STATES = frozenset({"PENDING", "IN_PROGRESS", "VERIFY_PENDING"})
_MERGE_STEP_KINDS = frozenset({"merge", "integrate", "shared_checkout"})
_NON_BURNING_LEASE_STATUSES = frozenset({"TURN_COMPLETED", "COMPLETED", "RELEASED", "HALTED", "ERROR", "POLICY_TAINTED"})
_BURNING_TASK_STATUSES = frozenset({"ACTIVE", "RUNNING", "THINKING", "TOOL_RUNNING", "WAITING_APPROVAL"})
def is_burning_lease(rec: Mapping) -> bool:
    return str(rec.get("status") or "").strip().upper() in _BURNING_TASK_STATUSES and str(rec.get("lease_status") or "").strip().upper() not in _NON_BURNING_LEASE_STATUSES

class WakeTrigger(str, Enum):
    """Exact 4 semantic-brain wake triggers authorized by ADR-009."""

    DAG_DECOMPOSITION = "dag_decomposition"
    ANTI_LAZINESS_VERIFICATION = "anti_laziness_verification"
    DEADLOCK_EXCEPTION = "deadlock_exception"
    PARADIGM_RFC_REFLECTION = "paradigm_rfc_reflection"

@dataclass(frozen=True)
class MissionNode:
    id: str
    priority: int = 50
    repo: str = ""
    status: str = "PENDING"
    model: str = "neon"
    depends_on: tuple = ()
    worktree: str = ""
    lock_scope: str = ""
    read_only: bool = False
    attempts: int = 0
    max_attempts: int = 3
    pin_model: bool = False
    needs_verification: bool = False
    needs_decomposition: bool = False
    run_at: str = ""
    recur: str = ""
    halt_reason: str = ""
    avoid_account: str = ""
    merge_step: bool = False
    epic_id: str = ""
    integration_branch: str = ""
    progress_file: str = ""
    tags: tuple = ()
    critic_model: str = ""
    severity: str = ""
    origin: str = ""
    auto_generated: Optional[bool] = None
    p0_failures: int = 0


@dataclass(frozen=True)
class DispatchDecision:
    mission_id: str
    account: str
    model: str
    downshifted: bool
    lock_key: str
    reason: str
    projected_5h_pct: Optional[float] = None
    mins_to_5h_reset: Optional[float] = None

@dataclass(frozen=True)
class SkippedMission:
    mission_id: str
    reason: str
    detail: str = ""
    next_refresh_at: str = ""

@dataclass(frozen=True)
class WakeEvent:
    trigger: WakeTrigger
    mission_ids: tuple
    recommended_model: str
    reason: str
    state_fingerprint: str = ""

@dataclass(frozen=True)
class SchedulePlan:
    dispatches: tuple
    skipped: tuple
    wake_events: tuple
    cycles: tuple
    missing_deps: dict
    active_locks: tuple
    projected_concurrency: int
    pacing: Optional[PacingSummary] = None


def _opt_float(val: object) -> Optional[float]:
    return None if (isinstance(val, bool) or not isinstance(val, (int, float))) else max(0.0, min(100.0, float(val)))
def _norm_worktree(val: object, mission_id: str) -> str:
    return f"auto:{mission_id}" if val is True else ("" if (val is False or val is None) else str(val).strip())
def normalize_lock_scope(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/").lower()
    if not cleaned or cleaned == "none":
        return cleaned
    normed = posixpath.normpath(cleaned).lstrip("/")
    return "" if normed == "." else normed
def _sf(raw: Mapping, key: str, default: str = "") -> str:
    val = raw.get(key)
    return default if val is None else (str(val).strip() or default)
def mission_from_dict(raw: Mapping) -> MissionNode:
    mid = _sf(raw, "id")
    deps = tuple(str(d).strip() for d in (raw.get("depends_on") or ()) if str(d).strip())
    raw_wt = raw.get("worktree") if raw.get("worktree") not in (None, "") else raw.get("worktree_path")
    step_kind = (_sf(raw, "step_kind") or _sf(raw, "phase")).lower()
    merge_step = bool(raw.get("merge_step") or raw.get("shared_checkout") or step_kind in _MERGE_STEP_KINDS)
    return MissionNode(
        id=mid, priority=int(raw.get("priority", 50)), repo=_sf(raw, "repo"),
        status=_sf(raw, "status", "PENDING").upper(), model=_sf(raw, "model", "neon").lower(),
        depends_on=deps, worktree=_norm_worktree(raw_wt, mid), lock_scope=normalize_lock_scope(_sf(raw, "lock_scope")),
        read_only=bool(raw.get("read_only", False)), attempts=max(0, int(raw.get("attempts", 0))),
        max_attempts=max(1, int(raw.get("max_attempts", 3))), pin_model=bool(raw.get("pin_model", False)),
        needs_verification=bool(raw.get("needs_verification", False)), needs_decomposition=bool(raw.get("needs_decomposition", False)),
        run_at=_sf(raw, "run_at"), recur=_sf(raw, "recur"),
        halt_reason=_sf(raw, "last_halt_reason") or _sf(raw, "halt_reason"),
        avoid_account=_sf(raw, "avoid_account"), merge_step=merge_step,
        epic_id=_sf(raw, "epic_id"), integration_branch=_sf(raw, "integration_branch"),
        progress_file=_sf(raw, "progress_file"),
        tags=_norm_str_tuple(raw.get("tags")),
        critic_model=_sf(raw, "critic_model").lower(),
        severity=_sf(raw, "severity").upper(),
        origin=_sf(raw, "origin").lower(),
        auto_generated=raw.get("auto_generated") if isinstance(raw.get("auto_generated"), bool) else None,
        p0_failures=max(0, int(raw.get("p0_failures", 0))),
    )
def _opt_num(val: object) -> Optional[float]:
    return None if (isinstance(val, bool) or not isinstance(val, (int, float))) else float(val)
def _norm_str_tuple(items: object, dedup_sort: bool = False) -> tuple:
    vals = [str(x).strip().lower() for x in (items or ()) if str(x).strip()]
    return tuple(sorted(set(vals))) if dedup_sort else tuple(vals)
def _norm_cd_until(items: object) -> tuple:
    return tuple((str(k).strip().lower(), num) for k, v in (items or ()) if str(k).strip() and (num := _opt_num(v)) is not None)
def account_from_dict(raw: Mapping) -> AccountBudget:
    usage = raw.get("usage") if isinstance(raw.get("usage"), Mapping) else {}
    cur_pct = _opt_float(raw.get("current_pct", usage.get("current_pct")))
    wk_pct = _opt_float(raw.get("weekly_pct", usage.get("weekly_pct")))
    usage_fresh = raw.get("usage_fresh")
    ctrl_models = _norm_str_tuple(raw.get("control_in_flight_models"))
    raw_ctrl = raw.get("active_control_leases")
    ctrl_leases = len(ctrl_models) if raw_ctrl is None else max(0, int(raw_ctrl))
    active = max(0, int(raw.get("active_leases", 0)))
    raw_worker = raw.get("active_worker_leases")
    worker_leases = max(0, active - ctrl_leases) if raw_worker is None else max(0, int(raw_worker))
    return AccountBudget(
        name=str(raw.get("name") or "").strip(), running=bool(raw.get("running", True)),
        auth_state=str(raw.get("auth_state") or "OK").strip().upper(),
        active_leases=active, max_leases=max(1, int(raw.get("max_leases", MAX_WORKER_LEASES))),
        turns_5h=max(0, int(raw.get("turns_5h", 0))), current_pct=cur_pct, weekly_pct=wk_pct,
        weekly_reset_imminent=bool(raw.get("weekly_reset_imminent", False)),
        cooldown_models=_norm_str_tuple(raw.get("cooldown_models"), dedup_sort=True),
        usage_fresh=usage_fresh if isinstance(usage_fresh, bool) else cur_pct is not None,
        mins_to_5h_reset=_opt_num(raw.get("mins_to_5h_reset")),
        hours_to_weekly_reset=_opt_num(raw.get("hours_to_weekly_reset")),
        in_flight_models=_norm_str_tuple(raw.get("in_flight_models")),
        ext_lag=max(0, int(raw.get("ext_lag", 0))), next_reset_ts=_opt_num(raw.get("next_reset_ts")),
        cooldown_until=_norm_cd_until(raw.get("cooldown_until")),
        active_worker_leases=worker_leases, active_control_leases=ctrl_leases,
        control_in_flight_models=ctrl_models,
        recently_challenged=bool(raw.get("recently_challenged", False)),
        tier_weight=_opt_num(raw.get("tier_weight")),
        usage_unhydrated=bool(raw.get("usage_unhydrated", False)),
    )


def normalize_repo_key(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    if not cleaned or cleaned == "~":
        return cleaned
    return posixpath.normpath(cleaned).rstrip("/") or "/"

def derive_lock_key(node: MissionNode) -> str:
    scope = normalize_lock_scope(node.lock_scope)
    if node.read_only or scope == "none":
        return ""
    if node.worktree and not node.merge_step:
        wt_val = f"auto:{node.id}" if node.worktree.strip().lower() == "true" else node.worktree
        return f"wt:{normalize_repo_key(wt_val)}"
    repo_key = normalize_repo_key(node.repo)
    if not repo_key:
        return f"mission:{node.id}"
    return f"repo:{repo_key}#scope:{scope}" if scope else f"repo:{repo_key}"

def _split_repo_scope(lock_key: str) -> tuple:
    if not lock_key.startswith("repo:"):
        return "", ""
    body = lock_key[len("repo:"):]
    return tuple(body.split("#scope:", 1)) if "#scope:" in body else (body, "")

def _scopes_overlap(scope_a: str, scope_b: str) -> bool:
    if not scope_a or not scope_b or scope_a == scope_b:
        return True
    return scope_a.startswith(f"{scope_b}/") or scope_b.startswith(f"{scope_a}/")


def locks_conflict(lock_a: str, lock_b: str) -> bool:
    if not lock_a or not lock_b:
        return False
    if lock_a == lock_b:
        return True
    repo_a, scope_a = _split_repo_scope(lock_a)
    repo_b, scope_b = _split_repo_scope(lock_b)
    if repo_a and repo_a == repo_b:
        return _scopes_overlap(scope_a, scope_b)
    return False


def _canonical_cycle(loop: Sequence[str]) -> tuple:
    if not loop:
        return ()
    min_idx = min(range(len(loop)), key=lambda i: loop[i])
    return tuple(loop[min_idx:]) + tuple(loop[:min_idx])
def _dfs_cycles(node_id: str, dep_map: Mapping, state: dict, stack: list, found: set) -> None:
    state[node_id] = 1
    stack.append(node_id)
    for dep in dep_map.get(node_id, ()):
        if dep not in dep_map:
            continue
        dep_state = state.get(dep, 0)
        if dep_state == 0:
            _dfs_cycles(dep, dep_map, state, stack, found)
        elif dep_state == 1:
            idx = stack.index(dep)
            found.add(_canonical_cycle(stack[idx:]))
    stack.pop()
    state[node_id] = 2


def validate_dag(nodes: Sequence[MissionNode]) -> tuple:
    by_id = {n.id: n for n in nodes if n.id}
    dep_map = {nid: tuple(sorted(set(n.depends_on))) for nid, n in sorted(by_id.items())}
    missing = {}
    for nid, deps in dep_map.items():
        absent = tuple(d for d in deps if d not in by_id)
        if absent:
            missing[nid] = absent
    state: dict = {}
    found: set = set()
    for nid in sorted(dep_map):
        if state.get(nid, 0) == 0:
            _dfs_cycles(nid, dep_map, state, [], found)
    return sorted(found), missing


def _downstream_fanout(nodes: Sequence[MissionNode]) -> dict:
    counts = {n.id: 0 for n in nodes if n.id}
    for n in nodes:
        for dep in set(n.depends_on):
            if dep in counts:
                counts[dep] += 1
    return counts
def _build_topo_graph(by_id: Mapping) -> tuple:
    indegree = {nid: len(set(n.depends_on)) for nid, n in by_id.items()}
    children: dict = {nid: [] for nid in by_id}
    for nid, n in by_id.items():
        for dep in set(n.depends_on):
            children[dep].append(nid)
    return indegree, children
def topological_order(nodes: Sequence[MissionNode]) -> list:
    cycles, missing = validate_dag(nodes)
    if cycles:
        raise ValueError(f"DAG contains cycle(s): {cycles}")
    if missing:
        raise ValueError(f"DAG has missing dependencies: {missing}")
    by_id = {n.id: n for n in nodes if n.id}
    indegree, children = _build_topo_graph(by_id)
    fanout = _downstream_fanout(nodes)
    ready = [nid for nid, deg in indegree.items() if deg == 0]
    order = []
    while ready:
        ready.sort(key=lambda nid: (by_id[nid].priority, -fanout[nid], nid))
        cur = ready.pop(0)
        order.append(cur)
        for nxt in children[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
    return order


def _collect_cyclic_ids(cycles: Sequence[tuple]) -> set:
    return {nid for cyc in cycles for nid in cyc}


def _dependency_skip_reason(node: MissionNode, by_id: Mapping, cyclic_ids: set, missing_deps: Mapping) -> Optional[SkippedMission]:
    if node.id in cyclic_ids:
        return SkippedMission(node.id, "cycle_detected", "mission participates in dependency cycle")
    if node.id in missing_deps:
        return SkippedMission(node.id, "missing_dependency", ",".join(missing_deps[node.id]))
    failed = [d for d in node.depends_on if by_id[d].status in _FAILED_UPSTREAM_STATES]
    if failed:
        return SkippedMission(node.id, "dependency_failed", ",".join(sorted(failed)))
    promoted = [d for d in node.depends_on if by_id[d].status == "PROMOTED"]
    if promoted:
        return SkippedMission(node.id, "dependency_promoted", ",".join(sorted(promoted)))
    cyclic_up = [d for d in node.depends_on if d in cyclic_ids]
    if cyclic_up:
        return SkippedMission(node.id, "cycle_detected", ",".join(sorted(cyclic_up)))
    waiting = [d for d in node.depends_on if by_id[d].status != "DONE"]
    if waiting:
        return SkippedMission(node.id, "waiting_dependency", ",".join(sorted(waiting)))
    return None


_SELF_INFRA_PREFIXES = ("META-", "ARCH-", "NORN-", "POL-")
_SELF_INFRA_REPOS = frozenset({"gemini-auto", "sandbox-devd"})


def is_p0_self_infra_node(node: MissionNode) -> bool:
    if str(node.severity or "").upper() != "P0":
        return False
    if str(node.id or "").strip().upper().startswith(_SELF_INFRA_PREFIXES):
        return True
    parts = {p.lower() for p in normalize_repo_key(node.repo).split("/") if p}
    return bool(parts & _SELF_INFRA_REPOS)


def _pre_dep_skip_reason(node: MissionNode, now_ts: Optional[float]) -> Optional[SkippedMission]:
    if node.needs_decomposition:
        return SkippedMission(node.id, "needs_decomposition", "awaiting semantic DAG breakdown")
    if is_p0_self_infra_node(node) and (node.attempts >= 2 or node.p0_failures >= 2):
        return SkippedMission(node.id, "p0_circuit_breaker", f"attempts={node.attempts},p0_failures={node.p0_failures}")
    if node.attempts >= node.max_attempts:
        return SkippedMission(node.id, "attempts_exhausted", f"{node.attempts}/{node.max_attempts}")
    if is_time_deferred(node.run_at, now_ts):
        return SkippedMission(node.id, "scheduled_wait", node.run_at, next_refresh_at=node.run_at)
    return None


def resolve_ready_missions(nodes: Sequence[MissionNode], now_ts: Optional[float] = None) -> tuple:
    cycles, missing_deps = validate_dag(nodes)
    cyclic_ids = _collect_cyclic_ids(cycles)
    by_id = {n.id: n for n in nodes if n.id}
    fanout = _downstream_fanout(nodes)
    ready, skipped = [], []
    for node in nodes:
        if node.status != "PENDING":
            continue
        skip = _pre_dep_skip_reason(node, now_ts) or _dependency_skip_reason(node, by_id, cyclic_ids, missing_deps)
        if skip is not None:
            skipped.append(skip)
            continue
        ready.append(node)
    ready.sort(key=lambda n: (0 if is_p0_self_infra_node(n) else 1, n.priority, -fanout.get(n.id, 0), n.id))
    return ready, skipped




def select_account_and_model(node: MissionNode, accounts: Sequence[AccountBudget], policy: Optional[BudgetPolicy] = None) -> Optional[tuple]:
    pol = policy or BudgetPolicy()
    req = str(node.model or "neon").strip().lower()
    avoid = str(node.avoid_account or "").strip()
    candidates = []
    for acct in accounts:
        if not has_projected_headroom(acct, req, pol):
            continue
        rank = (1 if (avoid and acct.name == avoid) else 0,) + account_rank_key(acct, req, pol)
        candidates.append((rank, acct.name, req, False))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, acct_name, model, downshifted = candidates[0]
    return acct_name, model, downshifted


def _consume_account_slot(accounts: list, acct_name: str, model: str = "neon") -> list:
    norm = str(model or "neon").strip().lower()
    return [
        replace(acct, active_leases=acct.active_leases + 1, active_worker_leases=acct.worker_leases + 1, turns_5h=acct.turns_5h + 1, in_flight_models=acct.in_flight_models + (norm,))
        if acct.name == acct_name else acct
        for acct in accounts
    ]


def _efficiency_alert_active(efficiency: Optional[Mapping], has_demand: bool = True) -> bool:
    if not isinstance(efficiency, Mapping) or not has_demand:
        return False
    if efficiency.get("quiescent") is True:
        return False
    if bool(efficiency.get("efficiency_alert", False)):
        return True
    samples = int(efficiency.get("demand_samples", efficiency.get("samples", 0)))
    if samples < 3:
        return False
    raw_min = efficiency.get("effective_min_concurrency")
    eff_min = float(raw_min) if isinstance(raw_min, (int, float)) and not isinstance(raw_min, bool) else MIN_HEALTHY_CONCURRENCY
    avg_c = float(efficiency.get("demand_avg_concurrency", efficiency.get("avg_concurrency", eff_min)))
    idle_r = float(efficiency.get("demand_idle_ratio", efficiency.get("idle_ratio", 0.0)))
    return avg_c < eff_min or idle_r > MAX_HEALTHY_IDLE_RATIO


def _has_failed_dep(node: MissionNode, by_id: Mapping) -> bool:
    return any(d in by_id and by_id[d].status in _FAILED_UPSTREAM_STATES for d in node.depends_on)


def _expand_scheduled_step(pending: Sequence[MissionNode], by_id: Mapping, sched: set) -> bool:
    changed = False
    for n in pending:
        if n.id in sched or not n.depends_on or _has_failed_dep(n, by_id):
            continue
        if any(d in sched for d in n.depends_on):
            sched.add(n.id)
            changed = True
    return changed


def _transitive_scheduled_wait_ids(
    nodes: Sequence[MissionNode],
    now_ts: Optional[float] = None,
    seed_ids: Optional[set] = None,
) -> set:
    by_id = {n.id: n for n in nodes if n.id}
    pending = [n for n in nodes if n.id and n.status == "PENDING"]
    sched = set(seed_ids or ())
    sched.update(n.id for n in pending if is_time_deferred(n.run_at, now_ts))
    while _expand_scheduled_step(pending, by_id, sched):
        pass
    return sched


def _is_demand_node(node: MissionNode, now_ts: Optional[float] = None, sched_ids: Optional[set] = None) -> bool:
    if node.status not in _DEMAND_STATES:
        return False
    if node.status != "PENDING":
        return True
    if sched_ids is not None:
        return node.id not in sched_ids
    return not is_time_deferred(node.run_at, now_ts)


def _is_human_blocked_node(node: MissionNode) -> bool:
    return is_human_authority_blocker(node.halt_reason, node.status)


def _deadlock_mission_ids(nodes: Sequence[MissionNode], cycles: Sequence[tuple], missing_deps: Mapping, stalled_queue: bool, now_ts: Optional[float] = None) -> tuple:
    human_ids = {n.id for n in nodes if _is_human_blocked_node(n)}
    sched_ids = _transitive_scheduled_wait_ids(nodes, now_ts=now_ts)
    ids = (set(_collect_cyclic_ids(cycles)) | set(missing_deps.keys())) - human_ids
    for n in nodes:
        if n.id in human_ids:
            continue
        if n.status in _EXCEPTION_STATES or (n.status == "PENDING" and n.attempts >= n.max_attempts):
            ids.add(n.id)
        elif stalled_queue and n.status == "PENDING" and n.id not in sched_ids and not any(d in human_ids for d in n.depends_on):
            ids.add(n.id)
    return tuple(sorted(ids))


_DOC_CRITIC_TAGS = frozenset({"doc", "docs", "artifact", "read_only", "readonly"})


def select_critic_model(mission: Mapping) -> str:
    if not isinstance(mission, Mapping):
        return "neon"
    explicit = str(mission.get("critic_model") or "").strip().lower()
    if explicit:
        return explicit
    if bool(mission.get("read_only")):
        return "helium"
    scope = normalize_lock_scope(str(mission.get("lock_scope") or ""))
    mid = str(mission.get("id") or "").strip().upper()
    tags = {str(t).strip().lower() for t in (mission.get("tags") or ()) if str(t).strip()}
    if scope.startswith(("docs", "doc")) or scope.endswith(".md") or mid.startswith(("DOC-", "AUDIT-")) or bool(tags & _DOC_CRITIC_TAGS):
        return "helium"
    return "neon"


def _critic_model_for_node(node: MissionNode) -> str:
    return select_critic_model({
        "id": node.id,
        "read_only": node.read_only,
        "lock_scope": node.lock_scope,
        "tags": node.tags,
        "critic_model": node.critic_model,
    })

def _critic_wake_events(nodes: Sequence[MissionNode]) -> list:
    pending = sorted((n for n in nodes if n.status == "VERIFY_PENDING" or (n.status == "IN_PROGRESS" and n.needs_verification)), key=lambda n: (0 if is_p0_self_infra_node(n) else 1, n.priority, n.id))
    return [WakeEvent(WakeTrigger.ANTI_LAZINESS_VERIFICATION, (n.id,), _critic_model_for_node(n), f"completed work {n.id} requires 1:1 verification", compute_blocker_fingerprint("anti_laziness_verification", {"mission_ids": [n.id]})) for n in pending]

def _evaluate_wake_triggers(nodes: Sequence[MissionNode], dag_issues: tuple, efficiency: Optional[Mapping], stalled_queue: bool, now_ts: Optional[float]) -> list:
    cycles, missing_deps = dag_issues
    events = []
    decomp = tuple(sorted(n.id for n in nodes if n.status == "PENDING" and n.needs_decomposition))
    if decomp:
        events.append(WakeEvent(WakeTrigger.DAG_DECOMPOSITION, decomp, "neon", "missions require DAG decomposition", compute_blocker_fingerprint("dag_decomposition", {"mission_ids": list(decomp)})))
    events.extend(_critic_wake_events(nodes))
    deadlocked = _deadlock_mission_ids(nodes, cycles, missing_deps, stalled_queue, now_ts=now_ts)
    if deadlocked:
        fp = compute_deadlock_fingerprint(deadlocked, {n.id: n for n in nodes if n.id}, cycles, missing_deps)
        events.append(WakeEvent(WakeTrigger.DEADLOCK_EXCEPTION, deadlocked, "neon", "cycle, missing dependency, exception, or stalled queue", fp))
    sched_ids = _transitive_scheduled_wait_ids(nodes, now_ts=now_ts)
    has_demand = any(_is_demand_node(n, now_ts, sched_ids=sched_ids) for n in nodes)
    if _efficiency_alert_active(efficiency, has_demand=has_demand):
        fp = compute_blocker_fingerprint("paradigm_rfc_reflection", {"efficiency": dict(efficiency or {}), "has_demand": has_demand})
        events.append(WakeEvent(WakeTrigger.PARADIGM_RFC_REFLECTION, (), "helium", "sustained efficiency alert warrants RFC reflection", fp))
    return events

def evaluate_wake_triggers(nodes: Sequence[MissionNode], cycles: Sequence[tuple], missing_deps: Mapping, efficiency: Optional[Mapping] = None, stalled_queue: bool = False) -> list:
    return _evaluate_wake_triggers(nodes, (cycles, missing_deps), efficiency, stalled_queue, None)

def _is_quota_deferral_escalated(sig: Mapping, pending: int, active: int) -> bool:
    if int(sig.get("quota_alerts") or 0) > 0:
        return True
    pacing = str(sig.get("pacing_state") or "normal").strip().lower()
    deferred = int(sig.get("deferred_count") or 0)
    return (pacing == "deferred" and (pending > 0 or deferred > 0)) or (deferred > 0 and active == 0)

def _has_unhandled_halt_or_deadlock(missions: Sequence[MissionNode], sig: Mapping, active: int, pending: int) -> bool:
    if int(sig.get("orphaned_halted_leases") or 0) > 0:
        return True
    now_ts = sig.get("now_ts")
    cycles, missing = validate_dag(missions)
    ready, skipped = resolve_ready_missions(missions, now_ts=now_ts)
    sched_ids = _transitive_scheduled_wait_ids(
        missions, now_ts=now_ts, seed_ids={s.mission_id for s in skipped if s.reason == "scheduled_wait"}
    )
    runnable_pending = sum(1 for m in missions if m.status == "PENDING" and m.id not in sched_ids)
    verify_pending = sum(1 for m in missions if m.status == "VERIFY_PENDING")
    stalled = (active + verify_pending) == 0 and runnable_pending > 0 and (not ready or bool(sig.get("repo_blocked_all")))
    return bool(_deadlock_mission_ids(missions, cycles, missing, stalled, now_ts=now_ts))

def evaluate_commander_wake_gate(missions: Sequence[MissionNode], signals: Optional[Mapping] = None) -> tuple:
    sig = signals if isinstance(signals, Mapping) else {}
    active = sum(1 for m in missions if m.status == "IN_PROGRESS")
    pending = sum(1 for m in missions if m.status == "PENDING")
    triggers = []
    if _has_unhandled_halt_or_deadlock(missions, sig, active, pending):
        triggers.append("unhandled_halt_or_deadlock")
    configured = bool(sig.get("missions_configured", bool(missions)))
    if configured and not triggers and not any(m.status in _DEMAND_STATES for m in missions):
        triggers.append("empty_queue_refill")
    if _is_quota_deferral_escalated(sig, pending, active):
        triggers.append("quota_deferral_escalation")
    if bool(sig.get("dispatcher_stale")):
        triggers.append("dispatcher_stale")
    return tuple(triggers)

def _has_lock_conflict(candidate_lock: str, held_locks: Sequence[str]) -> bool:
    return any(locks_conflict(candidate_lock, held) for held in held_locks)

def _p0_account_eligible(acct: AccountBudget, req: str, policy: BudgetPolicy) -> bool:
    if not acct.running or acct.auth_state in ("AUTH_REQUIRED", "CAPTCHA_HALT", "HALTED"):
        return False
    if acct.weekly_pct is not None and acct.weekly_pct >= policy.hard_weekly_pct:
        return False
    if "*" in acct.cooldown_models or req in acct.cooldown_models:
        return False
    if acct.worker_leases >= max(1, min(acct.max_leases, MAX_WORKER_LEASES)):
        return False
    proj = compute_projected_5h_pct(acct, policy)
    return proj is None or proj < policy.hard_5h_pct


def _select_p0_fast_lane_account(node: MissionNode, accounts: Sequence[AccountBudget], policy: BudgetPolicy) -> Optional[tuple]:
    req = str(node.model or "neon").strip().lower()
    avoid = str(node.avoid_account or "").strip()
    candidates = [
        ((1 if (avoid and acct.name == avoid) else 0,) + account_rank_key(acct, req, policy), acct.name, req, False)
        for acct in accounts
        if _p0_account_eligible(acct, req, policy)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, acct_name, model, downshifted = candidates[0]
    return acct_name, model, downshifted


def _try_admit_mission(node: MissionNode, held_locks: Sequence[str], sim_accounts: Sequence[AccountBudget], policy: BudgetPolicy, now_ts: Optional[float] = None) -> tuple:
    lock_key = derive_lock_key(node)
    if _has_lock_conflict(lock_key, held_locks):
        return None, SkippedMission(node.id, "lock_conflict", lock_key)
    choice = select_account_and_model(node, sim_accounts, policy)
    if choice is None and is_p0_self_infra_node(node):
        choice = _select_p0_fast_lane_account(node, sim_accounts, policy)
    if choice is None:
        next_iso, detail = compute_next_refresh_at(sim_accounts, node.model, policy, now_ts=now_ts)
        return None, SkippedMission(node.id, "DEFERRED_QUOTA_WAIT", detail, next_refresh_at=next_iso)
    acct_name, eff_model, downshifted = choice
    chosen_acct = next(a for a in sim_accounts if a.name == acct_name)
    reason = "p0_fast_lane" if is_p0_self_infra_node(node) else routing_reason_for_account(chosen_acct, policy)
    proj = compute_projected_5h_pct(chosen_acct, policy)
    return DispatchDecision(node.id, acct_name, eff_model, downshifted, lock_key, reason, proj, chosen_acct.mins_to_5h_reset), None


def _normalize_repo_key(repo: str) -> str:
    return str(repo or "").strip().rstrip("/")


def _attention_firewall_repo_sets(missions: Sequence[MissionNode], now_ts: Optional[float] = None) -> tuple:
    busy_user_repos: set = set()
    active_routine_repos: set = set()
    for m in missions:
        rkey = _normalize_repo_key(m.repo)
        if not rkey:
            continue
        if is_routine_auto_mission(m):
            if m.status in ("IN_PROGRESS", "VERIFY_PENDING"):
                active_routine_repos.add(rkey)
            continue
        if m.status in ("IN_PROGRESS", "VERIFY_PENDING") or (m.status == "PENDING" and not is_time_deferred(m.run_at, now_ts)):
            busy_user_repos.add(rkey)
    return busy_user_repos, active_routine_repos


def _attention_firewall_skip(node: MissionNode, busy_user_repos: set, active_routine_repos: set) -> Optional[SkippedMission]:
    if not is_routine_auto_mission(node):
        return None
    rkey = _normalize_repo_key(node.repo)
    if not rkey:
        return None
    if rkey in busy_user_repos:
        return SkippedMission(node.id, "attention_firewall_repo_busy", f"repo={rkey}")
    if rkey in active_routine_repos:
        return SkippedMission(node.id, "attention_firewall_single_flight", f"repo={rkey}")
    return None


def _batch_pre_skip(node: MissionNode, cap: int, slots_left: int, p0_fast_used: bool, fw_repos: tuple) -> Optional[SkippedMission]:
    fw_skip = _attention_firewall_skip(node, fw_repos[0], fw_repos[1])
    if fw_skip is not None:
        return fw_skip
    if cap > 0 and slots_left <= 0 and not (is_p0_self_infra_node(node) and not p0_fast_used):
        return SkippedMission(node.id, "concurrency_cap_reached", f"cap={cap}")
    return None


def _select_ready_batch(ready: Sequence[MissionNode], held_locks: list, sim_accounts: list, policy: BudgetPolicy, cap_slots: tuple) -> tuple:
    cap, slots_left, now_ts = cap_slots[:3]
    p0_fast_used = bool(cap_slots[3]) if len(cap_slots) > 3 else False
    fw_repos = cap_slots[4] if len(cap_slots) > 4 else (set(), set())
    dispatches, skipped = [], []
    for node in ready:
        pre_skip = _batch_pre_skip(node, cap, slots_left, p0_fast_used, fw_repos)
        if pre_skip is not None:
            skipped.append(pre_skip)
            continue
        decision, skip = _try_admit_mission(node, held_locks, sim_accounts, policy, now_ts=now_ts)
        if skip is not None:
            skipped.append(skip)
            continue
        dispatches.append(decision)
        if decision.lock_key:
            held_locks.append(decision.lock_key)
        sim_accounts = _consume_account_slot(sim_accounts, decision.account, decision.model)
        p0_fast_used = p0_fast_used or is_p0_self_infra_node(node)
        rkey = _normalize_repo_key(node.repo) if is_routine_auto_mission(node) else ""
        if rkey:
            fw_repos[1].add(rkey)
        slots_left -= 1
    return dispatches, skipped

def _has_actionable_pending(missions: Sequence[MissionNode], sched_ids: set, human_ids: set, now_ts: Optional[float] = None) -> bool:
    eff_sched = _transitive_scheduled_wait_ids(missions, now_ts=now_ts, seed_ids=sched_ids)
    for m in missions:
        if m.status == "PENDING" and m.id not in eff_sched and not any(d in human_ids for d in m.depends_on):
            return True
    return False

def _is_queue_stalled(missions: Sequence[MissionNode], ready: Sequence[MissionNode], skipped: Sequence[SkippedMission], active_count: int, now_ts: Optional[float] = None) -> bool:
    if active_count + sum(1 for m in missions if m.status == "VERIFY_PENDING") > 0:
        return False
    sched_ids = {s.mission_id for s in skipped if s.reason == "scheduled_wait"}
    human_ids = {m.id for m in missions if _is_human_blocked_node(m)}
    if not _has_actionable_pending(missions, sched_ids, human_ids, now_ts=now_ts):
        return False
    non_stalled = {"DEFERRED_QUOTA_WAIT", "attention_firewall_repo_busy", "attention_firewall_single_flight"}
    deferred_ids = {s.mission_id for s in skipped if s.reason in non_stalled}
    return not (bool(ready) and all(n.id in deferred_ids for n in ready))

def plan_dispatch(missions: Sequence[MissionNode], accounts: Sequence[AccountBudget], policy: Optional[BudgetPolicy] = None, efficiency: Optional[Mapping] = None, now_ts: Optional[float] = None) -> SchedulePlan:
    pol = policy or BudgetPolicy()
    cycles, missing_deps = validate_dag(missions)
    ready, skipped = resolve_ready_missions(missions, now_ts=now_ts)
    running_nodes = [m for m in missions if m.status == "IN_PROGRESS"]
    held_locks = [lk for lk in (derive_lock_key(m) for m in running_nodes) if lk]
    sim_accounts = list(accounts)
    pacing = compute_pacing_state(sim_accounts, pol)
    cap = pacing.effective_concurrency
    slots_left = max(0, cap - len(running_nodes))
    p0_running = any(is_p0_self_infra_node(m) for m in running_nodes)
    fw_repos = _attention_firewall_repo_sets(missions, now_ts=now_ts)
    dispatches, batch_skipped = _select_ready_batch(ready, held_locks, sim_accounts, pol, (cap, slots_left, now_ts, p0_running, fw_repos))
    skipped.extend(batch_skipped)
    stalled = _is_queue_stalled(missions, ready, skipped, len(running_nodes) + len(dispatches), now_ts=now_ts)
    wakes = _evaluate_wake_triggers(missions, (cycles, missing_deps), efficiency, stalled, now_ts)
    return SchedulePlan(tuple(dispatches), tuple(skipped), tuple(wakes), tuple(cycles), missing_deps, tuple(sorted(set(held_locks))), len(running_nodes) + len(dispatches), pacing)
