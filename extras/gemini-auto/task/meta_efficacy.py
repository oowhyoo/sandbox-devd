"""L3 calibration helpers: rolling 24h budget, dedup queue enrichment, and post-merge efficacy delta."""

import json
import pathlib
import time
from typing import Optional

from task.blocker_routing import is_human_authority_blocker
from task.memory import extract_tokens, normalize_repo_path
from task.mission import DEFAULT_MISSIONS_FILE, SELF_INFRA_MIN_PRIORITY, _cmd_mission_add, read_missions, write_missions_compacted
from task.store import TaskError, _FileLock, utc_now_iso, write_json_atomic

L3_ROLLING_WINDOW_SEC = 86400
DEFAULT_MAX_BATCH_RUNS_24H = 0
DEFAULT_MAX_REACTIVE_RUNS_24H = 0
EFFICACY_VERIFY_DELAY_SEC = 7200
DEFAULT_SOAK_WINDOW_SEC = 7200
MAX_L3_EVIDENCE_ITEMS = 8
MAX_EFFICACY_RECORDS = 50
EFFICACY_IDLE_DEADBAND = 0.02
EFFICACY_ERR_DEADBAND = 0.005
FIRST_PASS_REGRESSION_DROP = 0.10
P0_MAX_ATTEMPTS = 2
MAX_SELF_INFRA_ENQUEUED_PER_2H = 2
SELF_INFRA_THROTTLE_WINDOW_SEC = 7200
_DISPATCHER_STATE_FILE = "dispatcher_state.json"
_SELF_INFRA_MISSION_PREFIXES = ("META-", "ARCH-", "NORN-", "POL-")
_SELF_INFRA_REPO_NAMES = frozenset({"gemini-auto", "sandbox-devd"})
_ACTIVE_P0_STATES = frozenset({"PENDING", "IN_PROGRESS", "VERIFY_PENDING"})
_OPEN_INFRA_STATES = frozenset({"PENDING", "IN_PROGRESS", "VERIFY_PENDING", "NEEDS_MERGE"})
_REPEATED_P0_SIGNALS = frozenset({"deadlock_exception", "dispatch_stalled", "needs_merge_integration_loop"})
P0_CONTROL_PLANE_SIGNALS = frozenset({
    "verify_pending_critic_deadlock",
    "deadlock_exception",
    "dispatch_stalled",
    "needs_merge_integration_loop",
    "patrol_exception",
    "bridge_ws_disconnected",
})


def is_p0_self_infra_mission(mission: object) -> bool:
    """Return True iff mission is a severity=P0 self-infra mission."""
    return isinstance(mission, dict) and str(mission.get("severity") or "").strip().upper() == "P0" and is_self_infra_mission(mission)


def apply_p0_failure_circuit_breaker(mission: dict, reason: str = "", now_iso: str = "") -> Optional[str]:
    """Enforce 2-failure circuit breaker for P0 self-infra missions (attempts>=2 or p0_failures>=2 -> PARKED_NEEDS_DECISION)."""
    if not is_p0_self_infra_mission(mission):
        return None
    failures = int(mission.get("p0_failures") or 0) + 1
    mission["p0_failures"] = failures
    attempts = int(mission.get("attempts") or 0)
    if attempts >= P0_MAX_ATTEMPTS or failures >= P0_MAX_ATTEMPTS:
        mission.update({
            "status": "PARKED_NEEDS_DECISION",
            "last_halt_reason": "p0_circuit_breaker_tripped",
            "needs_verification": False,
            "parked_at": now_iso or utc_now_iso(),
        })
        if reason:
            mission["p0_last_failure_reason"] = str(reason)
        return "PARKED_NEEDS_DECISION"
    mission["status"] = "PENDING"
    mission["needs_verification"] = False
    mission.pop("last_halt_reason", None)
    mission.pop("critic_exhausted", None)
    return "PENDING"


def has_ready_p0_mission(root: pathlib.Path) -> bool:
    """Return True iff missions.json has a PENDING P0 self-infra mission below the circuit-breaker cap."""
    doc = read_missions(pathlib.Path(root) / DEFAULT_MISSIONS_FILE)
    for m in (doc.get("missions") or []) if isinstance(doc, dict) else ():
        if is_p0_self_infra_mission(m) and str(m.get("status") or "").upper() == "PENDING":
            if int(m.get("attempts") or 0) < P0_MAX_ATTEMPTS and int(m.get("p0_failures") or 0) < P0_MAX_ATTEMPTS:
                return True
    return False


