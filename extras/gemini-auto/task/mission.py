import json
import os
import pathlib
from typing import Callable, Optional

from swarm.git_ops import SwarmGitError
from swarm.lease_client import UnixLeaseClient
from task.cli_ux import nested_action_hint
from task.epic_progress import build_epic_progress_tail, record_epic_child_progress, requeue_epic_conflict
from task.integrator import integrate_verified_mission, worktree_is_dirty
from task.protocols import build_worker_protocol_block
from task.repo_guard import inspect_repo_state, prepare_mission_worktree, should_use_worktree
from task.reports import append_mission_report, format_report_path_hint
from task.schedule import compute_next_run_at, normalize_recur, normalize_run_at, parse_run_at
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic

DEFAULT_MISSIONS_FILE = "missions.json"
DEFAULT_MISSIONS_ARCHIVE_FILE = "missions_archive.jsonl"
SELF_INFRA_PREFIXES = ("META-", "ARCH-")
SELF_INFRA_CAP_RATIO = 0.20
SELF_INFRA_MIN_PRIORITY = 20
VALID_MISSION_MODELS = ("helium", "neon", "carbon")
_TRANSIENT_RUN_KEYS = frozenset({
    "completed_at", "verified", "verified_at", "verification_notes", "notes", "needs_verification",
    "last_task_id", "last_account", "last_model", "last_run_at", "last_halt_reason", "lock_key",
    "quota_start", "memory_playbook_ids", "memory_outcome_recorded", "worktree_path", "worktree_branch",
    "stall_rotations", "last_stall_rotated_at", "archived_at",
})
SUBAGENT_FANOUT_INSTRUCTION = (
    "In-slot parallelism: whenever this task spans >=2 independent modules, file groups, or review axes, "
    "natively fan out parallel read-only exploration/analysis via `invoke_subagent` in the same turn before synthesizing."
)


