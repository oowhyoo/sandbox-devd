import json
import pathlib
import time
from typing import Callable, Optional

from account_ctx import AccountError, load_account, read_account_status
from swarm.lease_client import UnixLeaseClient
from task.approval_health import _coerce_priority, _norm_chat_key, _norm_url_key
from task.blocker_routing import all_repo_blocks_human_authority, is_human_authority_blocker
from task.critic import (
    AGENT_DOC_AUDIT_ITEMS, CRITIC_MAX_DISPATCHES, CRITIC_ROLE, CRITIC_TITLE, CRITIC_VERDICTS,
    build_critic_prompt, critic_dedup_key, detect_modified_agent_docs, is_critic_exhausted,
    select_critic_model, should_trigger_critic,
)
from task.memory import get_memory_summary, run_memory_maintenance
from task.meta_efficacy import (
    DEFAULT_MAX_BATCH_RUNS_24H, DEFAULT_MAX_REACTIVE_RUNS_24H, EFFICACY_VERIFY_DELAY_SEC,
    L3_ROLLING_WINDOW_SEC, P0_CONTROL_PLANE_SIGNALS, capture_friction_snapshot, check_rolling_budget,
    enrich_pending_infra_card, enqueue_or_enrich_infra_finding, evaluate_post_merge_efficacy,
    is_p0_control_plane_signal, is_self_infra_mission, prune_window_timestamps,
    record_pre_merge_baseline, record_rolling_run,
)
from task.mission import (
    DEFAULT_MISSIONS_ARCHIVE_FILE, DEFAULT_MISSIONS_FILE, iter_archived_missions, read_done_ids, read_missions,
)
from task.protocols import CRITIC_AXES, build_critic_two_axis_rubric, evaluate_critic_verdict
from task.dag_kernel import derive_lock_key, mission_from_dict
from task.sentinel import (
    MINI_OBSERVER_INTERVAL_SEC, MINI_OBSERVER_ROLE, MINI_OBSERVER_TITLE, MINI_OBSERVER_VERDICTS,
    _row_running_count, build_mini_observer_prompt, count_all_done_missions, evaluate_l05_sentinel,
    is_mission_runnable_now, parse_mini_observer_verdict, poll_mini_observer_and_escalate,
    should_trigger_mini_observer, trigger_mini_observer,
)
from task.service import cmd_new, cmd_read, cmd_rm
from task.silent_friction import (
    DEFAULT_DEVD_AUDIT_PATH, DONE_SAMPLE_COUNT, DONE_SAMPLE_MAX_TURNS,
    build_silent_friction_state_snapshot, detect_sandbox_devd_gap, detect_silent_scope_drops,
    extract_opening_turn_signals, format_prompt_health_summary, format_silent_friction_summary,
    collect_known_norn_sids, load_devd_audit_records, sample_recent_done_tasks, summarize_devd_audit, summarize_prompt_health,
)
from task.store import (
    TaskError, TaskStore, _FileLock, find_active_task_by_role, parse_iso_ts, utc_now_iso, write_json_atomic,
)
from task.trace_bundle import write_raw_failure_trace_bundle

