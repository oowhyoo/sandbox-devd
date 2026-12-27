import json
import pathlib
import time
from typing import Callable, Optional

from swarm.lease_client import UnixLeaseClient
from task.blocker_routing import all_repo_blocks_human_authority, is_human_authority_blocker
from task.memory import get_memory_summary, run_memory_maintenance
from task.mission import _is_self_infra_card, read_missions_with_archive
from task.protocols import CRITIC_AXES, build_critic_two_axis_rubric, evaluate_critic_verdict
from task.schedule import is_time_deferred
from task.sentinel import (
    MINI_OBSERVER_INTERVAL_SEC, MINI_OBSERVER_ROLE, MINI_OBSERVER_TITLE, MINI_OBSERVER_VERDICTS,
    build_mini_observer_prompt, count_all_done_missions, evaluate_l05_sentinel, parse_mini_observer_verdict,
    poll_mini_observer_and_escalate, should_trigger_mini_observer, trigger_mini_observer,
)
from task.service import cmd_new, cmd_read, cmd_rm
from task.store import (
    TaskError,
    TaskStore,
    _FileLock,
    find_active_task_by_role,
    parse_iso_ts,
    utc_now_iso,
    write_json_atomic,
)

META_STATE_FILE = "meta_audit_state.json"
META_AUDIT_DIR_REL = "~/.local/share/gemini-auto/audits"
META_REPORT_REL = "~/.local/share/gemini-auto/audits/meta-system-audit.md"
_REACTIVE_BACKOFF_SCHEDULE = (900, 3600, 14400)
META_TITLE = "GTask L3 Trajectory Miner"
CRITIC_TITLE = "GTask L2 Critic"
CRITIC_ROLE = "critic"
CRITIC_VERDICTS = ("PASS", "REJECT", "PARK")
DEFAULT_MIN_INTERVAL_SEC = 1500
DEFAULT_REACTIVE_COOLDOWN_SEC = 900
DEFAULT_MAX_RUNS = 24
DEFAULT_MAX_TURNS = 6
DEFAULT_MAX_AGE_SEC = 10800
EFFICIENCY_WINDOW_SEC = 7200
MIN_HEALTHY_CONCURRENCY = 1.5
MAX_HEALTHY_IDLE_RATIO = 0.25
DEFAULT_L3_MODEL = "neon"
L3_BATCH_USER_MISSIONS = 10
L3_FIRST_PASS_RATE_THRESHOLD = 0.70
L3_MIN_EVALUATED_MISSIONS = 2
DEFAULT_DEVD_AUDIT_PATH = pathlib.Path.home() / ".local" / "share" / "devd" / "audit.jsonl"
_RUNNING_STATES = ("RUNNING", "ACTIVE", "THINKING", "TOOL_RUNNING", "WAITING_APPROVAL")
_DEMAND_STATES = ("PENDING", "IN_PROGRESS", "VERIFY_PENDING")
_CRITIC_FAILURE_STATES = ("FAILED", "HALTED", "PENDING", "RETRY_PENDING")
_TERMINAL_EVAL_STATES = ("DONE", "FAILED", "PARKED_NEEDS_DECISION", "HALTED")
_REACTIVE_SUPERVISED_REASONS = (
    "all_missions_repo_blocked",
    "repo_harness_tampered",
    "dead_stream_stall_rotation_budget_exhausted",
)
_REACTIVE_ANOMALY_KINDS = ("bridge_ws_disconnected", "reload_budget_exhausted")


def _default_state() -> dict:
    return {
        "enabled": True,
        "max_runs": DEFAULT_MAX_RUNS,
        "runs_completed": 0,
        "min_interval_sec": DEFAULT_MIN_INTERVAL_SEC,
        "reactive_cooldown_sec": DEFAULT_REACTIVE_COOLDOWN_SEC,
        "last_run_ts": 0,
        "last_reactive_ts": 0,
        "last_l3_user_done_count": 0,
        "last_mini_observer_ts": 0,
        "last_mini_observer_done_count": 0,
        "last_mini_observer_task_id": "",
        "last_mini_observer_verdict": "",
        "mini_observer_runs": 0,
        "critic_runs": 0,
        "critic_history": {},
    }


def _read_state(path: pathlib.Path) -> dict:
    base = _default_state()
    if not path.is_file():
        return base
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return base
    if not isinstance(doc, dict):
        return base
    base.update(doc)
    return base


def _update_meta_state(spath: pathlib.Path, updater: Callable[[dict], None]) -> dict:
    with _FileLock(spath.with_name(".meta_audit.lock")):
        fresh = _read_state(spath)
        updater(fresh)
        write_json_atomic(spath, fresh)
        return fresh


