"""Stateless P0/deadlock exception wake replacing legacy stateful commander (VNEXT-02)."""
import json, pathlib, time
from typing import Callable, Optional, Sequence
from swarm.lease_client import UnixLeaseClient
from task.blocker_routing import (
    compute_exception_fingerprint,
    evaluate_fingerprint_dedup,
    is_human_authority_blocker,
    record_blocker_fingerprint,
)
from task.protocols import build_exception_wake_protocol_block
from task.reclamation import stop_and_release_task_quietly
from task.service import cmd_new
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic

EXCEPTION_WAKE_ROLE = "exception_wake"
EXCEPTION_WAKE_TITLE = "GTask Exception Handler"
DISPATCHER_STATE_FILE = "dispatcher_state.json"
DISPATCHER_LOCK_FILE = ".dispatcher.lock"
DEFAULT_EXCEPTION_COOLDOWN_SEC = 600
STUCK_WORKER_WAKE_IDLE_SEC = 600
QUOTA_HOT_STALL_IDLE_SEC = 300
MAX_STALL_ROTATIONS = 2
REPO_HARNESS_TAMPERED_REASON = "repo_harness_tampered"
REPO_HARNESS_TAMPERED_MIN_TICKS = 2
REPO_HARNESS_TAMPERED_STREAK_KEY = "repo_harness_tampered_streak"
HARD_ANOMALY_KINDS = frozenset({
    "bridge_ws_disconnected",
    "repo_harness_tampered",
    "reload_budget_exhausted",
    "dead_stream_stall_rotation_budget_exhausted",
})
NEON_TRIGGERS = frozenset({"deadlock", "deadlock_exception", "unhandled_halt_or_deadlock", "rfc", "paradigm_rfc_reflection"})


def select_wake_model(triggers: Sequence[str]) -> str:
    """Default to helium; escalate to neon only on deadlock or RFC triggers."""
    for raw in triggers:
        norm = str(raw or "").strip().lower()
        if norm in NEON_TRIGGERS or "deadlock" in norm or "rfc" in norm:
            return "neon"
    return "helium"


def _add_unique(found: list, val: str, allowed: frozenset) -> None:
    if val in allowed and val not in found:
        found.append(val)


def _is_severe_stuck_worker(item: dict) -> bool:
    if item.get("kind") != "dead_stream_stall" or not item.get("stuck_worker"):
        return False
    return int(item.get("idle_sec") or 0) >= STUCK_WORKER_WAKE_IDLE_SEC


def _should_rotate_stall(stall: dict, acct_quota: dict) -> bool:
    idle = int(stall.get("idle_sec") or 0)
    acct = acct_quota.get(str(stall.get("account") or "")) or {}
    pct = acct.get("current_pct")
    quota_full = pct is not None and float(pct) >= 100.0
    return idle >= STUCK_WORKER_WAKE_IDLE_SEC or (quota_full and idle >= QUOTA_HOT_STALL_IDLE_SEC)


def _rotate_single_stalled_mission(store: TaskStore, mission: dict, stall: dict, client_factory: Callable) -> tuple:
    mid = str(mission.get("id") or "")
    tid = str(mission.get("last_task_id") or "")
    rots = int(mission.get("stall_rotations") or 0)
    if rots >= MAX_STALL_ROTATIONS:
        return "", {
            "account": str(stall.get("account") or ""),
            "kind": "dead_stream_stall_rotation_budget_exhausted",
            "mission_id": mid,
            "task_id": tid,
            "idle_sec": int(stall.get("idle_sec") or 0),
        }
    stop_and_release_task_quietly(store, tid, client_factory)
    mission["status"] = "PENDING"
    mission["stall_rotations"] = rots + 1
    mission["attempts"] = max(0, int(mission.get("attempts") or 1) - 1)
    mission["last_stall_rotated_at"] = utc_now_iso()
    return tid, None


def _index_rotatable_stalls(stuck_worker_tabs: Sequence[dict], qmap: dict) -> dict:
    out = {}
    for s in stuck_worker_tabs or ():
        if isinstance(s, dict) and s.get("task_id") and _should_rotate_stall(s, qmap):
            out[str(s["task_id"])] = s
    return out


def _apply_stall_rotations(store: TaskStore, missions: Sequence, stalls: dict, client_factory: Callable) -> tuple:
    rotated_tids, exhausted = [], []
    for mission in missions:
        if not isinstance(mission, dict) or str(mission.get("status") or "").upper() != "IN_PROGRESS":
            continue
        stall = stalls.get(str(mission.get("last_task_id") or ""))
        if stall is None:
            continue
        tid, anom = _rotate_single_stalled_mission(store, mission, stall, client_factory)
        if tid:
            rotated_tids.append(tid)
        elif anom is not None:
            exhausted.append(anom)
    return rotated_tids, exhausted


