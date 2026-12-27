"""Two-tier Epic execution and verification policy plus deterministic per-ticket merge gate."""

import pathlib
import shlex
import subprocess
import sys
from typing import Callable, Optional, Sequence

TIER_SINGLE_SESSION = "single_session"
TIER_PARALLEL_DAG = "parallel_worktree_dag"
_DEFAULT_GATE_TIMEOUT_SEC = 180
_MAX_GATE_TAIL = 1500


def _build_ancestor_map(cards: Sequence[dict]) -> dict:
    id_set = {str(c.get("id") or "") for c in cards if isinstance(c, dict)}
    deps = {
        str(c.get("id") or ""): [str(d) for d in (c.get("depends_on") or []) if str(d) in id_set]
        for c in cards
        if isinstance(c, dict)
    }
    ancestors = {}
    for cid in deps:
        seen, stack = set(), list(deps[cid])
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(deps.get(cur, ()))
        ancestors[cid] = seen
    return ancestors


def _has_parallel_pair(cards: Sequence[dict]) -> bool:
    ids = [str(c.get("id") or "") for c in cards if isinstance(c, dict) and c.get("id")]
    if len(ids) < 2:
        return False
    anc = _build_ancestor_map(cards)
    for idx, left in enumerate(ids):
        for right in ids[idx + 1 :]:
            if left not in anc.get(right, set()) and right not in anc.get(left, set()):
                return True
    return False


def classify_epic_execution_tier(cards: Sequence[dict]) -> dict:
    """Classify an Epic DAG into single_session (1-2 coupled slices) vs parallel_worktree_dag."""
    slice_count = len(cards)
    parallelizable = _has_parallel_pair(cards)
    if 1 <= slice_count <= 2 and not parallelizable:
        return {
            "tier": TIER_SINGLE_SESSION,
            "slice_count": slice_count,
            "parallelizable": False,
            "allow_single_neon_session": True,
            "per_ticket_gate": "l2_critic",
            "per_ticket_critic_skip": False,
            "final_verify_mode": "l2_critic_single",
        }
    return {
        "tier": TIER_PARALLEL_DAG,
        "slice_count": slice_count,
        "parallelizable": parallelizable,
        "allow_single_neon_session": False,
        "per_ticket_gate": "deterministic",
        "per_ticket_critic_skip": True,
        "final_verify_mode": "fresh_readonly_ears",
    }


def apply_execution_tier_to_cards(cards: list, policy: dict) -> list:
    """Annotate normalized child mission cards according to the two-tier verification policy."""
    tier = str(policy.get("tier") or TIER_PARALLEL_DAG)
    for card in cards:
        card["execution_tier"] = tier
        card["per_ticket_gate"] = str(policy.get("per_ticket_gate") or "deterministic")
        if tier == TIER_SINGLE_SESSION:
            card["single_session_allowed"] = True
            card["critic_skip"] = False
            if str(card.get("model") or "").strip().lower() in ("", "helium"):
                card["model"] = "neon"
        else:
            card["worktree"] = True
            card["critic_skip"] = True
    return cards


def single_session_dispatch_opts(mission: dict, mission_id: str) -> tuple:
    """Return (reuse, title) for worker dispatch, enabling session reuse for single_session Epics."""
    epic_id = str(mission.get("epic_id") or "").strip()
    reuse = bool(mission.get("single_session_allowed") and str(mission.get("execution_tier") or "") == TIER_SINGLE_SESSION and epic_id)
    if reuse:
        return True, f"Epic {epic_id} (single-session)"
    return False, f"Mission {mission_id}: {mission.get('title', '')}".strip()


def _release_completed_leases(store, mission: dict, task_id: str, client_factory: Callable) -> None:
    from task.lease_gc import release_task_lease_quietly
    from task.reclamation import release_superseded_task_quietly

    release_task_lease_quietly(store, task_id, client_factory)
    for prev_tid in mission.get("attempt_task_ids") or ():
        if prev_tid and prev_tid != task_id:
            release_superseded_task_quietly(store, str(prev_tid), client_factory)


def _worktree_ahead_count(wt_path: pathlib.Path, mission: dict) -> tuple:
    from swarm.git_ops import run_git

    candidates = [
        str(mission.get("base_branch") or "").strip(),
        str(mission.get("integration_branch") or "").strip(),
        str(mission.get("base_sha") or "").strip(),
        "main",
        "master",
        "origin/main",
        "origin/master",
    ]
    for cand in candidates:
        if not cand:
            continue
        chk = run_git(wt_path, ["rev-parse", "--verify", "--quiet", cand], check=False)
        if chk.returncode != 0 or not chk.stdout.strip():
            continue
        mb = run_git(wt_path, ["merge-base", "HEAD", cand], check=False)
        base_sha = mb.stdout.strip() if (mb.returncode == 0 and mb.stdout.strip()) else cand
        cnt = run_git(wt_path, ["rev-list", "--count", f"{base_sha}..HEAD"], check=False)
        if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
            return int(cnt.stdout.strip()), cand
    return None, ""


