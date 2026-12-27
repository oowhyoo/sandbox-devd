"""L3 calibration helpers: rolling 24h budget, capped queue enrichment, and post-merge efficacy delta."""

import json
import pathlib
import time
from typing import Optional

from task.memory import extract_tokens, normalize_repo_path
from task.mission import DEFAULT_MISSIONS_FILE, _cmd_mission_add, _is_self_infra_card, read_missions, write_missions_compacted
from task.store import TaskError, _FileLock, utc_now_iso, write_json_atomic

L3_ROLLING_WINDOW_SEC = 86400
DEFAULT_MAX_BATCH_RUNS_24H = 0
DEFAULT_MAX_REACTIVE_RUNS_24H = 0
EFFICACY_VERIFY_DELAY_SEC = 7200
MAX_L3_EVIDENCE_ITEMS = 8
MAX_EFFICACY_RECORDS = 50
EFFICACY_IDLE_DEADBAND = 0.02
EFFICACY_ERR_DEADBAND = 0.005
_DISPATCHER_STATE_FILE = "dispatcher_state.json"
_SELF_INFRA_MISSION_PREFIXES = ("META-", "ARCH-", "NORN-", "POL-")
_SELF_INFRA_REPO_NAMES = frozenset({"gemini-auto", "sandbox-devd"})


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
            cid = str(card.get("id") or "").strip()
            if _is_self_infra_card(cid):
                out.append((cid, card))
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
    """Append concise l3_evidence onto the best matching PENDING infra card when capped."""
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    ts_iso = now_iso or utc_now_iso()
    with _FileLock(mpath.with_name(".missions.lock")):
        doc = read_missions(mpath)
        best = _find_best_pending_infra_card(doc.get("missions") or [], finding) if doc else None
        if best is None:
            return {"ok": True, "action": "deferred_cap_no_match", "capped": True, "enriched_mission_id": ""}
        entry = _build_evidence_entry(finding, ts_iso)
        changed, deduped, count = _append_l3_evidence(best, entry)
        if changed:
            write_missions_compacted(mpath, doc)
        return {
            "ok": True,
            "action": "enriched",
            "capped": True,
            "deduped": deduped,
            "enriched_mission_id": str(best.get("id") or ""),
            "l3_evidence_count": count,
            "note": entry["note"],
        }


def enqueue_or_enrich_infra_finding(root: pathlib.Path, card_opts: dict, now_iso: str = "") -> dict:
    """Try to enqueue an infra card; if blocked by <=20% self-infra cap, enrich matching PENDING card."""
    mpath = pathlib.Path(root) / DEFAULT_MISSIONS_FILE
    try:
        res = _cmd_mission_add(mpath, card_opts)
        return {"ok": True, "action": "enqueued", "capped": False, "id": res["id"], "mission": res["mission"]}
    except TaskError as exc:
        if exc.code != "ERR_ANTI_GOODHART_CAP":
            raise
        return enrich_pending_infra_card(root, card_opts, now_iso=now_iso)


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
) -> dict:
    from task.meta_audit import DEFAULT_DEVD_AUDIT_PATH, compute_system_efficiency_metrics, summarize_devd_audit

    ts_now = time.time() if now_ts is None else float(now_ts)
    audit_path = pathlib.Path(devd_audit_path) if devd_audit_path else DEFAULT_DEVD_AUDIT_PATH
    audit = summarize_devd_audit(audit_path)
    analyzed = int(audit.get("records_analyzed") or 0)
    err_cnt = int(audit.get("error_records") if audit.get("error_records") is not None else audit.get("nonzero_exits") or 0)
    err_rate = round(err_cnt / analyzed, 4) if analyzed > 0 else 0.0
    eff = compute_system_efficiency_metrics(pathlib.Path(root), now_ts=ts_now, window_sec=window_sec)
    wakes = _count_window_wakes(pathlib.Path(root), ts_now, window_sec)
    return {
        "ts": int(ts_now),
        "captured_at": utc_now_iso(),
        "window_sec": int(window_sec),
        "devd_error_rate": err_rate,
        "devd_records_analyzed": analyzed,
        "devd_policy_denies": int(audit.get("policy_denies") or 0),
        "devd_nonzero_exits": int(audit.get("nonzero_exits") or 0),
        "wake_count": wakes,
        "demand_idle_ratio": float(eff.get("demand_idle_ratio") or 0.0),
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


def _compute_efficacy_delta(pre: dict, post: dict) -> tuple:
    d_err = round(float(post.get("devd_error_rate") or 0.0) - float(pre.get("devd_error_rate") or 0.0), 4)
    d_wake = int(post.get("wake_count") or 0) - int(pre.get("wake_count") or 0)
    d_idle = round(float(post.get("demand_idle_ratio") or 0.0) - float(pre.get("demand_idle_ratio") or 0.0), 4)
    eff_err = 0.0 if abs(d_err) <= EFFICACY_ERR_DEADBAND else d_err
    eff_idle = 0.0 if abs(d_idle) <= EFFICACY_IDLE_DEADBAND else d_idle
    deltas = (eff_err, d_wake, eff_idle)
    improved = sum(1 for v in deltas if v < 0)
    regressed = sum(1 for v in deltas if v > 0)
    if improved > regressed:
        verdict = "IMPROVED"
    elif regressed > improved:
        verdict = "REGRESSED"
    else:
        verdict = "NEUTRAL"
    return {
        "devd_error_rate_delta": d_err,
        "wake_count_delta": d_wake,
        "demand_idle_ratio_delta": d_idle,
    }, verdict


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
        rec.update({"post_merge": post, "delta": delta, "verdict": verdict, "evaluated_ts": int(ts_now), "evaluated_at": now_iso})
        evaluated.append(dict(rec))


def _summarize_efficacy_records(records: object, evaluated: list) -> dict:
    all_recs = [r for r in (records if isinstance(records, list) else []) if isinstance(r, dict)]
    return {
        "evaluated": evaluated,
        "pending_count": sum(1 for r in all_recs if r.get("verdict") == "PENDING"),
        "improved_count": sum(1 for r in all_recs if r.get("verdict") == "IMPROVED"),
        "regressed_count": sum(1 for r in all_recs if r.get("verdict") == "REGRESSED"),
    }


def evaluate_post_merge_efficacy(
    root: pathlib.Path,
    now_ts: Optional[float] = None,
    devd_audit_path: Optional[pathlib.Path] = None,
) -> dict:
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
    return _summarize_efficacy_records(updated.get("efficacy_records"), evaluated)