def recover_stalled_in_progress_missions(
    store: TaskStore,
    stuck_worker_tabs: Sequence[dict],
    acct_quota: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> tuple:
    """Deterministically release wedged IN_PROGRESS mission leases so dispatch rotates them cleanly."""
    stalls = _index_rotatable_stalls(stuck_worker_tabs, acct_quota if isinstance(acct_quota, dict) else {})
    if not stalls:
        return [], []
    mpath = store.root / "missions.json"
    with _FileLock(store.root / ".missions.lock"):
        doc = _read_state(mpath)
        rotated_tids, exhausted = _apply_stall_rotations(store, doc.get("missions") or (), stalls, client_factory)
        if rotated_tids:
            write_json_atomic(mpath, doc)
    return rotated_tids, exhausted


def prepare_supervision_anomalies(
    store: TaskStore,
    health_anomalies: list,
    stuck_worker_tabs: Sequence[dict],
    acct_quota: Optional[dict],
    client_factory: Callable = UnixLeaseClient,
) -> tuple:
    rotated_tids, exhausted = recover_stalled_in_progress_missions(
        store, stuck_worker_tabs, acct_quota=acct_quota, client_factory=client_factory
    )
    if exhausted:
        health_anomalies.extend(exhausted)
    if not rotated_tids:
        return [], health_anomalies
    rot_set = set(rotated_tids)
    filtered = [
        a for a in health_anomalies
        if not (isinstance(a, dict) and a.get("kind") == "dead_stream_stall" and str(a.get("task_id") or "") in rot_set)
    ]
    return rotated_tids, filtered


def _collect_anomaly_trigger(found: list, item: object) -> None:
    if not isinstance(item, dict):
        return
    kind = str(item.get("kind") or "").strip()
    if is_human_authority_blocker(kind) or is_human_authority_blocker(item.get("reason")):
        return
    _add_unique(found, kind, HARD_ANOMALY_KINDS)
    if _is_severe_stuck_worker(item) and "stuck_worker_dead_stream_stall" not in found:
        found.append("stuck_worker_dead_stream_stall")


def collect_exception_triggers(health_anomalies: Sequence[dict], supervised: Optional[dict] = None) -> list:
    """Extract deduplicated hard P0/deadlock trigger names from patrol telemetry."""
    found = []
    for item in health_anomalies or ():
        _collect_anomaly_trigger(found, item)
    if isinstance(supervised, dict):
        sup_reason = str(supervised.get("reason") or "").strip()
        if not is_human_authority_blocker(sup_reason):
            _add_unique(found, sup_reason, HARD_ANOMALY_KINDS)
    return found


def _read_state(path: pathlib.Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _build_prompt(triggers: Sequence[str], context: Optional[dict] = None) -> str:
    ctx_json = json.dumps(context or {}, ensure_ascii=False)[:1200]
    joined = ", ".join(str(t) for t in triggers)
    proto = build_exception_wake_protocol_block(triggers)
    proto_part = f" {proto}" if proto else ""
    return f"[GTask Exception Wake] Hard trigger(s): {joined}. First run `devctl -- gtask snapshot --json` to inspect sandboxes, missions, patrol anomalies, and dispatcher state.{proto_part} Payload: {ctx_json}. Triage/unblock or park via `devctl -- gtask mission`; never bypass login/CAPTCHA."


def _record_wake_state(state_path: pathlib.Path, wake_info: dict) -> None:
    with _FileLock(state_path.with_name(".dispatcher_state.lock")):
        state = _read_state(state_path)
        prev = state.get("exception_wake")
        total = int(prev.get("total_wakes") or 0) if isinstance(prev, dict) else 0
        now_iso = utc_now_iso()
        state["exception_wake"] = {
            "last_wake_ts": int(wake_info["now_ts"]),
            "last_wake_at": now_iso,
            "last_triggers": wake_info["triggers"],
            "last_model": wake_info["model"],
            "last_task_id": wake_info["task_id"],
            "last_blocker_type": wake_info["blocker_type"],
            "last_fingerprint": wake_info["fingerprint"],
            "total_wakes": total + 1,
        }
        record_blocker_fingerprint(state, wake_info["blocker_type"], wake_info["fingerprint"], {
            "last_wake_ts": int(wake_info["now_ts"]),
            "last_wake_at": now_iso,
            "last_task_id": wake_info["task_id"],
        })
        write_json_atomic(state_path, state)


def _filter_agent_triggers(triggers: Sequence[str]) -> tuple:
    raw = [str(t).strip() for t in (triggers or ()) if str(t).strip()]
    if not raw:
        return [], "no_triggers"
    agent = [t for t in raw if not is_human_authority_blocker(t)]
    return (agent, "") if agent else ([], "human_authority_only")


def _spawn_locked_exception_wake(store: TaskStore, spec: dict, client_factory: Callable) -> dict:
    state_path = store.root / DISPATCHER_STATE_FILE
    with _FileLock(store.root / DISPATCHER_LOCK_FILE):
        fire, skip_reason, wait = evaluate_fingerprint_dedup(_read_state(state_path), spec["blocker_type"], spec["fingerprint"], spec["dedup_opts"])
        if not fire:
            out = {"ok": True, "skipped": True, "reason": skip_reason, "blocker_type": spec["blocker_type"], "state_fingerprint": spec["fingerprint"]}
            if wait > 0:
                out["wait_sec"] = wait
            return out
        try:
            spawned = cmd_new(store, {"auto": True, "model": spec["model"], "title": EXCEPTION_WAKE_TITLE, "role": EXCEPTION_WAKE_ROLE, "idle": "30m", "auto_release": True, "prompt": _build_prompt(spec["triggers"], spec["context"])}, client_factory=client_factory)
        except TaskError as exc:
            return {"ok": False, "skipped": True, "reason": exc.code, "message": str(exc)}
        _record_wake_state(state_path, {"now_ts": spec["now_ts"], "triggers": spec["triggers"], "model": spec["model"], "task_id": str(spawned.get("task_id") or ""), "blocker_type": spec["blocker_type"], "fingerprint": spec["fingerprint"]})
    return {"ok": True, "action": "spawned", "task_id": spawned.get("task_id", ""), "account": spawned.get("account", ""), "model": spec["model"], "triggers": spec["triggers"], "blocker_type": spec["blocker_type"], "state_fingerprint": spec["fingerprint"]}


def wake_exception_handler(store: TaskStore, triggers: Sequence[str], opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    """Spawn a single-shot stateless exception handler with state-fingerprint dedup in dispatcher_state.json."""
    trig_list, skip_reason = _filter_agent_triggers(triggers)
    if skip_reason:
        return {"ok": True, "skipped": True, "reason": skip_reason, "triggers": []}
    cfg = opts if isinstance(opts, dict) else {}
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    cooldown = max(0, int(cfg.get("cooldown_sec", DEFAULT_EXCEPTION_COOLDOWN_SEC)))
    blocker_type, fp = compute_exception_fingerprint(trig_list, cfg.get("context"))
    spec = {
        "triggers": trig_list,
        "model": str(cfg.get("model") or select_wake_model(trig_list)).strip().lower(),
        "context": cfg.get("context"),
        "now_ts": now_ts,
        "blocker_type": blocker_type,
        "fingerprint": fp,
        "dedup_opts": {"now_ts": now_ts, "cooldown_sec": cooldown, "force": bool(cfg.get("force")), "cooldown_reason": "cooldown_active"},
    }
    return _spawn_locked_exception_wake(store, spec, client_factory)


def _supervised_only_harness_tampered(supervised: Optional[dict]) -> bool:
    if not isinstance(supervised, dict):
        return False
    reason = str(supervised.get("reason") or "").strip()
    if reason == REPO_HARNESS_TAMPERED_REASON:
        return True
    if reason != "all_missions_repo_blocked":
        return False
    blocked = supervised.get("skipped_blocked") or supervised.get("repo_blocked") or ()
    dicts = [b for b in blocked if isinstance(b, dict)]
    return bool(dicts) and all(str(b.get("reason") or "").strip() == REPO_HARNESS_TAMPERED_REASON for b in dicts)


def _is_repo_harness_tampered_observed(wake_anoms: Optional[Sequence], supervised: Optional[dict]) -> bool:
    if _supervised_only_harness_tampered(supervised):
        return True
    return any(isinstance(a, dict) and str(a.get("kind") or "").strip() == REPO_HARNESS_TAMPERED_REASON for a in (wake_anoms or ()))


def update_repo_harness_tampered_streak(root: pathlib.Path, wake_anoms: Optional[Sequence], supervised: Optional[dict]) -> tuple:
    """Track consecutive patrol ticks of repo_harness_tampered in dispatcher_state.json; reset when clear."""
    observed = _is_repo_harness_tampered_observed(wake_anoms, supervised)
    state_path = pathlib.Path(root) / DISPATCHER_STATE_FILE
    with _FileLock(state_path.with_name(".dispatcher_state.lock")):
        state = _read_state(state_path)
        prev = int(state.get(REPO_HARNESS_TAMPERED_STREAK_KEY) or 0)
        streak = (prev + 1) if observed else 0
        if streak != prev or (observed and REPO_HARNESS_TAMPERED_STREAK_KEY not in state):
            state[REPO_HARNESS_TAMPERED_STREAK_KEY] = streak
            write_json_atomic(state_path, state)
    return streak >= REPO_HARNESS_TAMPERED_MIN_TICKS, streak


def suppress_unconfirmed_harness_tampered(wake_anoms: list, supervised: Optional[dict], confirmed: bool) -> tuple:
    """Return copies of (wake_anoms, supervised) with repo_harness_tampered stripped until confirmed."""
    if confirmed:
        return wake_anoms, supervised
    filtered_anoms = [a for a in wake_anoms if not (isinstance(a, dict) and str(a.get("kind") or "").strip() == REPO_HARNESS_TAMPERED_REASON)]
    eff_sup = {**supervised, "reason": "", "suppressed_reason": REPO_HARNESS_TAMPERED_REASON} if _supervised_only_harness_tampered(supervised) else supervised
    return filtered_anoms, eff_sup