def _load_recent_patrol_rows(root: pathlib.Path, now_ts: float, window_sec: int) -> list:
    p = root / "patrol_log.jsonl"
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
    except OSError:
        return []
    rows = []
    cutoff = now_ts - window_sec
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ts = parse_iso_ts(obj.get("ts"))
        if ts is not None and ts >= cutoff:
            rows.append(obj)
    return rows


def _mission_lock_key(mission: dict, idx: int) -> str:
    lk = str(mission.get("lock_key") or "").strip().rstrip("/")
    if lk:
        return lk
    repo = str(mission.get("repo") or "").strip().rstrip("/")
    if repo:
        return f"repo:{repo}"
    mid = str(mission.get("id") or f"idx:{idx}").strip()
    return f"mission:{mid}"


def _inspect_mission_demand(root: pathlib.Path, now_ts: Optional[float] = None) -> tuple:
    p = root / "missions.json"
    if not p.is_file():
        return 0, 0, 0, 0
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0, 0, 0, 0
    items = doc.get("missions") if isinstance(doc, dict) else []
    if not isinstance(items, list):
        return 0, 0, 0, 0
    done, demand, repo_keys = 0, 0, set()
    for idx, m in enumerate(items):
        if not isinstance(m, dict):
            continue
        st = str(m.get("status") or "").upper()
        if st == "DONE":
            done += 1
        elif st in _DEMAND_STATES and not (st == "PENDING" and is_time_deferred(m.get("run_at"), now_ts)):
            demand += 1
            repo_keys.add(_mission_lock_key(m, idx))
    return done, len(items), demand, len(repo_keys)


def _count_mission_demand(root: pathlib.Path, now_ts: Optional[float] = None) -> tuple:
    done, total, demand, _ = _inspect_mission_demand(root, now_ts=now_ts)
    return done, total, demand


def _count_done_missions(root: pathlib.Path) -> tuple:
    done, total, _, _ = _inspect_mission_demand(root)
    return done, total


def _effective_min_concurrency(distinct_repos: int, target: float = MIN_HEALTHY_CONCURRENCY) -> float:
    if distinct_repos <= 0:
        return 0.0
    return round(min(float(target), float(distinct_repos)), 2)


def _row_running_count(row: dict) -> int:
    tasks = row.get("active_tasks") or []
    return sum(1 for t in tasks if isinstance(t, dict) and str(t.get("status") or "") in _RUNNING_STATES)


def _classify_row_demand(row: dict, running_cnt: int) -> str:
    raw = row.get("runnable_demand")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return "demand" if (raw > 0 or running_cnt > 0) else "drained"
    qd = row.get("queue_demand")
    if isinstance(qd, dict) and isinstance(qd.get("runnable_nodes"), int) and not isinstance(qd.get("runnable_nodes"), bool):
        return "demand" if (int(qd["runnable_nodes"]) > 0 or running_cnt > 0) else "drained"
    if isinstance(qd, int) and not isinstance(qd, bool):
        return "demand" if (qd > 0 or running_cnt > 0) else "drained"
    return "unknown"


def _partition_demand_samples(rows: list) -> tuple:
    counts = []
    demand_counts = []
    drained_samples = 0
    drained_idle = 0
    unknown_samples = 0
    for r in rows:
        c = _row_running_count(r)
        counts.append(c)
        kind = _classify_row_demand(r, c)
        if kind == "demand":
            demand_counts.append(c)
        elif kind == "drained":
            drained_samples += 1
            if c == 0:
                drained_idle += 1
        else:
            unknown_samples += 1
    return counts, demand_counts, drained_samples, drained_idle, unknown_samples


def _ratio_and_avg(values: list) -> tuple:
    if not values:
        return 0.0, 0.0
    return round(sum(values) / len(values), 2), round(sum(1 for c in values if c == 0) / len(values), 2)


def _sum_turns_5h(latest_row: dict) -> int:
    accts = latest_row.get("accounts") or []
    return sum(int(a.get("turns_5h") or 0) for a in accts if isinstance(a, dict))