META_STATE_FILE = "meta_audit_state.json"
META_AUDIT_DIR_REL = "~/.local/share/gemini-auto/audits"
META_REPORT_REL = "~/.local/share/gemini-auto/audits/meta-system-audit.md"
_REACTIVE_BACKOFF_SCHEDULE = (900, 3600, 14400)
META_TITLE = "GTask L3 Trajectory Miner"
DEFAULT_MIN_INTERVAL_SEC = 1500
DEFAULT_REACTIVE_COOLDOWN_SEC = 900
DEFAULT_MAX_RUNS = 0
DEFAULT_MAX_TURNS = 6
DEFAULT_MAX_AGE_SEC = 10800
EFFICIENCY_WINDOW_SEC = 7200
MIN_HEALTHY_CONCURRENCY = 1.5
MAX_HEALTHY_IDLE_RATIO = 0.25
DEFAULT_L3_MODEL = "neon"
L3_BATCH_USER_MISSIONS = 10
L3_FIRST_PASS_RATE_THRESHOLD = 0.70
L3_MIN_EVALUATED_MISSIONS = 2
_RUNNING_STATES = ("RUNNING", "ACTIVE", "THINKING", "TOOL_RUNNING", "WAITING_APPROVAL")
_FLAGGED_TAB_STATES = frozenset({"WAITING_APPROVAL", "STALE_FLAG"})
_DEMAND_STATES = ("PENDING", "IN_PROGRESS", "VERIFY_PENDING")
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
        "max_batch_runs_24h": DEFAULT_MAX_BATCH_RUNS_24H,
        "max_reactive_runs_24h": DEFAULT_MAX_REACTIVE_RUNS_24H,
        "runs_completed": 0,
        "batch_run_timestamps": [],
        "reactive_run_timestamps": [],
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
        "sampled_done_task_ids": [],
        "sampled_scope_drop_mission_ids": [],
        "last_silent_friction": {},
        "efficacy_records": [],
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
    derived = derive_lock_key(mission_from_dict(mission))
    if derived:
        return derived
    mid = str(mission.get("id") or f"idx:{idx}").strip()
    return f"mission:{mid}"


def _collect_done_ids(doc: dict, items: list) -> set:
    done_ids = set(read_done_ids(doc))
    for m in items:
        if isinstance(m, dict) and str(m.get("status") or "").upper() == "DONE" and m.get("id"):
            done_ids.add(str(m["id"]).strip())
    return done_ids


def _inspect_mission_demand(root: pathlib.Path, now_ts: Optional[float] = None) -> tuple:
    doc = read_missions(root / "missions.json")
    items = doc.get("missions") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return 0, 0, 0, 0
    done_ids = _collect_done_ids(doc, items)
    done, demand, repo_keys = 0, 0, set()
    for idx, m in enumerate(items):
        if not isinstance(m, dict):
            continue
        if str(m.get("status") or "").upper() == "DONE":
            done += 1
        elif is_mission_runnable_now(m, done_ids, now_ts=now_ts):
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
            "window_sec": window_sec, "samples": 0, "demand_samples": 0, "drained_samples": 0, "unknown_samples": 0,
            "avg_concurrency": 0.0, "demand_avg_concurrency": 0.0, "effective_min_concurrency": eff_min_conc,
            "distinct_runnable_repos": distinct_repos, "idle_ratio": 0.0, "demand_idle_ratio": 0.0,
            "drained_idle_ratio": 0.0, "runnable_demand": demand_cnt, "quiescent": quiescent,
            "turns_5h_total": 0, "done_missions": done_cnt, "total_missions": total_cnt, "efficiency_alert": False,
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
        "window_sec": window_sec, "samples": len(rows), "demand_samples": len(demand_counts),
        "drained_samples": drained_samples, "unknown_samples": unknown_samples, "avg_concurrency": avg_conc,
        "demand_avg_concurrency": demand_avg_conc, "effective_min_concurrency": eff_min_conc,
        "distinct_runnable_repos": distinct_repos, "idle_ratio": idle_ratio, "demand_idle_ratio": demand_idle_ratio,
        "drained_idle_ratio": drained_idle_ratio, "runnable_demand": demand_cnt, "quiescent": quiescent,
        "turns_5h_total": _sum_turns_5h(rows[-1]), "done_missions": done_cnt, "total_missions": total_cnt,
        "efficiency_alert": alert,
    }