def read_missions(path: pathlib.Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


_read_missions = read_missions


def read_done_ids(doc: Optional[dict]) -> list:
    if not isinstance(doc, dict):
        return []
    seen = set()
    out = []
    for raw in doc.get("done_ids") or []:
        mid = str(raw or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def build_done_id_stubs(doc: Optional[dict]) -> list:
    if not isinstance(doc, dict):
        return []
    existing = {
        str(m.get("id") or "").strip()
        for m in (doc.get("missions") or [])
        if isinstance(m, dict)
    }
    return [
        {"id": did, "status": "DONE"}
        for did in read_done_ids(doc)
        if did not in existing
    ]


def _archive_run_key(rec: dict, fallback_ts: str = "") -> tuple:
    mid = str(rec.get("id") or "").strip()
    comp = str(rec.get("completed_at") or fallback_ts).strip()
    return (mid, comp, int(rec.get("recur_runs") or 0), str(rec.get("run_at") or "").strip())


def _parse_archive_record(line: str) -> Optional[dict]:
    text = line.strip()
    if not text:
        return None
    try:
        rec = json.loads(text)
    except json.JSONDecodeError:
        return None
    return rec if isinstance(rec, dict) and rec.get("id") else None


def _read_archived_keys(archive_path: pathlib.Path) -> tuple:
    if not archive_path.is_file():
        return set(), set()
    ids, run_keys = set(), set()
    try:
        lines = archive_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set(), set()
    for line in lines:
        rec = _parse_archive_record(line)
        if rec is None:
            continue
        ids.add(str(rec["id"]).strip())
        run_keys.add(_archive_run_key(rec))
    return ids, run_keys


def _append_archive_rows(archive_path: pathlib.Path, rows: list) -> None:
    if not rows:
        return
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with open(archive_path, "a", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def _build_rearmed_card(card: dict, now_iso: str) -> Optional[dict]:
    recur_raw = str(card.get("recur") or "").strip()
    if not recur_raw:
        return None
    completed_iso = str(card.get("completed_at") or now_iso).strip()
    now_dt = parse_run_at(completed_iso) or parse_run_at(now_iso)
    try:
        next_run_at = compute_next_run_at(recur_raw, now_dt=now_dt, prev_run_at=card.get("run_at"))
    except ValueError:
        return None
    rearmed = {k: v for k, v in card.items() if k not in _TRANSIENT_RUN_KEYS}
    rearmed["status"] = "PENDING"
    rearmed["attempts"] = 0
    rearmed["run_at"] = next_run_at
    rearmed["recur_runs"] = int(card.get("recur_runs") or 0) + 1
    rearmed["last_completed_at"] = completed_iso
    return rearmed


def _partition_done_cards(raw_missions: list) -> tuple:
    done_cards, active_cards = [], []
    for item in raw_missions:
        if isinstance(item, dict) and str(item.get("status") or "").upper() == "DONE":
            done_cards.append(item)
        else:
            active_cards.append(item)
    return done_cards, active_cards


def _maybe_stage_archive_row(card: dict, now: str, seen_keys: tuple, to_append: list) -> None:
    mid = str(card.get("id") or "").strip()
    if not mid:
        return
    existing_ids, existing_runs = seen_keys
    is_recur = bool(str(card.get("recur") or "").strip())
    run_key = _archive_run_key(card, fallback_ts=now)
    if (run_key in existing_runs) if is_recur else (mid in existing_ids):
        return
    entry = dict(card)
    entry.setdefault("archived_at", now)
    to_append.append(entry)
    existing_ids.add(mid)
    existing_runs.add(run_key)


def _apply_done_card_outcome(card: dict, now: str, active_state: tuple, done_state: tuple) -> None:
    mid = str(card.get("id") or "").strip()
    if not mid:
        return
    active_cards, active_ids = active_state
    done_ids, done_seen = done_state
    rearmed = _build_rearmed_card(card, now)
    if rearmed is not None:
        if mid not in active_ids:
            active_cards.append(rearmed)
            active_ids.add(mid)
        return
    if mid not in done_seen:
        done_ids.append(mid)
        done_seen.add(mid)


def archive_done_missions(mpath: pathlib.Path, doc: dict) -> int:
    """Move DONE mission cards into append-only missions_archive.jsonl and re-arm recurring cards."""
    raw_missions = doc.get("missions")
    if not isinstance(raw_missions, list):
        return 0
    done_cards, active_cards = _partition_done_cards(raw_missions)
    if not done_cards:
        return 0
    archive_path = mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE)
    seen_keys = _read_archived_keys(archive_path)
    active_ids = {str(m.get("id") or "").strip() for m in active_cards if isinstance(m, dict) and m.get("id")}
    now, to_append = utc_now_iso(), []
    done_ids = read_done_ids(doc)
    done_seen = set(done_ids)
    for card in done_cards:
        _maybe_stage_archive_row(card, now, seen_keys, to_append)
        _apply_done_card_outcome(card, now, (active_cards, active_ids), (done_ids, done_seen))
    _append_archive_rows(archive_path, to_append)
    doc["missions"] = active_cards
    doc["done_ids"] = done_ids
    return len(done_cards)


def write_missions_compacted(mpath: pathlib.Path, doc: dict) -> int:
    archived = archive_done_missions(mpath, doc)
    write_json_atomic(mpath, doc)
    return archived


DEFAULT_ARCHIVE_TAIL_LINES = 200
DEFAULT_ARCHIVE_TAIL_BYTES = 262144


def _parse_archive_lines(lines: list) -> list:
    out = []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            rec = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def read_archived_missions_tail(
    archive_path: pathlib.Path,
    max_lines: int = DEFAULT_ARCHIVE_TAIL_LINES,
    max_bytes: int = DEFAULT_ARCHIVE_TAIL_BYTES,
) -> list:
    if not archive_path.is_file() or max_lines <= 0:
        return []
    try:
        size = archive_path.stat().st_size
        with open(archive_path, "rb") as fh:
            truncated = size > max_bytes > 0
            if truncated:
                fh.seek(size - max_bytes)
            raw = fh.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if truncated and lines:
        lines = lines[1:]
    return _parse_archive_lines(lines[-max_lines:])


def read_missions_with_archive(
    root: pathlib.Path,
    max_archive_lines: int = DEFAULT_ARCHIVE_TAIL_LINES,
) -> list:
    mpath = root / DEFAULT_MISSIONS_FILE
    doc = read_missions(mpath)
    out = [m for m in ((doc or {}).get("missions") or []) if isinstance(m, dict)]
    seen = {str(m.get("id") or "").strip() for m in out if str(m.get("id") or "").strip()}
    archived = read_archived_missions_tail(
        mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE),
        max_lines=max_archive_lines,
    )
    for rec in reversed(archived):
        mid = str(rec.get("id") or "").strip()
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        out.append(rec)
    return out


def _read_archived_missions(archive_path: pathlib.Path) -> list:
    if not archive_path.is_file():
        return []
    try:
        with open(archive_path, "r", encoding="utf-8") as fh:
            return _parse_archive_lines(fh.readlines())
    except OSError:
        return []


def _is_self_infra_card(mid: str) -> bool:
    upper = str(mid or "").strip().upper()
    return upper.startswith(SELF_INFRA_PREFIXES)


def _check_anti_goodhart(doc: dict, mid: str, priority: int, severity: str) -> None:
    if not _is_self_infra_card(mid):
        return
    if str(severity or "").strip().upper() == "P0":
        return
    if priority < SELF_INFRA_MIN_PRIORITY:
        raise TaskError(
            "ERR_ANTI_GOODHART_PRIORITY",
            f"Non-P0 self-infra mission {mid} requires priority >= {SELF_INFRA_MIN_PRIORITY} (got P{priority})",
            2,
        )
    non_done = [
        m for m in (doc.get("missions") or [])
        if isinstance(m, dict) and str(m.get("status") or "").upper() != "DONE"
    ]
    infra_count = sum(1 for m in non_done if _is_self_infra_card(str(m.get("id") or "")))
    next_total = len(non_done) + 1
    next_ratio = (infra_count + 1) / next_total
    if next_ratio > SELF_INFRA_CAP_RATIO:
        pct = round(next_ratio * 100.0, 1)
        raise TaskError(
            "ERR_ANTI_GOODHART_CAP",
            f"Self-infra cap exceeded for {mid}: {infra_count + 1}/{next_total} ({pct}%) > 20.0% (exempt only with --severity P0)",
            2,
            {"infra_count": infra_count + 1, "queue_total": next_total, "ratio": round(next_ratio, 4)},
        )


def _repo_advisory_notes(mission: dict, worktree: Optional[dict], repo_state: Optional[dict]) -> list:
    notes = []
    if repo_state and repo_state.get("commit_deferred"):
        base_ref = repo_state.get("merge_base_ref") or "origin/main"
        notes.append(
            f"[commit_deferred: pre-commit hook blocks commits due to historical harness drift vs {base_ref}; "
            "do NOT bypass hooks or edit guarded harness files—implement, verify full tests/harness gates, "
            "and leave verified changes ready for human commit]"
        )
    elif worktree:
        mid = mission.get("id", "M?")
        notes.append(
            f"[commit_contract: before running `devctl -- gtask mission done {mid}`, stage and git commit "
            f"all verified changes on branch {worktree['branch']} so the worktree is clean (never use --no-verify)]"
        )
    dirty_main = bool(
        (worktree and worktree.get("dirty_main_checkout"))
        or (repo_state and repo_state.get("dirty") and (worktree or mission.get("read_only")))
    )
    if dirty_main:
        notes.append(
            "[dirty_main_checkout: user main checkout has uncommitted dirty files; "
            "operate strictly read-only or inside your isolated worktree branched from HEAD and never mutate the main checkout]"
        )
    elif repo_state and repo_state.get("dirty") and not worktree:
        notes.append("[dirty_checkout: preserve all pre-existing staged/unstaged user changes untouched; never run git reset/checkout on unrelated files]")
    return notes


def _build_epic_prompt_notes(mission: dict, root: pathlib.Path) -> list:
    notes = []
    epic_bits = [
        f"{label}={_norm_str(mission, key)}"
        for label, key in (("epic", "epic_id"), ("branch", "integration_branch"), ("progress", "progress_file"))
        if _norm_str(mission, key)
    ]
    if epic_bits:
        notes.append(f"[Epic Context: {' | '.join(epic_bits)}; read progress ledger before editing and never mutate main/user branch]")
    progress_tail = build_epic_progress_tail(mission, root)
    if progress_tail:
        notes.append(progress_tail)
    conflict_ctx = mission.get("conflict_context")
    if isinstance(conflict_ctx, dict) and conflict_ctx:
        c_branch = _norm_str(conflict_ctx, "integration_branch") or _norm_str(mission, "integration_branch") or "epic"
        c_files = ", ".join(str(f) for f in (conflict_ctx.get("conflicts") or [])[:6]) or "see git status"
        c_retry = int(conflict_ctx.get("retry") or mission.get("merge_conflict_retries") or 1)
        notes.append(f"[Merge Conflict Retry #{c_retry}: wave-merge into {c_branch} conflicted on {c_files}; rebase/reconcile onto {c_branch} and re-verify without touching main]")
    return notes


def _build_worker_prompt(
    mission: dict,
    root: pathlib.Path,
    worktree: Optional[dict] = None,
    repo_state: Optional[dict] = None,
    memory_block: str = "",
) -> str:
    mid = mission.get("id", "M?")
    target = worktree["target_path"] if worktree else mission.get("repo", "")
    wt_note = f" [isolated worktree branch: {worktree['branch']}; edit only inside this worktree]" if worktree else ""
    report_hint = format_report_path_hint(root)
    notes = _repo_advisory_notes(mission, worktree, repo_state) + _build_epic_prompt_notes(mission, root)
    if memory_block:
        notes.append(str(memory_block).strip())
    if mission.get("ephemeral_avoid_hint"):
        notes.append(str(mission["ephemeral_avoid_hint"]).strip())
    proto = build_worker_protocol_block(mission)
    if proto["text"]:
        notes.append(proto["text"])
    parts = [
        f"Execute Mission {mid}: {mission.get('title', '')} (target: {target}{wt_note}).",
        *notes,
        f"Objective: {mission.get('objective', '')}",
        f"Done Criteria (mandatory primary verification): {mission.get('done_criteria', '')}",
        "Engineering bar: optimize the whole chain structurally—NO minimal band-aid patches; fix root causes and clean architectural seams within repo harness gates; read target functions once and batch cohesive multi-hunk edits per file before running one combined verification pass; if you uncover a deeper systemic issue outside this card, add a prioritized structural follow-up card via `devctl -- gtask mission add`.",
        f"Rules: {SUBAGENT_FANOUT_INSTRUCTION} Avoid sidebar pollution; use `devctl -- gtask` to delegate sub-tasks when beneficial; follow repo AGENTS.md/GLOSSARY.md/ADRs; keep devctl commands atomic (no && chains, use `devctl -w -- python3 -m unittest ...`);",
        f"when finished or blocked, run `devctl -- gtask mission done {mid} --notes \"...\"` (which automatically appends to the out-of-tree runtime report ledger at {report_hint} without dirtying Git; do not append mission reports to Git-tracked docs).",
        "Guardrails: never touch live devd, never restart your own container, never delete user data/backups, never bypass CAPTCHA/login.",
    ]
    return " ".join(parts)


def build_critic_prompt(mission: dict, root: pathlib.Path, reason: str = "verify_pending") -> str:
    """Build fresh-context read-only helium L2 Critic prompt with native subagent fan-out."""
    _ = root
    mid = str(mission.get("id") or "M?").strip()
    repo = str(mission.get("worktree_path") or mission.get("repo") or "").strip() or "(target repo)"
    task_id = str(mission.get("last_task_id") or "").strip()
    attempts = int(mission.get("attempts") or mission.get("attempt") or 1)
    criteria = str(mission.get("done_criteria") or "").strip()
    read_cmd = f"`~/.local/bin/devctl -- gtask read {task_id}`" if task_id else "`~/.local/bin/devctl -- gtask ls`"
    parts = [
        f"[GTask L2 Critic] Fresh-context read-only two-axis verification for mission {mid} (trigger={reason}, attempt={attempts}, repo={repo}).",
        f"STAGE 1 (Primary Evidence): Read `~/.local/share/gemini-auto/snapshot.json` via `~/.local/bin/devctl read_file` (fallback: `~/.local/bin/devctl -- gtask snapshot --json`), inspect `git status`/`git diff` and test output in {repo}, and check worker trajectory tail via {read_cmd}. If the mission worktree has 0 commits and no diff, REJECT immediately.",
        f"STAGE 2 (Two-Axis Check): Verify (a) Standards Axis (repo REVIEW.md/AGENTS.md invariants, test integrity, and writing-for-agents conciseness if SKILL.md/AGENTS.md changed) and (b) Spec Axis (full faithfulness to objective and Done Criteria). {SUBAGENT_FANOUT_INSTRUCTION}",
    ]
    if criteria:
        parts.append(f"Done Criteria: {criteria}")
    parts.extend([
        f"STAGE 3 (3-Way Verdict — output exactly one of PASS | REJECT | PARK): "
        f"(a) PASS (both axes pass): run `~/.local/bin/devctl -- gtask mission done {mid} --verified --notes \"...\"`; "
        f"(b) REJECT: state failing axis + 1 concise root-cause retry note and return mission to PENDING for 1 targeted retry; "
        f"(c) PARK: transition unrecoverable or ambiguous mission to PARKED_NEEDS_DECISION.",
        "Guardrails: strictly read-only on target repo code; never edit source files directly, never bypass git hooks or CAPTCHA/login.",
    ])
    return " ".join(parts)


def build_harvester_prompt(signal: dict, trigger_kind: str, protected_paths: str) -> str:
    """Build Portfolio Patrol Harvester mission objective with native subagent fan-out."""
    return (
        f"[Portfolio Patrol ({trigger_kind}) | signal={signal['signal_id']}] {signal['summary']}. "
        f"Keep changes tightly bounded to this signal; NEVER edit protected harness/eval files ({protected_paths}); "
        f"{SUBAGENT_FANOUT_INSTRUCTION} "
        "verify with the repository's existing test/harness suite and report the user-visible outcome."
    )


def _skip_repo_outcome(mid: str, reason: str, state: dict, extra: Optional[dict] = None) -> dict:
    out = {
        "role": "worker",
        "mission_id": mid,
        "skipped": True,
        "reason": reason,
        "repo": state.get("git_root") or state.get("repo") or "",
        "branch": state.get("branch") or "",
        "staged_count": int(state.get("staged_count") or 0),
        "unstaged_count": int(state.get("unstaged_count") or 0),
        "commit_blocked": bool(state.get("commit_blocked")),
        "harness_working_tree_modified": bool(state.get("harness_working_tree_modified")),
        "harness_drift_files": list(state.get("harness_working_tree_files") or state.get("harness_drift_files") or []),
    }
    if extra:
        out.update(extra)
    return out


def compact_skipped_entry(skip_out: dict) -> dict:
    entry = {
        "mission_id": skip_out.get("mission_id") or "",
        "reason": skip_out.get("reason") or "",
        "repo": skip_out.get("repo") or "",
        "branch": skip_out.get("branch") or "",
    }
    for key in ("blocking_mission_id", "expected_branch"):
        if skip_out.get(key):
            entry[key] = skip_out[key]
    if skip_out.get("commit_blocked"):
        entry["commit_blocked"] = True
    drift = skip_out.get("harness_drift_files") or []
    if drift:
        entry["harness_drift_count"] = len(drift)
    return entry


def _guard_shared_checkout(doc: dict, mission: dict, state: dict) -> Optional[dict]:
    mid = str(mission.get("id") or "M00")
    cfg = doc.get("config") or {}
    expected_branch = str(mission.get("expected_branch") or "").strip()
    if expected_branch and state.get("branch") != expected_branch:
        return _skip_repo_outcome(mid, "repo_branch_mismatch", state, {"expected_branch": expected_branch})
    if bool(mission.get("read_only")):
        if state.get("dirty"):
            state["dirty_main_checkout"] = True
        return None
    allow_dirty = bool(mission.get("allow_dirty") or cfg.get("allow_dirty") or state.get("commit_deferred"))
    if state.get("dirty") and not allow_dirty:
        return _skip_repo_outcome(mid, "repo_dirty", state)
    return None


def check_worker_repo_readonly(doc: dict, mission: dict) -> tuple:
    state = inspect_repo_state(str(mission.get("repo") or ""))
    if not state.get("is_git"):
        return None, state
    cfg = doc.get("config") or {}
    mid = str(mission.get("id") or "M00")
    if state.get("harness_working_tree_modified"):
        return _skip_repo_outcome(mid, "repo_harness_tampered", state), state
    if state.get("commit_blocked") and bool(mission.get("require_clean_commit")):
        return _skip_repo_outcome(mid, "repo_commit_blocked", state), state
    if should_use_worktree(state, cfg, mission):
        if state.get("dirty"):
            state["dirty_main_checkout"] = True
        return None, state
    return _guard_shared_checkout(doc, mission, state), state


def guard_worker_repo(doc: dict, mission: dict, root: pathlib.Path) -> tuple:
    skip_out, state = check_worker_repo_readonly(doc, mission)
    if skip_out is not None or not state.get("is_git"):
        return skip_out, None, state
    cfg = doc.get("config") or {}
    mid = str(mission.get("id") or "M00")
    if should_use_worktree(state, cfg, mission):
        try:
            base_branch = str(mission.get("integration_branch") or "").strip()
            wt = prepare_mission_worktree(str(mission.get("repo") or ""), mid, root / "worktrees", base_branch=base_branch)
            return None, wt, state
        except SwarmGitError as exc:
            return _skip_repo_outcome(mid, "repo_worktree_failed", state, {"error": exc.message}), None, state
    return None, None, state


def run_mission_tick(
    store: TaskStore,
    force: bool = False,
    client_factory: Callable = UnixLeaseClient,
) -> Optional[dict]:
    doc = read_missions(store.root / DEFAULT_MISSIONS_FILE)
    if not doc:
        return None
    cfg = doc.get("config") or {}
    if not cfg.get("enabled") and not force:
        return None
    from task.dispatcher import DispatcherConfig, dispatch_once

    raw_conc = cfg.get("target_concurrency")
    conc = max(0, int(raw_conc)) if raw_conc is not None else 0
    conf = DispatcherConfig(target_concurrency=conc, max_concurrency=conc, force=force)
    return dispatch_once(store, cfg=conf, client_factory=client_factory)


def _cmd_mission_ls(mpath: pathlib.Path, doc: dict, show_all: bool, act: str) -> dict:
    missions = list(doc.get("missions") or [])
    done_ids = read_done_ids(doc)
    if show_all:
        archived = _read_archived_missions(mpath.with_name(DEFAULT_MISSIONS_ARCHIVE_FILE))
        present = {str(m.get("id") or "") for m in missions if isinstance(m, dict)}
        missions.extend(a for a in archived if str(a.get("id") or "") not in present)
    return {
        "ok": True,
        "action": act,
        "configured": True,
        "config": doc.get("config") or {},
        "missions": missions,
        "done_ids": done_ids,
        "done_ids_count": len(done_ids),
    }


def _find_mission_by_id(missions: list, mid: str) -> Optional[dict]:
    for item in missions:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == mid:
            return item
    return None


def _apply_mission_done_fields(target: dict, notes: str, verified: bool, now: str) -> None:
    target.update({"status": "DONE", "completed_at": now, "needs_verification": False})
    if notes:
        target["notes"] = notes
    if verified:
        target.update({"verified": True, "verified_at": now})


def _enforce_clean_worktree_for_worker_done(target: dict, mid: str, verified: bool) -> None:
    if verified or bool(target.get("commit_deferred")):
        return
    wt_path = str(target.get("worktree_path") or "").strip()
    if not wt_path or not pathlib.Path(wt_path).exists():
        return
    if worktree_is_dirty(wt_path):
        branch = str(target.get("worktree_branch") or "mission branch").strip()
        raise TaskError(
            "ERR_WORKTREE_DIRTY",
            f"Mission {mid} worktree has uncommitted changes at {wt_path}; stage and git commit verified changes on {branch} before running `gtask mission done` (never use --no-verify).",
            2,
        )

def _record_verified_done_memory(target: dict, root: pathlib.Path, verified: bool) -> None:
    if not verified or str(target.get("status") or "").upper() != "DONE":
        return
    if target.get("memory_outcome_recorded") is not False:
        return
    pb_ids = [str(pid) for pid in (target.get("memory_playbook_ids") or []) if str(pid)]
    if not pb_ids:
        return
    from task.memory import record_mission_outcome

    record_mission_outcome(pb_ids, helped=True, root=root)
    target["memory_outcome_recorded"] = True


def _apply_integration_outcome(
    target: dict,
    notes: str,
    verified: bool,
    now: str,
    root: Optional[pathlib.Path] = None,
) -> Optional[dict]:
    has_worktree = bool(str(target.get("worktree_branch") or "").strip())
    if not verified and has_worktree and not bool(target.get("read_only")):
        target.update({"status": "VERIFY_PENDING", "completed_at": now, "needs_verification": True})
        if notes:
            target["notes"] = notes
        return None
    if not verified or not has_worktree:
        _apply_mission_done_fields(target, notes, verified, now)
        return None
    pre_merge = None
    if root is not None:
        from task.meta_efficacy import capture_friction_snapshot

        pre_merge = capture_friction_snapshot(root)
    int_res = integrate_verified_mission(target)
    if int_res.get("status") != "SKIPPED":
        target["integration"] = int_res
    if int_res.get("status") == "INTEGRATED" and root is not None:
        from task.meta_efficacy import record_pre_merge_baseline

        record_pre_merge_baseline(
            root,
            str(target.get("id") or ""),
            integrated_sha=str(int_res.get("integrated_sha") or ""),
            opts={"pre_merge": pre_merge},
        )
    if int_res.get("status") == "NEEDS_MERGE":
        if requeue_epic_conflict(target, int_res, notes, now):
            return int_res
        target.update({"status": "NEEDS_MERGE", "verified": True, "verified_at": now, "needs_verification": False})
        if notes:
            target["notes"] = notes
        return int_res
    target.pop("conflict_context", None)
    _apply_mission_done_fields(target, notes, verified, now)
    return int_res


def _finalize_done_side_effects(store: TaskStore, root: pathlib.Path, last_task_id: str, report_ctx: tuple, client_factory: Callable) -> tuple:
    from task.lease_gc import release_task_lease_quietly

    report_snapshot, notes, int_res = report_ctx
    lease_released = release_task_lease_quietly(store, last_task_id, client_factory) if last_task_id else False
    report_path = append_mission_report(root, report_snapshot, notes=notes, extra={"integration": int_res} if int_res else None)
    if report_snapshot.get("epic_id") or report_snapshot.get("progress_file"):
        record_epic_child_progress(root, report_snapshot, notes=notes, integration=int_res)
    return lease_released, report_path


def _cmd_mission_done(store: TaskStore, mpath: pathlib.Path, cfg_opts: dict, client_factory: Callable = UnixLeaseClient) -> dict:
    mid = str(cfg_opts.get("id") or "").strip()
    if not mid:
        raise TaskError("ERR_INVALID_ARGS", "gtask mission done requires <ID>", 2)
    notes, verified = str(cfg_opts.get("notes") or "").strip(), bool(cfg_opts.get("verified"))
    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if not fresh:
            raise TaskError("ERR_MISSIONS_NOT_CONFIGURED", "No missions.json configured", 1)
        target = _find_mission_by_id(fresh.setdefault("missions", []), mid)
        if target is None:
            if mid in set(read_done_ids(fresh)):
                return {"ok": True, "action": "done", "id": mid, "status": "DONE", "already_done": True}
            raise TaskError("ERR_UNKNOWN_MISSION", f"Unknown mission {mid!r}", 2)
        _enforce_clean_worktree_for_worker_done(target, mid, verified)
        last_task_id = str(target.get("last_task_id") or "").strip()
        int_res = _apply_integration_outcome(target, notes, verified, utc_now_iso(), root=mpath.parent)
        _record_verified_done_memory(target, mpath.parent, verified)
        final_status = str(target.get("status") or "DONE")
        report_snapshot = dict(target)
        archived = write_missions_compacted(mpath, fresh)
        done_count = len(read_done_ids(fresh))
        rearmed = _find_mission_by_id(fresh.get("missions") or [], mid)
    lease_released, report_path = _finalize_done_side_effects(
        store, mpath.parent, last_task_id, (report_snapshot, notes, int_res), client_factory,
    )
    return _build_mission_done_payload(mid, final_status, verified, {
        "archived_count": archived, "done_ids_count": done_count, "lease_released": lease_released,
        "report_path": str(report_path), "rearmed": rearmed, "last_task_id": last_task_id,
        "integration": int_res, "needs_verification": bool(report_snapshot.get("needs_verification")),
    })


def _build_mission_done_payload(mid: str, final_status: str, verified: bool, meta: dict) -> dict:
    out = {
        "ok": True, "action": "done", "id": mid, "status": final_status, "verified": verified,
        "archived_count": meta["archived_count"], "done_ids_count": meta["done_ids_count"],
        "lease_released": meta["lease_released"], "report_path": meta["report_path"],
    }
    if meta.get("needs_verification"):
        out["needs_verification"] = True
    if final_status == "DONE" and meta.get("rearmed") is not None:
        out["rearmed"] = True
        out["next_run_at"] = str(meta["rearmed"].get("run_at") or "")
    if meta.get("lease_released"):
        out["released_task_id"] = meta["last_task_id"]
    if meta.get("integration") is not None:
        out["integration"] = meta["integration"]
    return out


def _cmd_mission_integrate(store: TaskStore, mpath: pathlib.Path, cfg_opts: dict, client_factory: Callable = UnixLeaseClient) -> dict:
    opts = dict(cfg_opts)
    opts["verified"] = True
    res = _cmd_mission_done(store, mpath, opts, client_factory=client_factory)
    res["action"] = "integrate"
    return res


def _parse_depends_on(raw: object) -> list:
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


def _norm_str(cfg_opts: dict, key: str) -> str:
    return str(cfg_opts.get(key) or "").strip()


def _attach_optional_fields(card: dict, cfg_opts: dict, severity: str) -> None:
    if severity:
        card["severity"] = severity
    if cfg_opts.get("read_only"):
        card["read_only"] = True
    worktree = _norm_str(cfg_opts, "worktree")
    if worktree:
        card["worktree"] = worktree
    try:
        run_at = normalize_run_at(_norm_str(cfg_opts, "run_at"))
        recur = normalize_recur(_norm_str(cfg_opts, "recur"))
    except ValueError as exc:
        raise TaskError("ERR_INVALID_ARGS", str(exc), 2) from exc
    if run_at:
        card["run_at"] = run_at
    if recur:
        card["recur"] = recur
    for epic_key in ("epic_id", "integration_branch", "progress_file"):
        val = _norm_str(cfg_opts, epic_key)
        if val:
            card[epic_key] = val


def _build_new_mission_card(cfg_opts: dict) -> tuple:
    mid = str(cfg_opts.get("id") or "").strip()
    title = str(cfg_opts.get("title") or "").strip()
    if not mid or not title:
        raise TaskError("ERR_INVALID_ARGS", "gtask mission add requires --id and --title", 2)
    priority = int(cfg_opts.get("priority") if cfg_opts.get("priority") is not None else 50)
    model = str(cfg_opts.get("model") or "helium").strip().lower()
    if model not in VALID_MISSION_MODELS:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid model {model!r} (expected {', '.join(VALID_MISSION_MODELS)})", 2)
    severity = _norm_str(cfg_opts, "severity").upper()
    card = {
        "id": mid,
        "priority": priority,
        "status": "PENDING",
        "repo": _norm_str(cfg_opts, "repo"),
        "model": model,
        "lock_scope": _norm_str(cfg_opts, "lock_scope"),
        "title": title,
        "objective": _norm_str(cfg_opts, "objective"),
        "done_criteria": _norm_str(cfg_opts, "done_criteria"),
        "depends_on": _parse_depends_on(cfg_opts.get("depends_on")),
        "created_at": utc_now_iso(),
    }
    _attach_optional_fields(card, cfg_opts, severity)
    return card, severity


def _cmd_mission_add(mpath: pathlib.Path, cfg_opts: dict) -> dict:
    card, severity = _build_new_mission_card(cfg_opts)
    mid = card["id"]
    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if fresh is None:
            fresh = {"config": {"enabled": False, "target_concurrency": 0}, "missions": [], "done_ids": []}
        missions = fresh.setdefault("missions", [])
        existing_ids = {
            str(m.get("id") or "").strip() for m in missions if isinstance(m, dict)
        } | set(read_done_ids(fresh))
        if mid in existing_ids:
            raise TaskError("ERR_DUPLICATE_MISSION", f"Mission {mid!r} already exists", 2)
        _check_anti_goodhart(fresh, mid, card["priority"], severity)
        missions.append(card)
        archived = write_missions_compacted(mpath, fresh)
    return {"ok": True, "action": "add", "id": mid, "mission": card, "archived_count": archived}


def _cmd_mission_compact(mpath: pathlib.Path) -> dict:
    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if not fresh:
            return {"ok": True, "action": "compact", "configured": False, "archived_count": 0, "done_ids_count": 0}
        archived = write_missions_compacted(mpath, fresh)
        done_count = len(read_done_ids(fresh))
        active_count = len(fresh.get("missions") or [])
    return {
        "ok": True,
        "action": "compact",
        "configured": True,
        "archived_count": archived,
        "active_count": active_count,
        "done_ids_count": done_count,
    }


def cmd_mission(
    store: TaskStore,
    action: str = "status",
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    cfg_opts = opts if isinstance(opts, dict) else {}
    act = str(action or "status").strip().lower()
    mpath = store.root / DEFAULT_MISSIONS_FILE
    if act == "add":
        return _cmd_mission_add(mpath, cfg_opts)
    if act == "done":
        return _cmd_mission_done(store, mpath, cfg_opts, client_factory=client_factory)
    if act == "integrate":
        return _cmd_mission_integrate(store, mpath, cfg_opts, client_factory=client_factory)
    if act == "compact":
        return _cmd_mission_compact(mpath)
    doc = read_missions(mpath)
    if not doc:
        return {"ok": True, "action": act, "configured": False, "missions": [], "done_ids": []}
    if act in ("status", "ls", "list"):
        return _cmd_mission_ls(mpath, doc, show_all=bool(cfg_opts.get("show_all")), act=act)
    if act in ("pause", "resume"):
        with _FileLock(mpath.with_name(".missions.lock")):
            fresh = read_missions(mpath) or doc
            fresh.setdefault("config", {})["enabled"] = (act == "resume")
            write_missions_compacted(mpath, fresh)
            enabled = fresh["config"]["enabled"]
        return {"ok": True, "action": act, "enabled": enabled}
    if act == "tick":
        outcome = run_mission_tick(store, force=bool(cfg_opts.get("force")), client_factory=client_factory)
        return {"ok": True, "action": "tick", "outcome": outcome}
    hint = nested_action_hint("gtask", "mission", act)
    msg = f"Unknown mission action: {act!r}" + (f". {hint}" if hint else "")
    raise TaskError("ERR_INVALID_ARGS", msg, 2)
