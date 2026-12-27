"""Stateless P0/deadlock exception wake replacing legacy stateful commander (VNEXT-02)."""
import json, pathlib, time
from typing import Callable, Optional, Sequence
from swarm.lease_client import UnixLeaseClient
from task.protocols import build_exception_wake_protocol_block
from task.service import cmd_new, cmd_rm
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic

EXCEPTION_WAKE_ROLE = "exception_wake"
EXCEPTION_WAKE_TITLE = "GTask Exception Handler"
DISPATCHER_STATE_FILE = "dispatcher_state.json"
DISPATCHER_LOCK_FILE = ".dispatcher.lock"
DEFAULT_EXCEPTION_COOLDOWN_SEC = 600
STUCK_WORKER_WAKE_IDLE_SEC = 600
QUOTA_HOT_STALL_IDLE_SEC = 300
MAX_STALL_ROTATIONS = 2
HARD_ANOMALY_KINDS = frozenset({
    "auth_required_detected",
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
    try:
        cmd_rm(store, tid, client_factory=client_factory)
    except TaskError:
        pass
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
    _add_unique(found, str(item.get("kind") or "").strip(), HARD_ANOMALY_KINDS)
    if _is_severe_stuck_worker(item) and "stuck_worker_dead_stream_stall" not in found:
        found.append("stuck_worker_dead_stream_stall")


def collect_exception_triggers(health_anomalies: Sequence[dict], supervised: Optional[dict] = None) -> list:
    """Extract deduplicated hard P0/deadlock trigger names from patrol telemetry."""
    found = []
    for item in health_anomalies or ():
        _collect_anomaly_trigger(found, item)
    if isinstance(supervised, dict):
        _add_unique(found, str(supervised.get("reason") or "").strip(), HARD_ANOMALY_KINDS)
        for w in supervised.get("wakes_dispatched") or ():
            if isinstance(w, dict):
                _add_unique(found, str(w.get("trigger") or "").strip(), NEON_TRIGGERS)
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


def _cooldown_wait(state_path: pathlib.Path, now_ts: float, cooldown: int, force: bool) -> int:
    if force or cooldown <= 0:
        return 0
    prev = _read_state(state_path).get("exception_wake")
    last_ts = float(prev.get("last_wake_ts") or 0.0) if isinstance(prev, dict) else 0.0
    return max(0, int(cooldown - (now_ts - last_ts)))


def _record_wake_state(state_path: pathlib.Path, now_ts: float, trig_list: list, model: str, task_id: str) -> None:
    state = _read_state(state_path)
    prev = state.get("exception_wake")
    total = int(prev.get("total_wakes") or 0) if isinstance(prev, dict) else 0
    state["exception_wake"] = {"last_wake_ts": int(now_ts), "last_wake_at": utc_now_iso(), "last_triggers": trig_list, "last_model": model, "last_task_id": task_id, "total_wakes": total + 1}
    write_json_atomic(state_path, state)


def wake_exception_handler(store: TaskStore, triggers: Sequence[str], opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    """Spawn a single-shot stateless exception handler with cooldown in dispatcher_state.json."""
    trig_list = [str(t).strip() for t in (triggers or ()) if str(t).strip()]
    if not trig_list:
        return {"ok": True, "skipped": True, "reason": "no_triggers"}
    cfg = opts if isinstance(opts, dict) else {}
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    cooldown = max(0, int(cfg.get("cooldown_sec", DEFAULT_EXCEPTION_COOLDOWN_SEC)))
    model = str(cfg.get("model") or select_wake_model(trig_list)).strip().lower()
    state_path = store.root / DISPATCHER_STATE_FILE
    with _FileLock(store.root / DISPATCHER_LOCK_FILE):
        wait = _cooldown_wait(state_path, now_ts, cooldown, bool(cfg.get("force")))
        if wait > 0:
            return {"ok": True, "skipped": True, "reason": "cooldown_active", "wait_sec": wait}
        try:
            spawned = cmd_new(store, {"auto": True, "model": model, "title": EXCEPTION_WAKE_TITLE, "role": EXCEPTION_WAKE_ROLE, "prompt": _build_prompt(trig_list, cfg.get("context"))}, client_factory=client_factory)
        except TaskError as exc:
            return {"ok": False, "skipped": True, "reason": exc.code, "message": str(exc)}
        _record_wake_state(state_path, now_ts, trig_list, model, str(spawned.get("task_id") or ""))
    return {"ok": True, "action": "spawned", "task_id": spawned.get("task_id", ""), "account": spawned.get("account", ""), "model": model, "triggers": trig_list}