def _is_dead_critic_retryable(spath: pathlib.Path, entry: dict, now_ts: Optional[float]) -> bool:
    tid = str(entry.get("task_id") or "").strip()
    if not tid or int(entry.get("dispatches") or 1) >= CRITIC_MAX_DISPATCHES:
        return False
    rec = TaskStore(spath.parent).get_task(tid) if (spath.parent / "tasks.json").exists() else None
    if rec is None or str(rec.get("status") or "").strip().upper() == "ACTIVE":
        return False
    ts_now = time.time() if now_ts is None else float(now_ts)
    return (ts_now - float(entry.get("ts") or 0)) >= 120


def _critic_dedup_hit(spath: pathlib.Path, dedup_key: str, force: bool, now_ts: Optional[float] = None, cooldown_sec: int = 0) -> Optional[dict]:
    if force:
        return None
    hist = _read_state(spath).get("critic_history")
    entry = hist.get(dedup_key) if isinstance(hist, dict) else None
    if not isinstance(entry, dict):
        return None
    if is_critic_exhausted(spath, entry):
        return {**entry, "exhausted": True}
    if not str(entry.get("task_id") or "").strip() or (cooldown_sec > 0 and now_ts is not None and (now_ts - float(entry.get("ts") or 0)) >= cooldown_sec):
        return None
    return None if _is_dead_critic_retryable(spath, entry, now_ts) else entry


def _record_critic_dispatch(spath: pathlib.Path, dedup_key: str, entry: dict) -> None:
    def _updater(fresh: dict) -> None:
        fresh["critic_runs"] = int(fresh.get("critic_runs") or 0) + 1
        hist = fresh.get("critic_history")
        hist = dict(hist) if isinstance(hist, dict) else {}
        prev = hist.get(dedup_key) if isinstance(hist.get(dedup_key), dict) else {}
        hist[dedup_key] = {**entry, "dispatches": int(prev.get("dispatches") or 0) + 1}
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
    dedup_key = critic_dedup_key(mission, reason)
    now_ts = int(time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"]))
    spath = store.root / META_STATE_FILE
    prior = _critic_dedup_hit(spath, dedup_key, bool(cfg.get("force")), now_ts=now_ts, cooldown_sec=int(cfg.get("cooldown_sec") or 0))
    if prior is not None:
        skip_reason = "critic_exhausted" if prior.get("exhausted") else "critic_already_dispatched"
        return {"ok": True, "triggered": False, "skipped": True, "reason": skip_reason, "exhausted": bool(prior.get("exhausted")), "mission_id": mid, "task_id": prior.get("task_id", "")}
    eff_model = str(cfg.get("model") or select_critic_model(mission)).strip().lower()
    acct = str(cfg.get("account") or "").strip()
    changed_files = cfg.get("changed_files")
    modified_docs = detect_modified_agent_docs(mission, changed_files=changed_files)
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
        "prompt": build_critic_prompt(mission, store.root, reason=reason, changed_files=modified_docs),
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message, "mission_id": mid}
    _record_critic_dispatch(spath, dedup_key, {"task_id": res.get("task_id", ""), "ts": now_ts, "reason": reason, "model": eff_model})
    return {
        "ok": True, "triggered": True, "skipped": False, "reason": reason, "mission_id": mid,
        "attempt": attempt, "task_id": res.get("task_id", ""), "account": res.get("account", acct),
        "model": eff_model, "role": CRITIC_ROLE, "verdicts": list(CRITIC_VERDICTS),
        "axes": list(CRITIC_AXES), "agent_doc_audit": bool(modified_docs), "modified_agent_docs": modified_docs,
    }


# devd audit summarization & silent-friction gap detection live in task.silent_friction (re-exported above).


def _classify_l3_mission(m: object) -> tuple:
    if not isinstance(m, dict):
        return False, "", False, False
    if is_self_infra_mission(m):
        return False, "", False, False
    status = str(m.get("status") or "").strip().upper()
    is_done = status == "DONE"
    tid = str(m.get("last_task_id") or "").strip() if is_done else ""
    is_eval = status in _TERMINAL_EVAL_STATES and not m.get("critic_skip")
    is_first_pass = is_eval and is_done and int(m.get("attempts") or 1) <= 1
    return is_done, tid, is_eval, is_first_pass