def _extract_p0_signal_fields(signal_or_finding: object) -> tuple:
    if isinstance(signal_or_finding, str):
        return signal_or_finding.strip().lower(), None, None, ""
    if not isinstance(signal_or_finding, dict):
        return "", None, None, ""
    sig = str(
        signal_or_finding.get("p0_signal")
        or signal_or_finding.get("signal")
        or signal_or_finding.get("trigger")
        or ""
    ).strip().lower()
    raw_cnt = signal_or_finding.get("repeat_count", signal_or_finding.get("count"))
    cnt = int(raw_cnt) if isinstance(raw_cnt, (int, float)) and not isinstance(raw_cnt, bool) else None
    pers = signal_or_finding.get("persistent")
    reason = str(signal_or_finding.get("reason") or signal_or_finding.get("halt_reason") or "").strip()
    return sig, cnt, pers, reason


def is_p0_control_plane_signal(signal_or_finding: object) -> bool:
    """Return True iff signal_or_finding matches the deterministic P0 control-plane whitelist."""
    sig, cnt, pers, reason = _extract_p0_signal_fields(signal_or_finding)
    if sig not in P0_CONTROL_PLANE_SIGNALS:
        return False
    if sig == "needs_merge_integration_loop" and reason and is_human_authority_blocker(reason):
        return False
    if sig in _REPEATED_P0_SIGNALS and (cnt is None or cnt < 2):
        return False
    if sig == "bridge_ws_disconnected":
        if pers is False:
            return False
        if pers is not True and (cnt is None or cnt < 2):
            return False
    return True


def is_self_infra_mission(mission: object) -> bool:
    """Return True iff mission targets Norn/self-infra (by ID prefix or repo path)."""
    if not isinstance(mission, dict):
        return False
    mid = str(mission.get("id") or "").strip().upper()
    if mid.startswith(_SELF_INFRA_MISSION_PREFIXES):
        return True
    repo = normalize_repo_path(mission.get("repo") or "")
    if not repo:
        return False
    parts = {p.lower() for p in pathlib.PurePosixPath(repo).parts if p}
    return bool(parts & _SELF_INFRA_REPO_NAMES)


def prune_window_timestamps(raw: object, now_ts: float, window_sec: int = L3_ROLLING_WINDOW_SEC) -> list:
    cutoff = float(now_ts) - max(1, int(window_sec))
    out = []
    for item in raw if isinstance(raw, list) else []:
        try:
            ts = float(item)
        except (TypeError, ValueError):
            continue
        if ts >= cutoff:
            out.append(int(ts))
    return out[-200:]


def _budget_keys(run_kind: str) -> tuple:
    if str(run_kind or "").strip().lower() == "reactive":
        return "reactive_run_timestamps", "max_reactive_runs_24h", DEFAULT_MAX_REACTIVE_RUNS_24H, "reactive_24h_budget_exhausted"
    return "batch_run_timestamps", "max_batch_runs_24h", DEFAULT_MAX_BATCH_RUNS_24H, "rolling_24h_budget_exhausted"


def check_rolling_budget(state: dict, run_kind: str, now_ts: float) -> tuple:
    ts_key, max_key, default_max, reason = _budget_keys(run_kind)
    recent = prune_window_timestamps(state.get(ts_key), now_ts, L3_ROLLING_WINDOW_SEC)
    raw_limit = state.get(max_key)
    limit = int(default_max if raw_limit is None else raw_limit)
    if limit <= 0:
        return True, {"runs_24h": len(recent), "max_runs_24h": 0}
    if len(recent) >= limit:
        return False, {
            "ok": True,
            "triggered": False,
            "skipped": True,
            "reason": reason,
            "run_kind": "reactive" if ts_key.startswith("reactive") else "batch",
            "runs_24h": len(recent),
            "max_runs_24h": limit,
            "window_sec": L3_ROLLING_WINDOW_SEC,
        }
    return True, {"runs_24h": len(recent), "max_runs_24h": limit}


def record_rolling_run(fresh: dict, run_kind: str, now_ts: float) -> None:
    ts_key, _, _, _ = _budget_keys(run_kind)
    recent = prune_window_timestamps(fresh.get(ts_key), now_ts, L3_ROLLING_WINDOW_SEC)
    recent.append(int(now_ts))
    fresh[ts_key] = recent
    other_key = "batch_run_timestamps" if ts_key == "reactive_run_timestamps" else "reactive_run_timestamps"
    fresh[other_key] = prune_window_timestamps(fresh.get(other_key), now_ts, L3_ROLLING_WINDOW_SEC)