def compute_system_efficiency_metrics(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    window_sec: int = EFFICIENCY_WINDOW_SEC,
) -> dict:
    ts_now = time.time() if now_ts is None else float(now_ts)
    rows = _load_recent_patrol_rows(root, ts_now, window_sec)
    done_cnt, total_cnt, demand_cnt, distinct_repos = _inspect_mission_demand(root, now_ts=ts_now)
    quiescent = demand_cnt == 0
    eff_min_conc = _effective_min_concurrency(distinct_repos)
    if not rows:
        return {
            "window_sec": window_sec,
            "samples": 0,
            "demand_samples": 0,
            "drained_samples": 0,
            "unknown_samples": 0,
            "avg_concurrency": 0.0,
            "demand_avg_concurrency": 0.0,
            "effective_min_concurrency": eff_min_conc,
            "distinct_runnable_repos": distinct_repos,
            "idle_ratio": 0.0,
            "demand_idle_ratio": 0.0,
            "drained_idle_ratio": 0.0,
            "runnable_demand": demand_cnt,
            "quiescent": quiescent,
            "turns_5h_total": 0,
            "done_missions": done_cnt,
            "total_missions": total_cnt,
            "efficiency_alert": False,
        }
    counts, demand_counts, drained_samples, drained_idle, unknown_samples = _partition_demand_samples(rows)
    avg_conc, idle_ratio = _ratio_and_avg(counts)
    demand_avg_conc, demand_idle_ratio = _ratio_and_avg(demand_counts)
    drained_idle_ratio = round(drained_idle / len(rows), 2)
    alert = (
        (not quiescent)
        and (len(demand_counts) >= 3)
        and (demand_avg_conc < eff_min_conc or demand_idle_ratio > MAX_HEALTHY_IDLE_RATIO)
    )
    return {
        "window_sec": window_sec,
        "samples": len(rows),
        "demand_samples": len(demand_counts),
        "drained_samples": drained_samples,
        "unknown_samples": unknown_samples,
        "avg_concurrency": avg_conc,
        "demand_avg_concurrency": demand_avg_conc,
        "effective_min_concurrency": eff_min_conc,
        "distinct_runnable_repos": distinct_repos,
        "idle_ratio": idle_ratio,
        "demand_idle_ratio": demand_idle_ratio,
        "drained_idle_ratio": drained_idle_ratio,
        "runnable_demand": demand_cnt,
        "quiescent": quiescent,
        "turns_5h_total": _sum_turns_5h(rows[-1]),
        "done_missions": done_cnt,
        "total_missions": total_cnt,
        "efficiency_alert": alert,
    }


def should_trigger_critic(mission: dict) -> tuple:
    """L2 Critic gate: fire on VERIFY_PENDING or attempt>=2 failure; bypass when critic_skip=True."""
    if not isinstance(mission, dict):
        return False, "invalid_mission"
    if bool(mission.get("critic_skip")):
        return False, "critic_skip"
    status = str(mission.get("status") or "").strip().upper()
    if status == "VERIFY_PENDING":
        return True, "verify_pending"
    attempts = int(mission.get("attempts") or mission.get("attempt") or 0)
    if attempts >= 2 and status in _CRITIC_FAILURE_STATES:
        return True, "attempt_gte_2"
    return False, "not_eligible"


def select_critic_model(mission: dict) -> str:
    if not isinstance(mission, dict):
        return "neon"
    if bool(mission.get("read_only")):
        return "helium"
    scope = str(mission.get("lock_scope") or "").strip().lower()
    mid = str(mission.get("id") or "").strip().upper()
    tags = {str(t).strip().lower() for t in (mission.get("tags") or []) if str(t).strip()}
    if scope.startswith(("docs", "doc")) or scope.endswith(".md") or mid.startswith(("DOC-", "AUDIT-")) or bool(tags & {"doc", "docs", "artifact", "read_only", "readonly"}):
        return "helium"
    return "neon"


def build_critic_prompt(mission: dict, root: pathlib.Path, reason: str = "verify_pending") -> str:
    """Build fresh-context read-only helium two-axis L2 Critic prompt."""
    _ = root
    mid = str(mission.get("id") or "M?").strip()
    target = str(mission.get("worktree_path") or mission.get("repo") or "").strip() or "(target repo)"
    branch = str(mission.get("worktree_branch") or "").strip()
    branch_note = f", branch={branch}" if branch else ""
    task_id = str(mission.get("last_task_id") or "").strip()
    attempts = int(mission.get("attempts") or mission.get("attempt") or 1)
    objective = str(mission.get("objective") or "").strip()
    criteria = str(mission.get("done_criteria") or "").strip()
    read_cmd = f"`devctl -- gtask read {task_id}`" if task_id else "`devctl -- gtask ls`"
    parts = [
        f"[GTask L2 Critic] Read-only two-axis verification for mission {mid} (trigger={reason}, attempt={attempts}, repo={target}{branch_note}).",
        f"STAGE 1 (Primary Evidence): Run `devctl -- gtask snapshot --json`, inspect `git diff` and test output in {target}, and check worker trajectory tail via {read_cmd}.",
    ]
    if objective:
        parts.append(f"Objective: {objective}")
    if criteria:
        parts.append(f"Done Criteria: {criteria}")
    parts.extend([
        build_critic_two_axis_rubric(mid),
        "Guardrails: strictly read-only on target repo code; never edit source files directly, never bypass git hooks or CAPTCHA/login.",
    ])
    return " ".join(parts)