def _collect_l3_rows(records, by_id: dict, unnamed: list) -> None:
    for rec in records:
        if not isinstance(rec, dict):
            continue
        mid = str(rec.get("id") or "").strip()
        row = _classify_l3_mission(rec)
        if mid:
            by_id[mid] = row
        else:
            unnamed.append(row)


def _tally_l3_missions_streaming(root: pathlib.Path) -> tuple:
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    doc = read_missions(mpath) or {}
    by_id: dict = {}
    unnamed: list = []
    _collect_l3_rows(iter_archived_missions(mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE)), by_id, unnamed)
    _collect_l3_rows(doc.get("missions") or (), by_id, unnamed)
    rows = list(by_id.values()) + unnamed
    user_done = sum(int(r[0]) for r in rows)
    evaluated = sum(int(r[2]) for r in rows)
    first_pass_hits = sum(int(r[3]) for r in rows)
    recent_task_ids = [r[1] for r in reversed(rows) if r[1]][:10]
    return user_done, evaluated, first_pass_hits, recent_task_ids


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
    user_done, evaluated, first_pass_hits, recent_ids = _tally_l3_missions_streaming(root)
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


def _sentinel_past_max_age(rec: dict) -> bool:
    ts = parse_iso_ts(rec.get("created_at"))
    return ts is not None and (time.time() - ts) >= DEFAULT_MAX_AGE_SEC


def _sentinel_needs_rotation(rec: dict, turn_seq: int) -> bool:
    if turn_seq >= DEFAULT_MAX_TURNS:
        return True
    return _sentinel_past_max_age(rec)


def _read_sentinel_account_status(store: TaskStore, account: object) -> dict:
    acct = str(account or "").strip()
    if not acct:
        return {}
    try:
        return read_account_status(load_account(acct, root=store.root))
    except (AccountError, OSError, ValueError):
        return {}


def _sentinel_status_flagged(store: TaskStore, rec: dict) -> bool:
    target_key = _norm_url_key(rec.get("chat_url"))
    if not target_key:
        return False
    st_doc = _read_sentinel_account_status(store, rec.get("account"))
    if not isinstance(st_doc, dict) or not st_doc:
        return False
    hot = st_doc.get("sidebar_hot")
    if isinstance(hot, list):
        for item in hot:
            if isinstance(item, dict) and _coerce_priority(item.get("priority")) >= 2 and _norm_chat_key(item) == target_key:
                return True
    tabs = st_doc.get("tabs")
    if isinstance(tabs, list):
        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            if str(tab.get("state") or "").strip().upper() not in _FLAGGED_TAB_STATES:
                continue
            for field in ("chat_id", "url", "intended_url"):
                val = str(tab.get(field) or "").strip().lower() if field == "chat_id" else _norm_url_key(tab.get(field))
                if val and val == target_key:
                    return True
    return False


def _prepare_sentinel(store: TaskStore, client_factory: Callable) -> tuple:
    existing = _find_active_sentinel(store)
    if not existing:
        return None, False
    st, turns = _sentinel_status(store, existing, client_factory)
    if st in _RUNNING_STATES:
        return {"ok": True, "skipped": True, "reason": "sentinel_still_running", "task_id": existing["task_id"]}, False
    flagged = _sentinel_status_flagged(store, existing)
    if flagged and not _sentinel_past_max_age(existing):
        return {"ok": True, "skipped": True, "reason": "sentinel_still_running", "task_id": existing["task_id"]}, False
    if not flagged and not _sentinel_needs_rotation(existing, turns):
        return None, False
    try:
        cmd_rm(store, existing["task_id"], client_factory=client_factory)
    except TaskError:
        pass
    return None, True