def _score_pending_infra_candidate(card: dict, finding_repo: str, finding_tokens: set) -> tuple:
    cid = str(card.get("id") or "").strip()
    card_repo = normalize_repo_path(card.get("repo") or "")
    repo_hit = 0
    if finding_repo and card_repo:
        if finding_repo == card_repo:
            repo_hit = 3
        elif finding_repo.startswith(card_repo + "/") or card_repo.startswith(finding_repo + "/"):
            repo_hit = 2
    card_blob = " ".join([
        cid,
        str(card.get("title") or ""),
        str(card.get("objective") or ""),
        str(card.get("done_criteria") or ""),
    ])
    card_tokens = extract_tokens(card_blob, card.get("tags") if isinstance(card.get("tags"), list) else None)
    token_hits = len(finding_tokens & card_tokens)
    score = repo_hit + (2 * token_hits)
    return score, token_hits, repo_hit


def _iter_pending_infra_cards(missions: list) -> list:
    out = []
    for card in missions:
        if isinstance(card, dict) and str(card.get("status") or "").upper() == "PENDING":
            if is_self_infra_mission(card) and not is_p0_self_infra_mission(card):
                out.append((str(card.get("id") or "").strip(), card))
    return out


def _finding_tokens(finding: dict) -> set:
    blob = " ".join([
        str(finding.get("id") or ""),
        str(finding.get("title") or ""),
        str(finding.get("objective") or ""),
        str(finding.get("evidence") or finding.get("note") or ""),
    ])
    tags = finding.get("tags") if isinstance(finding.get("tags"), list) else None
    return extract_tokens(blob, tags)


def _find_best_pending_infra_card(missions: list, finding: dict) -> Optional[dict]:
    target_id = str(finding.get("target_id") or "").strip()
    finding_repo = normalize_repo_path(finding.get("repo") or "")
    tokens = _finding_tokens(finding)
    best_card = None
    best_key = (0, 0, 0, "")
    for cid, card in _iter_pending_infra_cards(missions):
        if target_id and cid == target_id:
            return card
        score, token_hits, repo_hit = _score_pending_infra_candidate(card, finding_repo, tokens)
        if score > 0 and (score, token_hits, repo_hit, cid) > best_key:
            best_key = (score, token_hits, repo_hit, cid)
            best_card = card
    return best_card


def _build_evidence_entry(finding: dict, now_iso: str) -> dict:
    raw = str(finding.get("evidence") or finding.get("note") or finding.get("objective") or finding.get("title") or "").strip()
    clean = " ".join(raw.split())
    if len(clean) > 240:
        clean = clean[:237].rstrip(" ,;:") + "..."
    entry = {"ts": now_iso, "note": clean}
    src = str(finding.get("id") or finding.get("source") or "").strip()
    if src:
        entry["source"] = src
    return entry


def _append_l3_evidence(card: dict, entry: dict) -> tuple:
    raw = card.get("l3_evidence")
    ev_list = list(raw) if isinstance(raw, list) else []
    existing = {str(e.get("note") or "") for e in ev_list if isinstance(e, dict)}
    deduped = entry["note"] in existing
    changed = bool(entry["note"]) and not deduped
    if changed:
        ev_list.append(entry)
        card["l3_evidence"] = ev_list[-MAX_L3_EVIDENCE_ITEMS:]
    return changed, deduped, len(card.get("l3_evidence") or ev_list)


def enrich_pending_infra_card(root: pathlib.Path, finding: dict, now_iso: str = "") -> dict:
    """Append concise l3_evidence onto the best matching PENDING infra card for dedup."""
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    ts_iso = now_iso or utc_now_iso()
    with _FileLock(mpath.with_name(".missions.lock")):
        doc = read_missions(mpath)
        best = _find_best_pending_infra_card(doc.get("missions") or [], finding) if doc else None
        if best is None:
            return {"ok": True, "action": "no_match", "capped": False, "enriched_mission_id": ""}
        entry = _build_evidence_entry(finding, ts_iso)
        changed, deduped, count = _append_l3_evidence(best, entry)
        if changed:
            write_missions_compacted(mpath, doc)
        return {
            "ok": True,
            "action": "enriched",
            "capped": False,
            "deduped": deduped,
            "enriched_mission_id": str(best.get("id") or ""),
            "l3_evidence_count": count,
            "note": entry["note"],
        }


def _default_soak_doc() -> dict:
    return {
        "active": False, "phase": "", "started_ts": 0, "until_ts": 0,
        "window_sec": 0, "aborted_by_p0": "", "aborted_at": "",
        "pending_restart": False, "restart_count": 0,
    }


def get_observation_soak(root: pathlib.Path, now_ts: Optional[float] = None) -> dict:
    from task.meta_audit import META_STATE_FILE, _read_state

    ts_now = time.time() if now_ts is None else float(now_ts)
    raw = _read_state(pathlib.Path(root) / META_STATE_FILE).get("observation_soak")
    doc = {**_default_soak_doc(), **(raw if isinstance(raw, dict) else {})}
    if doc["active"] and int(doc.get("until_ts") or 0) <= int(ts_now):
        doc["active"] = False
    return doc