def _build_pre_critic_gate_note(branch: str, base_ref: str, dirty: bool, zero_commits: bool) -> tuple:
    if dirty and zero_commits:
        return (
            "worktree_dirty_and_zero_commits",
            f"Commit required on {branch}: worktree has uncommitted changes and 0 commits ahead; stage and commit verified changes (no --no-verify).",
        )
    if dirty:
        return (
            "worktree_dirty",
            f"Commit required on {branch}: worktree has uncommitted changes; stage and commit verified changes (no --no-verify).",
        )
    base_label = base_ref or "base"
    return (
        "zero_commits_ahead",
        f"Commit required on {branch}: 0 commits ahead of {base_label}; commit verified changes on {branch} (no --no-verify).",
    )


def _resolve_gate_worktree_path(mission: dict) -> Optional[pathlib.Path]:
    if bool(mission.get("read_only")):
        return None
    wt_raw = str(mission.get("worktree_path") or "").strip()
    if not wt_raw:
        return None
    wt_path = pathlib.Path(wt_raw).expanduser()
    if not wt_path.is_dir() or not (wt_path / ".git").exists():
        return None
    return wt_path


def _apply_pre_critic_requeue(mission: dict, reason: str, gate_note: str, zero_commits: bool) -> None:
    prev_notes = str(mission.get("notes") or "").strip()
    mission.update({
        "status": "PENDING",
        "needs_verification": False,
        "notes": f"{prev_notes} | {gate_note}" if prev_notes else gate_note,
        "reopen_reason": reason,
        "reopen_count": int(mission.get("reopen_count") or 0) + 1,
    })
    if zero_commits:
        mission["zero_commit_reopens"] = int(mission.get("zero_commit_reopens") or 0) + 1


def gate_zero_commit_worktree_turn(store, mission: dict, task_id: str, cfg, client_factory: Callable) -> Optional[dict]:
    """Requeue non-read-only worktree missions to PENDING if dirty or 0 commits ahead before L2 Critic."""
    from task.integrator import worktree_is_dirty

    wt_path = _resolve_gate_worktree_path(mission)
    if wt_path is None:
        return None
    dirty = worktree_is_dirty(str(wt_path))
    ahead_count, base_ref = _worktree_ahead_count(wt_path, mission)
    zero_commits = ahead_count is not None and ahead_count < 1
    if not dirty and not zero_commits:
        return None
    branch = str(mission.get("worktree_branch") or "mission branch").strip()
    reason, gate_note = _build_pre_critic_gate_note(branch, base_ref, dirty, zero_commits)
    _apply_pre_critic_requeue(mission, reason, gate_note, zero_commits)
    if not cfg.dry_run and cfg.auto_release_completed:
        _release_completed_leases(store, mission, task_id, client_factory)
    return {
        "mission_id": str(mission.get("id") or ""),
        "task_id": task_id,
        "from": "IN_PROGRESS",
        "to": "PENDING",
        "lease_status": "TURN_COMPLETED",
        "reason": reason,
    }


def transition_deterministic_ticket_turn(store, mission: dict, task_id: str, cfg, client_factory: Callable) -> Optional[dict]:
    """Run deterministic gate + worktree merge when a critic_skip ticket turn completes in dispatcher."""
    from task.epic_progress import record_epic_child_progress
    from task.mission import _enforce_clean_worktree_for_worker_done, _run_worktree_integration, _should_use_deterministic_gate, _try_deterministic_ticket_gate
    from task.store import TaskError, utc_now_iso

    has_worktree = bool(str(mission.get("worktree_branch") or "").strip())
    if not _should_use_deterministic_gate(mission, False, has_worktree):
        return None
    mid = str(mission.get("id") or "")
    if cfg.dry_run:
        return {"mission_id": mid, "task_id": task_id, "from": "IN_PROGRESS", "to": "DETERMINISTIC_GATE", "lease_status": "TURN_COMPLETED"}
    notes = str(mission.get("notes") or "").strip()
    try:
        _enforce_clean_worktree_for_worker_done(mission, mid, False)
    except TaskError as exc:
        mission.update({"status": "PENDING", "needs_verification": False})
        dirty_note = f"Deterministic gate blocked: {exc.message}"
        mission["notes"] = f"{notes} | {dirty_note}" if notes else dirty_note
        passed, int_res = False, None
    else:
        passed, _ = _try_deterministic_ticket_gate(mission, notes, gate_runner=None)
        int_res = _run_worktree_integration(mission, notes, False, utc_now_iso(), store.root) if passed else None
    if cfg.auto_release_completed:
        _release_completed_leases(store, mission, task_id, client_factory)
    if mission.get("epic_id") or mission.get("progress_file"):
        record_epic_child_progress(store.root, dict(mission), notes=str(mission.get("notes") or notes), integration=int_res)
    return {"mission_id": mid, "task_id": task_id, "from": "IN_PROGRESS", "to": str(mission.get("status") or "PENDING"), "lease_status": "TURN_COMPLETED"}