def _build_meta_prompt_bundle(root: pathlib.Path, run_no: int, reason: str, bundle: dict) -> str:
    """Build Anti-Goodhart L3 Batch Trajectory Miner prompt (no P5-P15 auto-injection)."""
    m = bundle.get("metrics") or compute_system_efficiency_metrics(root)
    mem = bundle.get("memory_summary") or get_memory_summary(root=root)
    l3 = bundle.get("l3_metrics") or compute_l3_batch_metrics(root)
    sf = bundle.get("silent_friction") or sample_recent_done_tasks(root)
    ph = bundle.get("prompt_health") or summarize_prompt_health(root)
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
        f"inactive={mem['playbooks_inactive']} episodes={mem['episodes_total']}. "
        f"{format_silent_friction_summary(sf)} {format_prompt_health_summary(ph)}"
    )
    if bundle.get("p0_fast_lane"):
        metric_line += " P0_FAST_LANE_TRIGGER=true."
    p0_list = ", ".join(sorted(P0_CONTROL_PLANE_SIGNALS))
    return " ".join([
        f"You are the L3 Batch Trajectory Miner & System Auditor (Run #{run_no}, trigger={reason}). Audit systemic friction across workers, scheduling, and quota ROI—not individual PR reviews.",
        metric_line,
        "STAGE 1 (Read-Only Static State): First read `/home/ffmx_debian/.local/share/gemini-auto/snapshot.json`, `/home/ffmx_debian/.local/share/gemini-auto/meta_audit_state.json`, and `/home/ffmx_debian/.local/share/gemini-auto/audits/latest_raw_traces.json` via `~/.local/bin/devctl read_file` (fallback: `~/.local/bin/devctl -- gtask snapshot --json`) to inspect sandboxes, verbatim raw failure traces, idle/expiring quota, TURN_COMPLETED lease bloat, VERIFY_PENDING queues, and patrol/dispatcher health; never invent nonexistent CLI status flags or write temporary python helper scripts.",
        "STAGE 2 (Silent-Friction, DONE-Task Sampling & Drift Audit): (a) Mine ~/.local/share/devd/audit.jsonl (excluding record_kind == \"client_timing\") and sample 1-2 recent DONE tasks (first 3 turns) directly via atomic File-Spool for `gtask export` (write `{\"id\":\"l3-exp-<task_id>\",\"cwd\":\"/home/ffmx_debian\",\"argv\":[\"gtask\",\"export\",\"<task_id>\"]}` to `/home/ffmx_debian/.local/share/gemini-auto/spool/inbox/l3-exp-<task_id>.json` via `~/.local/bin/devctl write_file`, then read `/home/ffmx_debian/.local/share/gemini-auto/spool/outbox/l3-exp-<task_id>.json` via `~/.local/bin/devctl read_file`; never invoke `devctl -- gtask export` directly) to flag POLICY_DECISION_DENY, sandbox-vs-host telemetry gaps, cold-start path/warmup waste, and high-churn retries; (b) inspect `git log`, normalized quota ROI in quota_state.json, idle account headroom, and systemd vs. control-plane.md drift; (c) flag bloated/drifting SKILL.md or AGENTS.md (changelogs, --help caches, no-ops).",
        f"STAGE 3 (Autonomous Triage & Anti-Goodhart Output): Append concise bulleted findings (metric + evidence + fix) to {META_REPORT_REL}, propose minimal concise SKILL.md / bootstrap fixes for recurring warmup waste (no verbose instruction bloat), then self-triage each structural finding: (A) Auto-enqueue directly via `~/.local/bin/devctl -- gtask mission add` (priority >= 20 so user tasks P1-P19 always preempt; never P5-P15; ONLY whitelisted P0_CONTROL_PLANE_SIGNALS [{p0_list}] may use severity=P0 / P1 fast lane with no run_at and single-flight <=1) for internal codebase/engineering improvements that are worktree-reversible and objectively verifiable by tests + harnesscheck + L2 Critic, deduplicating or appending concise `l3_evidence` notes onto matching PENDING infra cards instead of duplicating work; (B) Escalate via RFC (`~/.local/share/gemini-auto/audits/rfc-*.md`, outside live git checkouts) ONLY when a change crosses trust/security boundaries (sudo/auth/devd/data deletion), product direction, or irreversible migrations.",
        "Zero-Deny Recovery & Guardrails: if POLICY_DECISION_DENY occurs, use atomic File-Spool (`~/.local/bin/devctl write_file /home/ffmx_debian/.local/share/gemini-auto/spool/inbox/<id>.json` + `~/.local/bin/devctl read_file /home/ffmx_debian/.local/share/gemini-auto/spool/outbox/<id>.json`); never touch live devd, restart containers, bypass hooks or CAPTCHA/login, or delete user data.",
    ])