def start_observation_soak(root: pathlib.Path, phase: str = "E1", window_sec: int = DEFAULT_SOAK_WINDOW_SEC, now_ts: Optional[float] = None) -> dict:
    from task.meta_audit import META_STATE_FILE, _update_meta_state

    ts_now = int(time.time() if now_ts is None else float(now_ts))
    win = max(60, int(window_sec or DEFAULT_SOAK_WINDOW_SEC))

    def _updater(fresh: dict) -> None:
        prev = fresh.get("observation_soak") if isinstance(fresh.get("observation_soak"), dict) else {}
        fresh["observation_soak"] = {
            **_default_soak_doc(),
            "active": True, "phase": str(phase or "E1").strip().upper(),
            "started_ts": ts_now, "until_ts": ts_now + win, "window_sec": win,
            "restart_count": int(prev.get("restart_count") or 0),
        }

    updated = _update_meta_state(pathlib.Path(root) / META_STATE_FILE, _updater)
    return dict(updated["observation_soak"])


def abort_observation_soak_for_p0(root: pathlib.Path, p0_mission_id: str, signal: str = "", now_ts: Optional[float] = None) -> dict:
    from task.meta_audit import META_STATE_FILE, _update_meta_state

    ts_now = int(time.time() if now_ts is None else float(now_ts))
    outcome = {"aborted": False, "phase": "", "window_sec": 0, "p0_mission_id": str(p0_mission_id or "")}

    def _updater(fresh: dict) -> None:
        raw = fresh.get("observation_soak")
        if not isinstance(raw, dict) or not raw.get("active") or int(raw.get("until_ts") or 0) <= ts_now:
            return
        raw.update({
            "active": False, "pending_restart": True,
            "aborted_by_p0": str(p0_mission_id or ""),
            "aborted_signal": str(signal or ""),
            "aborted_ts": ts_now, "aborted_at": utc_now_iso(),
        })
        outcome.update({"aborted": True, "phase": str(raw.get("phase") or ""), "window_sec": int(raw.get("window_sec") or 0)})

    _update_meta_state(pathlib.Path(root) / META_STATE_FILE, _updater)
    return outcome


def restart_observation_soak_after_p0_merge(root: pathlib.Path, p0_mission_id: str, now_ts: Optional[float] = None) -> dict:
    from task.meta_audit import META_STATE_FILE, _update_meta_state

    ts_now = int(time.time() if now_ts is None else float(now_ts))
    outcome = {"restarted": False, "phase": "", "until_ts": 0, "restart_count": 0}

    def _updater(fresh: dict) -> None:
        raw = fresh.get("observation_soak")
        if not isinstance(raw, dict) or not raw.get("pending_restart"):
            return
        aborted_by = str(raw.get("aborted_by_p0") or "").strip()
        if aborted_by and p0_mission_id and aborted_by != str(p0_mission_id).strip():
            return
        win = max(60, int(raw.get("window_sec") or DEFAULT_SOAK_WINDOW_SEC))
        restarts = int(raw.get("restart_count") or 0) + 1
        raw.update({
            "active": True, "started_ts": ts_now, "until_ts": ts_now + win,
            "window_sec": win, "pending_restart": False, "aborted_by_p0": "",
            "last_p0_merged_id": str(p0_mission_id or ""), "restart_count": restarts,
            "restarted_at": utc_now_iso(),
        })
        outcome.update({"restarted": True, "phase": str(raw.get("phase") or ""), "until_ts": ts_now + win, "restart_count": restarts})

    _update_meta_state(pathlib.Path(root) / META_STATE_FILE, _updater)
    return outcome


def _enrich_active_p0_card(root: pathlib.Path, finding: dict, now_iso: str) -> Optional[dict]:
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    ts_iso = now_iso or utc_now_iso()
    with _FileLock(mpath.with_name(".missions.lock")):
        doc = read_missions(mpath)
        missions = doc.get("missions") if isinstance(doc, dict) else None
        active = next(
            (m for m in (missions or []) if is_p0_self_infra_mission(m) and str(m.get("status") or "").upper() in _ACTIVE_P0_STATES),
            None,
        )
        if active is None:
            return None
        entry = _build_evidence_entry(finding, ts_iso)
        changed, deduped, count = _append_l3_evidence(active, entry)
        if changed:
            write_missions_compacted(mpath, doc)
        return {
            "ok": True, "action": "enriched", "capped": False, "single_flight": True,
            "deduped": deduped, "enriched_mission_id": str(active.get("id") or ""),
            "l3_evidence_count": count, "note": entry["note"],
        }