def _critic_dedup_hit(spath: pathlib.Path, dedup_key: str, force: bool, now_ts: Optional[float] = None, cooldown_sec: int = 0) -> Optional[dict]:
    if force:
        return None
    history = _read_state(spath).get("critic_history")
    entry = history.get(dedup_key) if isinstance(history, dict) else None
    if not isinstance(entry, dict):
        return None
    if cooldown_sec > 0 and now_ts is not None and (now_ts - float(entry.get("ts") or 0)) >= cooldown_sec:
        return None
    return entry


def _record_critic_dispatch(spath: pathlib.Path, dedup_key: str, entry: dict) -> None:
    def _updater(fresh: dict) -> None:
        fresh["critic_runs"] = int(fresh.get("critic_runs") or 0) + 1
        hist = fresh.get("critic_history")
        hist = dict(hist) if isinstance(hist, dict) else {}
        hist[dedup_key] = entry
        if len(hist) > 200:
            hist = {k: hist[k] for k in list(hist.keys())[-200:]}
        fresh["critic_history"] = hist

    _update_meta_state(spath, _updater)


def trigger_critic(
    store: TaskStore,
    mission: dict,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Spawn an event-driven, fresh-context, read-only helium L2 Critic session."""
    cfg = opts if isinstance(opts, dict) else {}
    mid = str(mission.get("id") or "").strip() if isinstance(mission, dict) else ""
    eligible, reason = should_trigger_critic(mission)
    if not eligible:
        return {"ok": True, "triggered": False, "skipped": True, "reason": reason, "mission_id": mid}
    attempt = int(mission.get("attempts") or mission.get("attempt") or 1)
    dedup_key = f"{mid}:{attempt}:{reason}"
    now_ts = int(time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"]))
    spath = store.root / META_STATE_FILE
    prior = _critic_dedup_hit(spath, dedup_key, bool(cfg.get("force")), now_ts=now_ts, cooldown_sec=int(cfg.get("cooldown_sec") or 0))
    if prior is not None:
        return {"ok": True, "triggered": False, "skipped": True, "reason": "critic_already_dispatched", "mission_id": mid, "task_id": prior.get("task_id", "")}
    eff_model = str(cfg.get("model") or (select_critic_model(mission) if cfg.get("auto_model") else "helium")).strip().lower()
    acct = str(cfg.get("account") or "").strip()
    task_opts = {
        "account": acct or None,
        "auto": not bool(acct),
        "model": eff_model,
        "fallback": False,
        "reuse": False,
        "title": f"{CRITIC_TITLE}: {mid}",
        "role": CRITIC_ROLE,
        "idle": "30m",
        "auto_release": True,
        "max_steers": 4,
        "prompt": build_critic_prompt(mission, store.root, reason=reason),
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message, "mission_id": mid}
    _record_critic_dispatch(spath, dedup_key, {"task_id": res.get("task_id", ""), "ts": now_ts, "reason": reason, "model": eff_model})
    return {"ok": True, "triggered": True, "skipped": False, "reason": reason, "mission_id": mid, "attempt": attempt, "task_id": res.get("task_id", ""), "account": res.get("account", acct), "model": eff_model, "role": CRITIC_ROLE, "verdicts": list(CRITIC_VERDICTS), "axes": list(CRITIC_AXES)}


def _is_policy_deny_record(rec: dict) -> bool:
    for key in ("decision", "policy_decision", "outcome", "kind"):
        if "DENY" in str(rec.get(key) or "").upper():
            return True
    return False


def _is_nonzero_exit(rec: dict) -> bool:
    code = rec.get("exit_code")
    return isinstance(code, int) and not isinstance(code, bool) and code != 0


def _parse_audit_line(line: str) -> Optional[dict]:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        return None
    return rec if isinstance(rec, dict) else None


def _accumulate_audit_record(summary: dict, rec: dict) -> None:
    if str(rec.get("record_kind") or "").strip() == "client_timing":
        summary["excluded_client_timing"] += 1
        return
    summary["records_analyzed"] += 1
    if _is_policy_deny_record(rec):
        summary["policy_denies"] += 1
    if not _is_nonzero_exit(rec):
        return
    summary["nonzero_exits"] += 1
    tool_name = str(rec.get("tool") or rec.get("cmd") or "").strip()
    if tool_name == "edit_file":
        summary["edit_failures"] += 1


def summarize_devd_audit(audit_path: pathlib.Path = DEFAULT_DEVD_AUDIT_PATH, max_lines: int = 500) -> dict:
    """Summarize devd audit.jsonl excluding noisy client_timing records."""
    summary = {
        "path": str(audit_path),
        "records_analyzed": 0,
        "excluded_client_timing": 0,
        "policy_denies": 0,
        "nonzero_exits": 0,
        "edit_failures": 0,
    }
    if not audit_path.is_file() or max_lines <= 0:
        return summary
    try:
        lines = audit_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        return summary
    for line in lines:
        rec = _parse_audit_line(line)
        if rec is not None:
            _accumulate_audit_record(summary, rec)
    return summary


def _classify_l3_mission(m: object) -> tuple:
    if not isinstance(m, dict):
        return False, "", False, False
    if _is_self_infra_card(str(m.get("id") or "").strip()):
        return False, "", False, False
    status = str(m.get("status") or "").strip().upper()
    is_done = status == "DONE"
    tid = str(m.get("last_task_id") or "").strip() if is_done else ""
    is_eval = status in _TERMINAL_EVAL_STATES and not m.get("critic_skip")
    is_first_pass = is_eval and is_done and int(m.get("attempts") or 1) <= 1
    return is_done, tid, is_eval, is_first_pass


def _tally_l3_missions(missions: list) -> tuple:
    user_done = 0
    evaluated = 0
    first_pass_hits = 0
    recent_task_ids = []
    for m in missions:
        is_done, tid, is_eval, is_first_pass = _classify_l3_mission(m)
        user_done += int(is_done)
        evaluated += int(is_eval)
        first_pass_hits += int(is_first_pass)
        if tid:
            recent_task_ids.append(tid)
    return user_done, evaluated, first_pass_hits, recent_task_ids[:10]


def _evaluate_l3_due(delta: int, batch_size: int, evaluated: int, rate: float, threshold: float) -> tuple:
    if delta >= max(1, int(batch_size)):
        return True, f"batch_{int(batch_size)}_user_missions"
    if evaluated >= L3_MIN_EVALUATED_MISSIONS and rate < float(threshold):
        return True, "first_pass_rate_below_threshold"
    return False, "batch_threshold_not_met"


def compute_l3_batch_metrics(
    root: pathlib.Path,
    state: Optional[dict] = None,
    batch_size: int = L3_BATCH_USER_MISSIONS,
    first_pass_threshold: float = L3_FIRST_PASS_RATE_THRESHOLD,
) -> dict:
    """Compute batch L3 eligibility from completed user missions and first-pass critic rate."""
    st = state if isinstance(state, dict) else _read_state(root / META_STATE_FILE)
    user_done, evaluated, first_pass_hits, recent_ids = _tally_l3_missions(read_missions_with_archive(root))
    watermark = int(st.get("last_l3_user_done_count") or 0)
    delta = max(0, user_done - watermark)
    rate = round(first_pass_hits / evaluated, 4) if evaluated > 0 else 1.0
    due, trigger_reason = _evaluate_l3_due(delta, batch_size, evaluated, rate, first_pass_threshold)
    return {
        "user_done_count": user_done,
        "last_l3_user_done_count": watermark,
        "user_done_delta": delta,
        "batch_size": int(batch_size),
        "evaluated_missions": evaluated,
        "first_pass_hits": first_pass_hits,
        "first_pass_rate": rate,
        "first_pass_threshold": float(first_pass_threshold),
        "due": due,
        "trigger_reason": trigger_reason,
        "recent_task_ids": recent_ids,
    }


def _find_active_sentinel(store: TaskStore) -> Optional[dict]:
    state = _read_state(store.root / META_STATE_FILE)
    tracked_id = str(state.get("last_task_id") or "")
    return find_active_task_by_role(store, "meta_audit", META_TITLE, tracked_id=tracked_id)


def _sentinel_status(store: TaskStore, rec: dict, client_factory: Callable) -> tuple:
    try:
        snap = cmd_read(store, rec["task_id"], full=False, client_factory=client_factory)
    except TaskError:
        return "", 0
    return str(snap.get("status") or ""), int(snap.get("turn_seq") or 0)


def _sentinel_needs_rotation(rec: dict, turn_seq: int) -> bool:
    if turn_seq >= DEFAULT_MAX_TURNS:
        return True
    ts = parse_iso_ts(rec.get("created_at"))
    return ts is not None and (time.time() - ts) >= DEFAULT_MAX_AGE_SEC


def _prepare_sentinel(store: TaskStore, client_factory: Callable) -> tuple:
    existing = _find_active_sentinel(store)
    if not existing:
        return None, False
    st, turns = _sentinel_status(store, existing, client_factory)
    if st in _RUNNING_STATES:
        return {"ok": True, "skipped": True, "reason": "sentinel_still_running", "task_id": existing["task_id"]}, False
    if not _sentinel_needs_rotation(existing, turns):
        return None, False
    try:
        cmd_rm(store, existing["task_id"], client_factory=client_factory)
    except TaskError:
        pass
    return None, True


def _build_meta_prompt(
    root: pathlib.Path,
    run_no: int,
    reason: str = "batch_l3",
    metrics: Optional[dict] = None,
    memory_summary: Optional[dict] = None,
) -> str:
    """Build Anti-Goodhart L3 Batch Trajectory Miner prompt (no P5-P15 auto-injection)."""
    m = metrics or compute_system_efficiency_metrics(root)
    mem = memory_summary or get_memory_summary(root=root)
    l3 = compute_l3_batch_metrics(root)
    d_idle = m.get("demand_idle_ratio", m["idle_ratio"])
    q_idle = m.get("drained_idle_ratio", 0.0)
    r_demand = m.get("runnable_demand", 0)
    quiescent = m.get("quiescent", False)
    eff_target = m.get("effective_min_concurrency", MIN_HEALTHY_CONCURRENCY)
    distinct_repos = m.get("distinct_runnable_repos", 0)
    unknown_n = m.get("unknown_samples", 0)
    d_avg = m.get("demand_avg_concurrency", m["avg_concurrency"])
    metric_line = (
        f"LIVE_EFFICIENCY_2H: samples={m['samples']} unknown_samples={unknown_n} "
        f"avg_concurrency={m['avg_concurrency']} demand_avg_concurrency={d_avg} "
        f"(target>={eff_target}, distinct_repos={distinct_repos}) "
        f"idle_ratio={m['idle_ratio']} demand_idle_ratio={d_idle} (target<=0.25) "
        f"drained_idle_ratio={q_idle} runnable_demand={r_demand} quiescent={quiescent} "
        f"done={m['done_missions']}/{m['total_missions']} turns_5h={m['turns_5h_total']} "
        f"efficiency_alert={m['efficiency_alert']}. "
        f"L3_BATCH: user_done={l3['user_done_count']} delta={l3['user_done_delta']}/{l3['batch_size']} "
        f"first_pass_rate={l3['first_pass_rate']}. "
        f"MEMORY_3TIER: active={mem['playbooks_active']}/{mem['playbooks_total']} "
        f"inactive={mem['playbooks_inactive']} episodes={mem['episodes_total']}."
    )
    return " ".join([
        f"You are the L3 Batch Trajectory Miner & System Auditor (Run #{run_no}, trigger={reason}). Audit systemic friction across workers, scheduling, and quota ROI—not individual PR reviews.",
        metric_line,
        "STAGE 1 (Read-Only Snapshot): Read `~/.local/share/gemini-auto/snapshot.json` via `~/.local/bin/devctl read_file` (fallback: `~/.local/bin/devctl -- gtask snapshot --json`) to inspect sandboxes, idle/expiring quota, TURN_COMPLETED lease bloat, VERIFY_PENDING queues, and patrol/dispatcher health.",
        "STAGE 2 (Silent-Friction & Drift Audit): (a) Compare recent DONE/retried worker traces (`~/.local/bin/devctl -- gtask export <task_id>`) against ~/.local/share/devd/audit.jsonl (excluding record_kind == \"client_timing\") to flag POLICY_DECISION_DENY, cold-start path/warmup waste, and high-churn retries; (b) inspect `git log`, normalized quota ROI in quota_state.json, idle account headroom, and systemd vs. control-plane.md drift; (c) flag bloated/drifting SKILL.md or AGENTS.md (changelogs, --help caches, no-ops).",
        f"STAGE 3 (Autonomous Triage & Anti-Goodhart Output): Append concise bulleted findings (metric + evidence + fix) to {META_REPORT_REL}, then self-triage each structural finding: (A) Auto-enqueue directly via `~/.local/bin/devctl -- gtask mission add` (priority >= 20, respecting the hard <=20% self-infra queue cap; never P5-P15) for internal codebase/engineering improvements that are worktree-reversible and objectively verifiable by tests + harnesscheck + L2 Critic (modularity/logic reduction, dead-code removal, scheduler/quota/token tuning, drift fixes, telemetry/spool observability); (B) Escalate via RFC (`~/.local/share/gemini-auto/audits/rfc-*.md`, outside live git checkouts) ONLY when a change crosses trust/security boundaries (sudo/auth/devd/data deletion), product direction, or irreversible migrations.",
        "Guardrails: never touch live devd; never restart containers; never bypass hooks or CAPTCHA/login; never delete user data.",
    ])


def _supervised_reactive_trigger(supervised: Optional[dict]) -> str:
    if not isinstance(supervised, dict):
        return ""
    if supervised.get("ok") is False:
        return f"supervised_error:{supervised.get('error') or 'unknown'}"
    reason = str(supervised.get("reason") or "")
    if reason == "all_missions_repo_blocked" and all_repo_blocks_human_authority(supervised):
        return ""
    return f"supervised_{reason}" if reason in _REACTIVE_SUPERVISED_REASONS else ""


def _detect_reactive_trigger(supervised: Optional[dict], health_anomalies: Optional[list]) -> str:
    sup = _supervised_reactive_trigger(supervised)
    if sup:
        return sup
    for item in health_anomalies or []:
        if isinstance(item, dict):
            kind = str(item.get("kind") or "")
            if kind in _REACTIVE_ANOMALY_KINDS and not is_human_authority_blocker(kind):
                return f"anomaly_{kind}"
    return ""


def _compute_reactive_cooldown(state: dict, trigger: str) -> int:
    base = int(state.get("reactive_cooldown_sec") or DEFAULT_REACTIVE_COOLDOWN_SEC)
    same = str(state.get("last_reactive_trigger") or "") == trigger
    repeat = int(state.get("reactive_repeat_count") or 0) if same else 0
    idx = min(max(0, repeat), len(_REACTIVE_BACKOFF_SCHEDULE) - 1)
    return max(base, _REACTIVE_BACKOFF_SCHEDULE[idx])


def _sentinel_reactive_trigger(supervised: Optional[dict], sentinel: Optional[dict]) -> str:
    if not isinstance(sentinel, dict) or not sentinel.get("triggered"):
        return ""
    reasons = [str(r) for r in (sentinel.get("reasons") or []) if r]
    human_blocked = isinstance(supervised, dict) and not supervised.get("dispatched") and (
        is_human_authority_blocker(supervised.get("reason")) or all_repo_blocks_human_authority(supervised)
    )
    if human_blocked:
        reasons = [r for r in reasons if r != "concurrency_starvation"]
    return f"l05_sentinel:{reasons[0]}" if reasons else ("" if human_blocked else str(sentinel.get("trigger_reason") or "l05_sentinel"))


def maybe_trigger_reactive_meta_audit(
    store: TaskStore,
    supervised: Optional[dict],
    health_anomalies: Optional[list],
    client_factory: Callable = UnixLeaseClient,
    sentinel: Optional[dict] = None,
) -> Optional[dict]:
    trigger = _detect_reactive_trigger(supervised, health_anomalies) or _sentinel_reactive_trigger(supervised, sentinel)
    if not trigger:
        return None
    spath = store.root / META_STATE_FILE
    state = _read_state(spath)
    if not state.get("enabled"):
        return None
    now_ts = time.time()
    cooldown = _compute_reactive_cooldown(state, trigger)
    last_ts = max(float(state.get("last_reactive_ts") or 0), float(state.get("last_run_ts") or 0))
    if (now_ts - last_ts) < cooldown:
        return {"skipped": True, "reason": "reactive_cooldown", "trigger": trigger, "cooldown_sec": cooldown}
    out = cmd_meta_audit(store, force=True, model=DEFAULT_L3_MODEL, reason=trigger, client_factory=client_factory)
    if out.get("ok") and not out.get("skipped"):
        def _mark_reactive(fresh: dict) -> None:
            same = str(fresh.get("last_reactive_trigger") or "") == trigger
            fresh["reactive_repeat_count"] = (int(fresh.get("reactive_repeat_count") or 0) + 1) if same else 1
            fresh["last_reactive_ts"] = int(now_ts)
            fresh["last_reactive_trigger"] = trigger

        _update_meta_state(spath, _mark_reactive)
    return out


def _l3_gate_skip(state: dict, l3_metrics: dict, force: bool) -> Optional[dict]:
    runs = int(state.get("runs_completed") or 0)
    max_runs = int(state.get("max_runs") or DEFAULT_MAX_RUNS)
    if force:
        return None
    if not state.get("enabled") or runs >= max_runs:
        return {
            "ok": True,
            "triggered": False,
            "skipped": True,
            "reason": "disabled_or_max_runs",
            "runs_completed": runs,
            "max_runs": max_runs,
        }
    if not l3_metrics.get("due"):
        return {
            "ok": True,
            "triggered": False,
            "skipped": True,
            "reason": "batch_threshold_not_met",
            "runs_completed": runs,
            "max_runs": max_runs,
            "l3_metrics": l3_metrics,
        }
    return None


def _record_l3_run(spath: pathlib.Path, now_ts: float, res: dict, meta: dict) -> dict:
    def _updater(fresh: dict) -> None:
        fresh["runs_completed"] = int(fresh.get("runs_completed") or 0) + 1
        fresh["last_run_ts"] = int(now_ts)
        fresh["last_run_at"] = utc_now_iso()
        fresh["last_task_id"] = res.get("task_id")
        fresh["last_reason"] = meta["reason"]
        fresh["last_l3_user_done_count"] = meta["l3_metrics"]["user_done_count"]
        fresh["last_mini_observer_done_count"] = count_all_done_missions(spath.parent)
        fresh["last_first_pass_rate"] = meta["l3_metrics"]["first_pass_rate"]
        fresh["last_metrics"] = meta["metrics"]
        fresh["last_memory"] = meta["mem_summary"]
        if fresh["runs_completed"] >= int(fresh.get("max_runs") or DEFAULT_MAX_RUNS):
            fresh["enabled"] = False

    return _update_meta_state(spath, _updater)


def _resolve_l3_reason(cfg: dict, force: bool, l3_metrics: dict) -> str:
    explicit = str(cfg.get("reason") or "").strip()
    if explicit:
        return explicit
    return "manual_force" if force else l3_metrics["trigger_reason"]


def run_trajectory_audit(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Batch-driven L3 Trajectory Miner (every N=10 user missions or first_pass_rate < 70%)."""
    cfg = opts if isinstance(opts, dict) else {}
    force = bool(cfg.get("force"))
    spath = store.root / META_STATE_FILE
    state = _read_state(spath)
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    l3_metrics = compute_l3_batch_metrics(
        store.root,
        state=state,
        batch_size=int(cfg.get("batch_size") or L3_BATCH_USER_MISSIONS),
        first_pass_threshold=float(cfg.get("first_pass_threshold") or L3_FIRST_PASS_RATE_THRESHOLD),
    )
    skip = _l3_gate_skip(state, l3_metrics, force)
    if skip is not None:
        return skip
    busy, rotated = _prepare_sentinel(store, client_factory)
    if busy is not None:
        return busy
    reason = _resolve_l3_reason(cfg, force, l3_metrics)
    metrics = compute_system_efficiency_metrics(store.root, now_ts=now_ts)
    mem_maint = run_memory_maintenance(root=store.root, now_ts=now_ts)
    mem_summary = get_memory_summary(root=store.root)
    audit_path = pathlib.Path(cfg["devd_audit_path"]) if cfg.get("devd_audit_path") else DEFAULT_DEVD_AUDIT_PATH
    devd_audit = summarize_devd_audit(audit_path)
    task_opts = {
        "auto": True,
        "model": str(cfg.get("model") or DEFAULT_L3_MODEL).strip().lower(),
        "fallback": False,
        "reuse": not rotated,
        "title": META_TITLE,
        "role": "meta_audit",
        "idle": "45m",
        "auto_release": True,
        "max_steers": 10,
        "prompt": _build_meta_prompt(
            store.root,
            int(state.get("runs_completed") or 0) + 1,
            reason=reason,
            metrics=metrics,
            memory_summary=mem_summary,
        ),
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message}
    updated = _record_l3_run(spath, now_ts, res, {"reason": reason, "l3_metrics": l3_metrics, "metrics": metrics, "mem_summary": mem_summary})
    return {
        "ok": True,
        "triggered": True,
        "skipped": False,
        "run": updated["runs_completed"],
        "trigger": reason,
        "task_id": res.get("task_id"),
        "account": res.get("account"),
        "model": res.get("model"),
        "reused": bool(res.get("reused")),
        "rotated": rotated,
        "metrics": metrics,
        "l3_metrics": l3_metrics,
        "devd_audit": devd_audit,
        "memory": mem_summary,
        "memory_maintenance": mem_maint,
    }


def trigger_epic_critic(store: TaskStore, epic: dict, regression: dict, opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    from task.epic_gate import trigger_epic_critic as _trigger

    return _trigger(store, epic, regression, opts=opts, client_factory=client_factory)


def cmd_meta_audit(
    store: TaskStore,
    force: bool = False,
    model: str = DEFAULT_L3_MODEL,
    reason: str = "",
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    return run_trajectory_audit(
        store,
        opts={"force": force, "model": model, "reason": reason},
        client_factory=client_factory,
    )