def _normalize_cmds(raw_cmd: object) -> list:
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        return [shlex.split(raw_cmd.strip())]
    if not isinstance(raw_cmd, (list, tuple)) or not raw_cmd:
        return []
    if all(isinstance(x, str) for x in raw_cmd):
        return [[str(x) for x in raw_cmd]]
    out = []
    for item in raw_cmd:
        if isinstance(item, str) and item.strip():
            out.append(shlex.split(item.strip()))
        elif isinstance(item, (list, tuple)) and item:
            out.append([str(x) for x in item])
    return out


def detect_per_ticket_gate_commands(wt_path: pathlib.Path, mission: dict) -> list:
    """Detect deterministic test + harness commands for per-ticket merge gating."""
    explicit = _normalize_cmds(mission.get("verify_cmd"))
    if explicit:
        return explicit
    cmds = []
    tests_dir = wt_path / "tests"
    if tests_dir.is_dir() and any(tests_dir.glob("test_*.py")):
        cmds.append([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"])
    if (wt_path / "go.mod").is_file():
        cmds.append(["go", "test", "./..."])
    harness_sh = wt_path / "ops" / "verify-harness.sh"
    if harness_sh.is_file():
        cmds.append(["bash", str(harness_sh)])
    return cmds


def _exec_gate_cmd(wt_path: pathlib.Path, cmd: list, timeout_sec: int) -> dict:
    cmd_str = " ".join(cmd)
    try:
        proc = subprocess.run(cmd, cwd=str(wt_path), capture_output=True, text=True, timeout=max(5, int(timeout_sec)))
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return {"cmd": cmd_str, "returncode": proc.returncode, "passed": proc.returncode == 0, "tail": combined[-_MAX_GATE_TAIL:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"cmd": cmd_str, "returncode": 124, "passed": False, "tail": str(exc)}


def _run_custom_gate(wt_path: pathlib.Path, mission: dict, runner: Callable) -> dict:
    raw = runner(wt_path, mission)
    if isinstance(raw, dict):
        passed = bool(raw.get("passed"))
        return {
            "passed": passed,
            "commands": list(raw.get("commands") or []),
            "summary": str(raw.get("summary") or ("PASS" if passed else "FAIL")),
        }
    passed = bool(raw)
    return {"passed": passed, "commands": ["custom_gate_runner"], "summary": "PASS" if passed else "FAIL"}


def run_deterministic_ticket_gate(
    mission: dict,
    runner: Optional[Callable] = None,
    timeout_sec: int = _DEFAULT_GATE_TIMEOUT_SEC,
) -> dict:
    """Run deterministic tests + harness checks inside a ticket worktree before merging to epic/<slug>."""
    target_raw = str(mission.get("worktree_path") or mission.get("repo") or "").strip()
    wt_path = pathlib.Path(target_raw).expanduser() if target_raw else pathlib.Path(".")
    if runner is not None:
        return _run_custom_gate(wt_path, mission, runner)
    cmds = detect_per_ticket_gate_commands(wt_path, mission)
    if not cmds:
        return {
            "passed": False,
            "fallback_verify_pending": True,
            "commands": [],
            "results": [],
            "summary": "no_deterministic_suite_detected",
        }
    cmd_strs = [" ".join(c) for c in cmds]
    results = []
    for cmd in cmds:
        res = _exec_gate_cmd(wt_path, cmd, timeout_sec)
        results.append(res)
        if not res["passed"]:
            return {"passed": False, "commands": cmd_strs, "results": results, "summary": f"FAIL ({res['cmd']} rc={res['returncode']}): {res['tail'][:240]}"}
    return {"passed": True, "commands": cmd_strs, "results": results, "summary": f"PASS ({len(results)} deterministic check(s))"}