def _build_meta_prompt(root: pathlib.Path, run_no: int, reason: str = "batch_l3", metrics: Optional[dict] = None, memory_summary: Optional[dict] = None) -> str:
    return _build_meta_prompt_bundle(root, run_no, reason, {"metrics": metrics, "memory_summary": memory_summary})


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


def _is_p0_reactive_trigger(trigger: str, state: dict, health_anomalies: Optional[list]) -> bool:
    sig = str(trigger or "").strip()
    for pfx in ("l05_sentinel:", "anomaly_", "supervised_"):
        if sig.startswith(pfx):
            sig = sig[len(pfx):]
            break
    same = str(state.get("last_reactive_trigger") or "") == trigger
    rep = (int(state.get("reactive_repeat_count") or 0) + 1) if same else 1
    pers = any(
        isinstance(a, dict) and str(a.get("kind") or "") == sig and a.get("persistent") is True
        for a in (health_anomalies or ())
    )
    return is_p0_control_plane_signal({"signal": sig, "repeat_count": rep, "persistent": pers or None})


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
    ok_budget, budget_info = check_rolling_budget(state, "reactive", now_ts)
    if not ok_budget:
        return {**budget_info, "trigger": trigger}
    cooldown = _compute_reactive_cooldown(state, trigger)
    last_ts = max(float(state.get("last_reactive_ts") or 0), float(state.get("last_run_ts") or 0))
    if (now_ts - last_ts) < cooldown:
        return {"skipped": True, "reason": "reactive_cooldown", "trigger": trigger, "cooldown_sec": cooldown}
    p0_fast_lane = _is_p0_reactive_trigger(trigger, state, health_anomalies)
    out = run_trajectory_audit(
        store,
        opts={"force": True, "model": DEFAULT_L3_MODEL, "reason": trigger, "run_kind": "reactive", "now_ts": now_ts, "p0_fast_lane": p0_fast_lane},
        client_factory=client_factory,
    )
    if out.get("ok") and not out.get("skipped"):
        def _mark_reactive(fresh: dict) -> None:
            same = str(fresh.get("last_reactive_trigger") or "") == trigger
            fresh["reactive_repeat_count"] = (int(fresh.get("reactive_repeat_count") or 0) + 1) if same else 1
            fresh["last_reactive_ts"] = int(now_ts)
            fresh["last_reactive_trigger"] = trigger

        _update_meta_state(spath, _mark_reactive)
    return out


def _l3_gate_skip(state: dict, l3_metrics: dict, force: bool, now_ts: float, run_kind: str = "batch") -> Optional[dict]:
    runs = int(state.get("runs_completed") or 0)
    if force:
        return None
    if not state.get("enabled"):
        return {"ok": True, "triggered": False, "skipped": True, "reason": "disabled", "runs_completed": runs}
    ok_budget, budget_info = check_rolling_budget(state, run_kind, now_ts)
    if not ok_budget:
        return {**budget_info, "runs_completed": runs}
    if not l3_metrics.get("due"):
        return {
            "ok": True,
            "triggered": False,
            "skipped": True,
            "reason": "batch_threshold_not_met",
            "runs_completed": runs,
            "batch_runs_24h": budget_info["runs_24h"],
            "max_batch_runs_24h": budget_info["max_runs_24h"],
            "l3_metrics": l3_metrics,
        }
    return None