def _normalize_p0_card_opts(card_opts: dict) -> tuple:
    opts = dict(card_opts)
    req_p0 = str(opts.get("severity") or "").strip().upper() == "P0"
    whitelisted = is_p0_control_plane_signal(opts)
    if req_p0 and not whitelisted:
        opts["severity"] = ""
        opts["priority"] = max(SELF_INFRA_MIN_PRIORITY, int(opts.get("priority") or SELF_INFRA_MIN_PRIORITY))
        return opts, False
    if whitelisted:
        if str(opts.get("run_at") or "").strip():
            raise TaskError("ERR_P0_RUN_AT_FORBIDDEN", "P0 mission cannot have a run_at delay", 2)
        opts["severity"] = "P0"
        opts["priority"] = 1
        opts.setdefault("max_attempts", P0_MAX_ATTEMPTS)
        opts.pop("run_at", None)
        return opts, True
    return opts, False


def _recent_self_infra_enqueues(root: pathlib.Path, ts_now: float) -> list:
    from task.meta_audit import META_STATE_FILE, _read_state

    raw = _read_state(pathlib.Path(root) / META_STATE_FILE).get("self_infra_enqueue_timestamps")
    return prune_window_timestamps(raw, ts_now, SELF_INFRA_THROTTLE_WINDOW_SEC)


def _record_self_infra_enqueue(root: pathlib.Path, ts_now: float) -> list:
    from task.meta_audit import META_STATE_FILE, _update_meta_state

    def _updater(fresh: dict) -> None:
        recent = prune_window_timestamps(fresh.get("self_infra_enqueue_timestamps"), ts_now, SELF_INFRA_THROTTLE_WINDOW_SEC)
        recent.append(int(ts_now))
        fresh["self_infra_enqueue_timestamps"] = recent

    updated = _update_meta_state(pathlib.Path(root) / META_STATE_FILE, _updater)
    return list(updated.get("self_infra_enqueue_timestamps") or [])


def _iter_open_infra_cards(missions: list) -> list:
    out = []
    for card in missions:
        if not isinstance(card, dict) or str(card.get("status") or "").upper() not in _OPEN_INFRA_STATES:
            continue
        if is_self_infra_mission(card) and not is_p0_self_infra_mission(card):
            out.append((str(card.get("id") or "").strip(), card))
    return out


def _find_best_open_infra_card(missions: list, finding: dict) -> Optional[dict]:
    target_id = str(finding.get("target_id") or "").strip()
    finding_repo = normalize_repo_path(finding.get("repo") or "")
    tokens = _finding_tokens(finding)
    best_card = None
    best_key = (-1, -1, -1, -1, "")
    for cid, card in _iter_open_infra_cards(missions):
        if target_id and cid == target_id:
            return card
        score, token_hits, repo_hit = _score_pending_infra_candidate(card, finding_repo, tokens)
        key = (1 if cid.upper().startswith("NORN-") else 0, score, token_hits, repo_hit, cid)
        if key > best_key:
            best_key = key
            best_card = card
    return best_card


def _enrich_open_infra_on_throttle(root: pathlib.Path, finding: dict, now_iso: str, recent_count: int) -> dict:
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    ts_iso = now_iso or utc_now_iso()
    base = {
        "ok": True,
        "capped": True,
        "throttled": True,
        "reason": "self_infra_2h_throttle",
        "enqueued_in_2h": recent_count,
        "max_per_2h": MAX_SELF_INFRA_ENQUEUED_PER_2H,
    }
    with _FileLock(mpath.with_name(".missions.lock")):
        doc = read_missions(mpath)
        best = _find_best_open_infra_card(doc.get("missions") or [], finding) if doc else None
        if best is None:
            return {**base, "action": "throttled", "enriched": False, "enriched_mission_id": ""}
        entry = _build_evidence_entry(finding, ts_iso)
        changed, deduped, count = _append_l3_evidence(best, entry)
        if changed:
            write_missions_compacted(mpath, doc)
        return {
            **base,
            "action": "enriched",
            "enriched": True,
            "deduped": deduped,
            "enriched_mission_id": str(best.get("id") or ""),
            "l3_evidence_count": count,
            "note": entry["note"],
        }


def _enqueue_p0_finding(root: pathlib.Path, opts: dict, now_iso: str, now_ts: Optional[float], dispatch_fn) -> dict:
    sf_hit = _enrich_active_p0_card(root, opts, now_iso=now_iso)
    if sf_hit is not None:
        return {**sf_hit, "enriched": True}
    sig = _extract_p0_signal_fields(opts)[0]
    soak_aborted = abort_observation_soak_for_p0(root, str(opts.get("id") or ""), signal=sig, now_ts=now_ts)
    res = _cmd_mission_add(pathlib.Path(root) / DEFAULT_MISSIONS_FILE, opts)
    out = {"ok": True, "action": "enqueued", "enriched": False, "capped": False, "id": res["id"], "mission": res["mission"]}
    if soak_aborted.get("aborted"):
        out["soak_aborted"] = soak_aborted
    if callable(dispatch_fn):
        out["immediate_dispatch"] = dispatch_fn()
    return out