def _merge_sampled_done_ids(existing: object, silent_friction: dict) -> list:
    out = [str(t).strip() for t in (existing or []) if str(t).strip()] if isinstance(existing, list) else []
    seen = set(out)
    for sample in silent_friction.get("samples") or []:
        tid = str(sample.get("task_id") or "").strip()
        if tid and sample.get("exported") and tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out[-50:]


def _record_l3_run(spath: pathlib.Path, now_ts: float, res: dict, meta: dict) -> dict:
    sf = meta.get("silent_friction") if isinstance(meta.get("silent_friction"), dict) else {}
    run_kind = str(meta.get("run_kind") or "batch")

    def _updater(fresh: dict) -> None:
        fresh["runs_completed"] = int(fresh.get("runs_completed") or 0) + 1
        fresh["last_run_ts"] = int(now_ts)
        fresh["last_run_at"] = utc_now_iso()
        fresh["last_task_id"] = res.get("task_id")
        fresh["last_reason"] = meta["reason"]
        if run_kind != "reactive":
            fresh["last_l3_user_done_count"] = meta["l3_metrics"]["user_done_count"]
        fresh["last_mini_observer_done_count"] = count_all_done_missions(spath.parent)
        fresh["last_first_pass_rate"] = meta["l3_metrics"]["first_pass_rate"]
        fresh["last_metrics"] = meta["metrics"]
        fresh["last_memory"] = meta["mem_summary"]
        fresh["sampled_done_task_ids"] = _merge_sampled_done_ids(fresh.get("sampled_done_task_ids"), sf)
        fresh["sampled_scope_drop_mission_ids"] = list(dict.fromkeys([
            *(fresh.get("sampled_scope_drop_mission_ids") or []),
            *(sf.get("silent_scope_drop_mission_ids") or []),
        ]))[-50:]
        fresh["last_silent_friction"] = build_silent_friction_state_snapshot(sf)
        record_rolling_run(fresh, run_kind, now_ts)

    return _update_meta_state(spath, _updater)


def _resolve_l3_reason(cfg: dict, force: bool, l3_metrics: dict) -> str:
    explicit = str(cfg.get("reason") or "").strip()
    if explicit:
        return explicit
    return "manual_force" if force else l3_metrics["trigger_reason"]


def _evaluate_l3_inputs(root: pathlib.Path, state: dict, cfg: dict) -> tuple:
    audit_path = pathlib.Path(cfg["devd_audit_path"]) if cfg.get("devd_audit_path") else DEFAULT_DEVD_AUDIT_PATH
    sample_opts = {
        "devd_audit_path": str(audit_path),
        "sample_size": int(cfg.get("done_sample_size") or DONE_SAMPLE_COUNT),
        "max_turns": int(cfg.get("done_sample_max_turns") or DONE_SAMPLE_MAX_TURNS),
        "exclude_task_ids": state.get("sampled_done_task_ids") or [],
        "exclude_mission_ids": state.get("sampled_scope_drop_mission_ids") or [],
        "include_already_sampled": bool(cfg.get("include_already_sampled")),
        "export_loader": cfg.get("export_loader"),
    }
    silent_friction = sample_recent_done_tasks(root, opts=sample_opts)
    l3_metrics = compute_l3_batch_metrics(
        root,
        state=state,
        batch_size=int(cfg.get("batch_size") or L3_BATCH_USER_MISSIONS),
        first_pass_threshold=float(cfg.get("first_pass_threshold") or L3_FIRST_PASS_RATE_THRESHOLD),
    )
    if not l3_metrics.get("due") and silent_friction.get("silent_friction_alert"):
        l3_metrics["due"] = True
        l3_metrics["trigger_reason"] = "silent_friction_detected"
    return audit_path, silent_friction, l3_metrics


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
    audit_path, silent_friction, l3_metrics = _evaluate_l3_inputs(store.root, state, cfg)
    run_kind = str(cfg.get("run_kind") or "batch").strip().lower()
    skip = _l3_gate_skip(state, l3_metrics, force, now_ts, run_kind=run_kind)
    if skip is not None:
        return skip
    busy, rotated = _prepare_sentinel(store, client_factory)
    if busy is not None:
        return busy
    reason = _resolve_l3_reason(cfg, force, l3_metrics)
    metrics = compute_system_efficiency_metrics(store.root, now_ts=now_ts)
    mem_maint = run_memory_maintenance(root=store.root, now_ts=now_ts)
    mem_summary = get_memory_summary(root=store.root)
    devd_audit = summarize_devd_audit(audit_path, norn_sids=collect_known_norn_sids(store.root) or None)
    efficacy = evaluate_post_merge_efficacy(store.root, now_ts=now_ts, devd_audit_path=audit_path)
    prompt_health = summarize_prompt_health(store.root)
    raw_traces = write_raw_failure_trace_bundle(store.root, devd_audit_path=audit_path)
    p0_fast_lane = bool(cfg.get("p0_fast_lane"))
    prompt_bundle = {
        "metrics": metrics, "memory_summary": mem_summary, "p0_fast_lane": p0_fast_lane,
        "l3_metrics": l3_metrics, "silent_friction": silent_friction, "prompt_health": prompt_health,
    }
    prompt = _build_meta_prompt_bundle(store.root, int(state.get("runs_completed") or 0) + 1, reason, prompt_bundle)
    if efficacy["evaluated"] or efficacy["pending_count"]:
        prompt += f" EFFICACY_2H: evaluated={len(efficacy['evaluated'])} improved={efficacy['improved_count']} regressed={efficacy['regressed_count']} pending={efficacy['pending_count']}."
    if efficacy.get("rollback_candidates"):
        cands = ",".join(f"{c['mission_id']}@{c['integrated_sha'][:8]}" for c in efficacy["rollback_candidates"][:5])
        prompt += f" ROLLBACK_CANDIDATES(regression_suspected): {cands} (prefer rollback/retirement over stacking compensating rules)."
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
        "prompt": prompt,
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message}
    run_meta = {"reason": reason, "run_kind": run_kind, "l3_metrics": l3_metrics, "metrics": metrics, "mem_summary": mem_summary, "silent_friction": silent_friction}
    updated = _record_l3_run(spath, now_ts, res, run_meta)
    return {
        "ok": True, "triggered": True, "skipped": False, "run": updated["runs_completed"], "run_kind": run_kind,
        "trigger": reason, "task_id": res.get("task_id"), "account": res.get("account"), "model": res.get("model"),
        "reused": bool(res.get("reused")), "rotated": rotated, "metrics": metrics, "l3_metrics": l3_metrics,
        "devd_audit": devd_audit, "silent_friction": silent_friction, "prompt_health": prompt_health,
        "efficacy": efficacy, "memory": mem_summary, "memory_maintenance": mem_maint, "raw_traces": raw_traces, "p0_fast_lane": p0_fast_lane,
    }


def trigger_epic_critic(store: TaskStore, epic: dict, regression: dict, opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    from task.epic_gate import trigger_epic_critic as _trigger

    return _trigger(store, epic, regression, opts=opts, client_factory=client_factory)


def cmd_meta_audit(store: TaskStore, force: bool = False, model: str = DEFAULT_L3_MODEL, reason: str = "", client_factory: Callable = UnixLeaseClient) -> dict:
    return run_trajectory_audit(store, opts={"force": force, "model": model, "reason": reason}, client_factory=client_factory)