def enqueue_or_enrich_infra_finding(
    root: pathlib.Path,
    card_opts: dict,
    now_iso: str = "",
    now_ts: Optional[float] = None,
    dispatch_fn=None,
) -> dict:
    """Enrich matching infra card via dedup; enforce P0 fast-lane and 2h non-P0 self-infra throttle."""
    opts, is_p0 = _normalize_p0_card_opts(card_opts)
    if is_p0:
        return _enqueue_p0_finding(root, opts, now_iso, now_ts, dispatch_fn)
    enriched = enrich_pending_infra_card(root, opts, now_iso=now_iso)
    if enriched.get("action") == "enriched":
        return {**enriched, "enriched": True}
    ts_now = time.time() if now_ts is None else float(now_ts)
    recent = _recent_self_infra_enqueues(root, ts_now)
    if len(recent) >= MAX_SELF_INFRA_ENQUEUED_PER_2H:
        return _enrich_open_infra_on_throttle(root, opts, now_iso=now_iso, recent_count=len(recent))
    res = _cmd_mission_add(pathlib.Path(root) / DEFAULT_MISSIONS_FILE, opts)
    _record_self_infra_enqueue(root, ts_now)
    return {"ok": True, "action": "enqueued", "enriched": False, "capped": False, "id": res["id"], "mission": res["mission"]}


def _read_json_file(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _count_window_wakes(root: pathlib.Path, now_ts: float, window_sec: int) -> int:
    cutoff = float(now_ts) - max(1, int(window_sec))
    disp = _read_json_file(pathlib.Path(root) / _DISPATCHER_STATE_FILE)
    wakes = disp.get("last_wake_ts")
    count = 0
    if isinstance(wakes, dict):
        for val in wakes.values():
            try:
                if float(val) >= cutoff:
                    count += 1
            except (TypeError, ValueError):
                continue
    meta = _read_json_file(pathlib.Path(root) / "meta_audit_state.json")
    reactive_recent = prune_window_timestamps(meta.get("reactive_run_timestamps"), now_ts, window_sec)
    return count + len(reactive_recent)


def capture_friction_snapshot(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    devd_audit_path: Optional[pathlib.Path] = None,
    window_sec: int = EFFICACY_VERIFY_DELAY_SEC,
    norn_sids: Optional[set] = None,
) -> dict:
    from task.meta_audit import (
        DEFAULT_DEVD_AUDIT_PATH,
        compute_l3_batch_metrics,
        compute_system_efficiency_metrics,
        summarize_devd_audit,
    )
    from task.silent_friction import collect_known_norn_sids

    ts_now = time.time() if now_ts is None else float(now_ts)
    audit_path = pathlib.Path(devd_audit_path) if devd_audit_path else DEFAULT_DEVD_AUDIT_PATH
    scoped_sids = norn_sids if norn_sids is not None else (collect_known_norn_sids(pathlib.Path(root)) or None)
    audit = summarize_devd_audit(audit_path, norn_sids=scoped_sids)
    analyzed = int(audit.get("records_analyzed") or 0)
    err_cnt = int(audit.get("error_records") if audit.get("error_records") is not None else audit.get("nonzero_exits") or 0)
    err_rate = round(err_cnt / analyzed, 4) if analyzed > 0 else 0.0
    eff = compute_system_efficiency_metrics(pathlib.Path(root), now_ts=ts_now, window_sec=window_sec)
    l3 = compute_l3_batch_metrics(pathlib.Path(root))
    wakes = _count_window_wakes(pathlib.Path(root), ts_now, window_sec)
    return {
        "ts": int(ts_now),
        "captured_at": utc_now_iso(),
        "window_sec": int(window_sec),
        "devd_error_rate": err_rate,
        "devd_records_analyzed": analyzed,
        "devd_policy_denies": int(audit.get("policy_denies") or 0),
        "devd_nonzero_exits": int(audit.get("nonzero_exits") or 0),
        "devd_external_nonzero_exits": int(audit.get("external_nonzero_exits") or 0),
        "devd_spool_poll_404_count": int(audit.get("spool_poll_404_count") or 0),
        "wake_count": wakes,
        "demand_idle_ratio": float(eff.get("demand_idle_ratio") or 0.0),
        "first_pass_rate": float(l3.get("first_pass_rate", 1.0)),
        "evaluated_missions": int(l3.get("evaluated_missions") or 0),
    }


def record_pre_merge_baseline(
    root: pathlib.Path,
    mission_id: str,
    integrated_sha: str = "",
    opts: Optional[dict] = None,
) -> dict:
    from task.meta_audit import META_STATE_FILE, _update_meta_state

    cfg = opts if isinstance(opts, dict) else {}
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    pre = cfg.get("pre_merge") if isinstance(cfg.get("pre_merge"), dict) else capture_friction_snapshot(
        root, now_ts=now_ts, devd_audit_path=cfg.get("devd_audit_path"),
    )
    record = {
        "mission_id": str(mission_id or "").strip(),
        "integrated_sha": str(integrated_sha or "").strip(),
        "merged_ts": int(now_ts),
        "merged_at": utc_now_iso(),
        "verify_after_ts": int(now_ts) + int(cfg.get("delay_sec") or EFFICACY_VERIFY_DELAY_SEC),
        "pre_merge": pre,
        "post_merge": None,
        "delta": None,
        "verdict": "PENDING",
    }

    def _updater(fresh: dict) -> None:
        items = fresh.get("efficacy_records")
        items = list(items) if isinstance(items, list) else []
        items.append(record)
        fresh["efficacy_records"] = items[-MAX_EFFICACY_RECORDS:]

    _update_meta_state(pathlib.Path(root) / META_STATE_FILE, _updater)
    return record


def _check_first_pass_regression(pre: dict, post: dict) -> tuple:
    if pre.get("first_pass_rate") is None or post.get("first_pass_rate") is None:
        return {"regression_suspected": False}, False
    drop = round(float(pre["first_pass_rate"]) - float(post["first_pass_rate"]), 4)
    suspected = drop >= FIRST_PASS_REGRESSION_DROP
    return {"first_pass_rate_delta": round(-drop, 4), "regression_suspected": suspected}, suspected


def _score_friction_verdict(d_err: float, d_wake: int, d_idle: float) -> str:
    eff_err = 0.0 if abs(d_err) <= EFFICACY_ERR_DEADBAND else d_err
    eff_idle = 0.0 if abs(d_idle) <= EFFICACY_IDLE_DEADBAND else d_idle
    deltas = (eff_err, d_wake, eff_idle)
    improved = sum(1 for v in deltas if v < 0)
    regressed = sum(1 for v in deltas if v > 0)
    if improved > regressed:
        return "IMPROVED"
    return "REGRESSED" if regressed > improved else "NEUTRAL"


def _compute_efficacy_delta(pre: dict, post: dict) -> tuple:
    d_err = round(float(post.get("devd_error_rate") or 0.0) - float(pre.get("devd_error_rate") or 0.0), 4)
    d_wake = int(post.get("wake_count") or 0) - int(pre.get("wake_count") or 0)
    d_idle = round(float(post.get("demand_idle_ratio") or 0.0) - float(pre.get("demand_idle_ratio") or 0.0), 4)
    verdict = _score_friction_verdict(d_err, d_wake, d_idle)
    fpr_fields, suspected = _check_first_pass_regression(pre, post)
    out = {"devd_error_rate_delta": d_err, "wake_count_delta": d_wake, "demand_idle_ratio_delta": d_idle, **fpr_fields}
    return out, ("REGRESSED" if suspected else verdict)


def _is_efficacy_due(rec: object, ts_now: float) -> bool:
    return isinstance(rec, dict) and rec.get("verdict") == "PENDING" and ts_now >= float(rec.get("verify_after_ts") or 0)


def _apply_efficacy_eval(fresh: dict, ts_now: float, post: dict, evaluated: list) -> None:
    items = fresh.get("efficacy_records")
    if not isinstance(items, list):
        return
    now_iso = utc_now_iso()
    for rec in items:
        if not _is_efficacy_due(rec, ts_now):
            continue
        delta, verdict = _compute_efficacy_delta(rec.get("pre_merge") or {}, post)
        suspected = bool(delta.get("regression_suspected"))
        rec.update({
            "post_merge": post, "delta": delta, "verdict": verdict,
            "regression_suspected": suspected, "rollback_candidate": suspected,
            "evaluated_ts": int(ts_now), "evaluated_at": now_iso,
        })
        evaluated.append(dict(rec))


def _extract_rollback_candidates(all_recs: list) -> list:
    return [
        {"mission_id": str(r.get("mission_id") or ""), "integrated_sha": str(r.get("integrated_sha") or ""), "first_pass_rate_delta": (r.get("delta") or {}).get("first_pass_rate_delta")}
        for r in all_recs if r.get("regression_suspected")
    ]


def _summarize_efficacy_records(records: object, evaluated: list, retired_playbooks: Optional[list] = None) -> dict:
    all_recs = [r for r in (records if isinstance(records, list) else []) if isinstance(r, dict)]
    rollbacks = _extract_rollback_candidates(all_recs)
    counts = {"PENDING": 0, "IMPROVED": 0, "REGRESSED": 0}
    for r in all_recs:
        v = str(r.get("verdict") or "")
        if v in counts:
            counts[v] += 1
    return {
        "evaluated": evaluated, "pending_count": counts["PENDING"], "improved_count": counts["IMPROVED"],
        "regressed_count": counts["REGRESSED"], "regression_suspected_count": len(rollbacks),
        "rollback_candidates": rollbacks, "retired_playbooks": list(retired_playbooks or []),
    }


def evaluate_post_merge_efficacy(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    devd_audit_path: Optional[pathlib.Path] = None,
) -> dict:
    from task.memory import retire_regressive_playbooks
    from task.meta_audit import META_STATE_FILE, _read_state, _update_meta_state

    ts_now = time.time() if now_ts is None else float(now_ts)
    spath = pathlib.Path(root) / META_STATE_FILE
    state = _read_state(spath)
    records = state.get("efficacy_records")
    if not isinstance(records, list) or not records:
        return _summarize_efficacy_records([], [])
    if not any(_is_efficacy_due(r, ts_now) for r in records):
        return _summarize_efficacy_records(records, [])
    post = capture_friction_snapshot(root, now_ts=ts_now, devd_audit_path=devd_audit_path)
    evaluated = []
    updated = _update_meta_state(spath, lambda fresh: _apply_efficacy_eval(fresh, ts_now, post, evaluated))
    retired = []
    for rec in evaluated:
        if not rec.get("regression_suspected"):
            continue
        pre_fpr = float((rec.get("pre_merge") or {}).get("first_pass_rate", 1.0))
        res = retire_regressive_playbooks(
            root=root, pre_first_pass_rate=pre_fpr, post_first_pass_rate=float(post.get("first_pass_rate", 1.0)),
            since_ts=rec.get("merged_ts"), drop_threshold=FIRST_PASS_REGRESSION_DROP,
        )
        retired.extend(res.get("retired_ids") or [])
    return _summarize_efficacy_records(updated.get("efficacy_records"), evaluated, retired_playbooks=sorted(set(retired)))


def build_failure_digest(mission: dict, reason: str, status: str = "") -> str:
    """Build a concise single-line failure digest when a mission exhausts max_attempts."""
    mid = str(mission.get("id") or "M?").strip()
    attempts = int(mission.get("attempts") or 0)
    max_att = max(1, int(mission.get("max_attempts") or 3))
    parts = [f"{mid} exhausted {attempts}/{max_att} attempts (reason={reason or status or 'unknown'}"]
    if status:
        parts.append(f"last_status={status}")
    task_id = str(mission.get("last_task_id") or "").strip()
    if task_id:
        parts.append(f"task={task_id}")
    digest = ", ".join(parts) + ")"
    notes = " ".join(str(mission.get("notes") or "").split())
    if notes:
        digest = f"{digest} | notes: {notes[:140]}"
    return digest


def _park_exhausted_mission(mission: dict, status: str, reason: str, now_iso: str) -> tuple:
    digest = build_failure_digest(mission, reason=reason, status=status)
    mission.update({
        "status": "PARKED_NEEDS_DECISION", "last_halt_reason": reason,
        "parked_reason": reason, "parked_at": now_iso or utc_now_iso(), "failure_digest": digest,
    })
    return "PARKED_NEEDS_DECISION", reason


def resolve_non_running_mission_status(mission: dict, status: str, halt_reason: str, now_iso: str = "") -> tuple:
    """Resolve next mission status when its worker lease is no longer running."""
    from task.blocker_routing import is_routine_auto_mission
    from task.integrator import apply_routine_auto_drop

    p0_next = apply_p0_failure_circuit_breaker(mission, reason=halt_reason or status, now_iso=now_iso)
    if p0_next is not None:
        return p0_next, mission.get("last_halt_reason")
    is_halted = status == "HALTED"
    exhausted = int(mission.get("attempts") or 0) >= max(1, int(mission.get("max_attempts") or 3))
    reason = halt_reason if is_halted else f"max_attempts_exhausted:{status}"
    if (is_halted or exhausted) and is_routine_auto_mission(mission):
        apply_routine_auto_drop(mission, reason=reason, now_iso=now_iso)
        return "AUTO_DROPPED", reason
    if exhausted:
        return _park_exhausted_mission(mission, status, reason, now_iso)
    mission["status"] = "HALTED" if is_halted else "PENDING"
    if is_halted:
        mission["last_halt_reason"] = halt_reason
        return "HALTED", halt_reason
    mission.pop("last_halt_reason", None)
    return "PENDING", None
