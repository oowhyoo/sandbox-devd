"""Safe post-verification Integrator for isolated worktree missions."""

import json
import pathlib
import shutil
import tempfile
from typing import Optional

from swarm.git_ops import SwarmGitError, ensure_git_identity_env, ensure_git_repo, prune_worktree, run_git
from task.ci_watch import record_pending_push, record_push_failure
from task.repo_guard import GUARDRAIL_CONFIGS, cleanup_clean_worktree, ensure_epic_branch, inspect_repo_state
from task.runtime_sync import maybe_sync_local_runtime
from task.store import utc_now_iso

_MAX_REPORTED_FILES = 50
DEFAULT_MAX_REPAIR_ROUNDS = 2
_REPAIRABLE_CONFLICT_REASONS = frozenset({"cherry_pick_conflict", "fast_forward_failed"})
_REPAIRABLE_HARNESS_REASONS = frozenset({"harness_gate_failed"})
REPAIRABLE_INTEGRATION_REASONS = _REPAIRABLE_CONFLICT_REASONS | _REPAIRABLE_HARNESS_REASONS


def _build_repair_instructions(target: dict, int_res: dict, target_branch: str, head_sha: str) -> str:
    reason = str(int_res.get("reason") or "").strip()
    wt_branch = str(target.get("worktree_branch") or "mission branch").strip()
    head_label = f"{target_branch} ({head_sha})" if head_sha else target_branch
    if reason in _REPAIRABLE_CONFLICT_REASONS:
        c_files = ", ".join(str(f) for f in (int_res.get("conflicts") or [])[:6]) or "conflicting files"
        return (
            f"Integration into {head_label} hit {reason} on {c_files}. "
            f"Rebase or merge current {target_branch} into {wt_branch}, resolve all conflicts cleanly, "
            f"re-run tests and ./ops/verify-harness.sh, commit on {wt_branch}, and re-run gtask mission done."
        )
    err = str(int_res.get("error") or (int_res.get("primary_commit") or {}).get("error") or reason).strip()[:240]
    return (
        f"Integration against {head_label} hit {reason} ({err}). "
        f"Rebase onto current {target_branch} in {wt_branch}, fix the failing harness gate so "
        f"./ops/verify-harness.sh passes cleanly, commit on {wt_branch}, and re-run gtask mission done."
    )


def _repair_metadata(target: dict, int_res: dict) -> tuple:
    pc = int_res.get("primary_commit") if isinstance(int_res.get("primary_commit"), dict) else {}
    target_branch = str(target.get("integration_branch") or int_res.get("primary_branch") or "HEAD").strip()
    head_sha = str(int_res.get("primary_head") or pc.get("commit_sha") or "").strip()[:12]
    err_text = str(int_res.get("error") or pc.get("error") or "")[:300]
    return target_branch, head_sha, list(int_res.get("conflicts") or []), err_text


def _apply_repair_requeue_fields(target: dict, int_res: dict, meta: dict, notes: str) -> None:
    reason, next_round, limit = meta["reason"], meta["round"], meta["max_rounds"]
    target_branch, conflicts = meta["target_branch"], meta["conflicts"]
    target.update({
        "status": "PENDING",
        "verified": False,
        "needs_verification": False,
        "integration_repair_rounds": next_round,
        "merge_conflict_retries": next_round,
        "repair_context": meta,
    })
    if reason in _REPAIRABLE_CONFLICT_REASONS:
        target["conflict_context"] = {
            "integration_branch": target_branch,
            "conflicts": conflicts,
            "error": meta["error"],
            "retry": next_round,
            "recorded_at": meta["recorded_at"],
        }
    c_summary = ", ".join(conflicts[:4]) or reason
    prefix = f"Requeued for autonomous repair #{next_round}/{limit} into {target_branch} ({c_summary})"
    target["notes"] = f"{prefix}; {notes}" if notes else prefix
    int_res.update({"requeued": True, "retry": next_round, "repair_round": next_round})


def requeue_integration_repair(
    target: dict,
    int_res: dict,
    notes: str,
    now: str,
    max_rounds: int = DEFAULT_MAX_REPAIR_ROUNDS,
) -> bool:
    """Transition a mission with conflict or harness-gate integration failure back to PENDING up to max_rounds."""
    reason = str(int_res.get("reason") or "").strip()
    if reason not in REPAIRABLE_INTEGRATION_REASONS:
        return False
    limit = max(1, int(target.get("max_repair_rounds") or max_rounds))
    retries = max(int(target.get("integration_repair_rounds") or 0), int(target.get("merge_conflict_retries") or 0))
    if retries >= limit:
        int_res.update({"repair_budget_exhausted": True, "repair_rounds": retries})
        return False
    target_branch, head_sha, conflicts, err_text = _repair_metadata(target, int_res)
    meta = {
        "kind": "conflict" if reason in _REPAIRABLE_CONFLICT_REASONS else "harness_gate",
        "reason": reason,
        "target_branch": target_branch,
        "primary_head": head_sha,
        "conflicts": conflicts,
        "error": err_text,
        "round": retries + 1,
        "max_rounds": limit,
        "instructions": _build_repair_instructions(target, int_res, target_branch, head_sha),
        "recorded_at": now,
    }
    _apply_repair_requeue_fields(target, int_res, meta, notes)
    return True


DEFAULT_AUTO_PUSH_REPOS = ("sandbox-devd", "leigod-auto-pause")


def _read_optional_json(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_auto_push_repos(root: Optional[pathlib.Path] = None, opts: Optional[dict] = None) -> tuple:
    """Resolve auto_push_repos allowlist: explicit opts > missions.json > config.json > defaults."""
    cfg = opts if isinstance(opts, dict) else {}
    if isinstance(cfg.get("auto_push_repos"), (list, tuple)):
        return tuple(str(x).strip() for x in cfg["auto_push_repos"] if str(x).strip())
    if root is not None:
        root_path = pathlib.Path(root)
        mcfg = _read_optional_json(root_path / "missions.json").get("config")
        if isinstance(mcfg, dict) and isinstance(mcfg.get("auto_push_repos"), (list, tuple)):
            return tuple(str(x).strip() for x in mcfg["auto_push_repos"] if str(x).strip())
        gcfg = _read_optional_json(root_path / "config.json")
        if isinstance(gcfg.get("auto_push_repos"), (list, tuple)):
            return tuple(str(x).strip() for x in gcfg["auto_push_repos"] if str(x).strip())
    return DEFAULT_AUTO_PUSH_REPOS


def _repo_in_allowlist(git_root: pathlib.Path, allowlist: tuple) -> bool:
    if not allowlist:
        return False
    resolved = str(git_root.resolve())
    name = git_root.name
    for item in allowlist:
        if item == name or item == resolved:
            return True
    return False


def _has_origin_and_upstream(git_root: pathlib.Path) -> tuple:
    orig = run_git(git_root, ["remote", "get-url", "origin"], check=False)
    if orig.returncode != 0 or not orig.stdout.strip():
        return False, False
    up = run_git(git_root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], check=False)
    return True, (up.returncode == 0 and bool(up.stdout.strip()))


def maybe_auto_push(
    git_root: pathlib.Path,
    repo_raw: str,
    mission: dict,
    primary_branch: str,
    opts: Optional[dict] = None,
) -> dict:
    """Non-force git push origin HEAD for allowlisted repos after clean primary integration."""
    cfg = opts if isinstance(opts, dict) else {}
    state_root = pathlib.Path(cfg["root"]) if cfg.get("root") else None
    allowlist = load_auto_push_repos(root=state_root, opts=cfg)
    if not _repo_in_allowlist(git_root, allowlist):
        return {"status": "SKIPPED", "reason": "not_in_allowlist"}
    if not primary_branch or primary_branch == "DETACHED":
        return {"status": "SKIPPED", "reason": "detached_head"}
    if inspect_repo_state(repo_raw).get("dirty"):
        return {"status": "SKIPPED", "reason": "primary_checkout_dirty"}
    has_origin, has_upstream = _has_origin_and_upstream(git_root)
    if not has_origin:
        return {"status": "SKIPPED", "reason": "no_origin"}
    sha = run_git(git_root, ["rev-parse", "HEAD"], check=False).stdout.strip()
    args = ["push", "origin", "HEAD"] if has_upstream else ["push", "-u", "origin", "HEAD"]
    proc = run_git(git_root, args, check=False)
    now = utc_now_iso()
    mid = str(mission.get("id") or "").strip()
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "git push failed").strip()[-400:]
        if state_root is not None:
            record_push_failure(state_root, {
                "repo": str(git_root), "repo_name": git_root.name, "mission_id": mid,
                "branch": primary_branch, "sha": sha, "error": err, "failed_at": now,
            })
        return {"status": "FAILED", "branch": primary_branch, "sha": sha, "error": err, "failed_at": now}
    if state_root is not None:
        record_pending_push(state_root, {
            "repo": str(git_root), "repo_name": git_root.name, "mission_id": mid,
            "pushed_sha": sha, "branch": primary_branch, "pushed_at": now,
        })
    return {
        "status": "PUSHED",
        "pushed_sha": sha,
        "branch": primary_branch,
        "pushed_at": now,
        "ci_status": "PENDING",
        "upstream_set": not has_upstream,
    }


def touches_guarded_harness_files(changed_files: list) -> list:
    hits = []
    for raw in changed_files or []:
        rel = str(raw or "").strip().lstrip("./")
        if not rel:
            continue
        for guard in GUARDRAIL_CONFIGS:
            prefix = guard.rstrip("/")
            if rel == prefix or rel.startswith(prefix + "/"):
                hits.append(rel)
                break
    return sorted(set(hits))


def _diff_summary_and_files(git_root: pathlib.Path, base_sha: str, branch_head: str) -> tuple:
    names_proc = run_git(git_root, ["diff", "--name-only", base_sha, branch_head], check=False)
    changed = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
    stat_proc = run_git(git_root, ["diff", "--stat", base_sha, branch_head], check=False)
    summary = stat_proc.stdout.strip()
    return summary, changed


VERIFICATION_SIDE_EFFECT_FILES = frozenset({
    "uv.lock",
    "package-lock.json",
    "Cargo.lock",
    "poetry.lock",
    "pnpm-lock.yaml",
    "yarn.lock",
    "go.sum",
    ".coverage",
    "coverage.xml",
    ".pytest_cache",
})


def _worktree_is_dirty(wt_path: str) -> bool:
    wt = pathlib.Path(str(wt_path or "")).expanduser()
    if not wt_path or not wt.exists():
        return False
    proc = run_git(wt, ["status", "--porcelain"], check=False)
    return proc.returncode != 0 or bool(proc.stdout.strip())


def _is_verification_side_effect_path(rel_path: str) -> bool:
    norm = str(rel_path or "").strip().replace("\\", "/").strip("/")
    if not norm or " -> " in norm:
        return False
    return pathlib.PurePosixPath(norm).name in VERIFICATION_SIDE_EFFECT_FILES


def _parse_dirty_worktree_entries(porcelain: str) -> tuple:
    tracked, untracked = [], []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        idx_st, wt_st, rel = line[0], line[1], line[3:].strip()
        if rel.startswith("\"") and rel.endswith("\"") and len(rel) >= 2:
            rel = rel[1:-1]
        if idx_st == "?" and wt_st == "?":
            untracked.append(rel)
        else:
            tracked.append(rel)
    return tracked, untracked


def _remove_untracked_side_effect(wt_root: pathlib.Path, rel_path: str) -> bool:
    target = (wt_root / rel_path).resolve()
    root_resolved = wt_root.resolve()
    if root_resolved != target and root_resolved not in target.parents:
        return False
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()
    if target.exists() or target.is_symlink():
        target.unlink(missing_ok=True)
        return not target.exists()
    return True


def _all_dirty_are_reselectable_side_effects(all_dirty: list, committed_files: Optional[list]) -> bool:
    committed = {str(p).strip().replace("\\", "/").removeprefix("./") for p in (committed_files or ()) if str(p).strip()}
    for rel in all_dirty:
        norm = rel.replace("\\", "/").removeprefix("./").rstrip("/")
        if not _is_verification_side_effect_path(norm) or norm in committed:
            return False
    return bool(all_dirty)


def _revert_worktree_entries(wt: pathlib.Path, tracked: list, untracked: list) -> None:
    if tracked:
        chk = run_git(wt, ["checkout", "HEAD", "--", *tracked], check=False)
        if chk.returncode != 0:
            run_git(wt, ["checkout", "--", *tracked], check=False)
    for rel in untracked:
        _remove_untracked_side_effect(wt, rel)


def auto_revert_verification_side_effects(wt_path: str, committed_files: Optional[list] = None) -> list:
    """Revert dirty worktree files only if ALL are known verification side-effects not in mission commits."""
    wt = pathlib.Path(str(wt_path or "")).expanduser()
    if not wt_path or not wt.exists():
        return []
    proc = run_git(wt, ["status", "--porcelain"], check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    tracked, untracked = _parse_dirty_worktree_entries(proc.stdout)
    all_dirty = tracked + untracked
    if not _all_dirty_are_reselectable_side_effects(all_dirty, committed_files):
        return []
    _revert_worktree_entries(wt, tracked, untracked)
    return sorted(all_dirty) if not _worktree_is_dirty(wt_path) else []


def _clean_worktree_or_dirty(wt_path: str, committed_files: list, base_meta: dict) -> bool:
    if not _worktree_is_dirty(wt_path):
        return False
    reverted = auto_revert_verification_side_effects(wt_path, committed_files)
    if reverted:
        base_meta["auto_reverted_side_effects"] = reverted
    return _worktree_is_dirty(wt_path)


def _needs_merge_result(
    mission: dict,
    primary_branch: str,
    reason: str,
    details: Optional[dict] = None,
) -> dict:
    out = {
        "status": "NEEDS_MERGE",
        "reason": reason,
        "branch": str(mission.get("worktree_branch") or "").strip(),
        "worktree_path": str(mission.get("worktree_path") or "").strip(),
        "primary_branch": primary_branch,
        "checked_at": utc_now_iso(),
    }
    if details:
        out.update(details)
    return out


def _abort_cherry_pick(git_root: pathlib.Path, primary_head: str) -> list:
    conf_proc = run_git(git_root, ["diff", "--name-only", "--diff-filter=U"], check=False)
    conflicts = [line.strip() for line in conf_proc.stdout.splitlines() if line.strip()]
    run_git(git_root, ["cherry-pick", "--abort"], check=False)
    cur = run_git(git_root, ["rev-parse", "HEAD"], check=False).stdout.strip()
    if primary_head and cur and cur != primary_head:
        run_git(git_root, ["reset", "--hard", primary_head], check=False)
    return conflicts


def _git_integration_env(allow_guarded: bool) -> dict:
    env = ensure_git_identity_env()
    if allow_guarded:
        env = {**env, "ALLOW_HARNESS_CONFIG_EDIT": "1"}
    return env


def _try_integrate_commits(
    git_root: pathlib.Path,
    primary_head: str,
    branch: str,
    merge_base: str,
    allow_guarded: bool = False,
) -> tuple:
    git_env = _git_integration_env(allow_guarded)
    anc = run_git(git_root, ["merge-base", "--is-ancestor", primary_head, branch], check=False)
    if anc.returncode == 0:
        ff = run_git(git_root, ["merge", "--ff-only", branch], env=git_env, check=False)
        if ff.returncode == 0:
            sha = run_git(git_root, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip()
            return True, "fast_forward", {"integrated_sha": sha}
        return False, "fast_forward_failed", {"error": (ff.stderr or ff.stdout or "").strip()[-400:]}
    rev = run_git(git_root, ["rev-list", "--reverse", f"{merge_base}..{branch}"], check=False)
    commits = [c.strip() for c in rev.stdout.splitlines() if c.strip()]
    if not commits:
        return True, "no_changes", {"integrated_sha": primary_head[:7]}
    cp = run_git(git_root, ["cherry-pick", *commits], env=git_env, check=False)
    if cp.returncode == 0:
        sha = run_git(git_root, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip()
        return True, "cherry_pick", {"integrated_sha": sha}
    conflicts = _abort_cherry_pick(git_root, primary_head)
    err = (cp.stderr or cp.stdout or "").strip()[-400:]
    return False, "cherry_pick_conflict", {"conflicts": conflicts, "error": err, "primary_head": primary_head[:12]}


def _check_primary_safety(primary_state: dict, changed_files: list) -> tuple:
    branch = str(primary_state.get("branch") or "")
    if not branch or branch == "DETACHED":
        return "primary_detached_head", {}
    if primary_state.get("harness_working_tree_modified"):
        return "primary_harness_tampered", {"harness_files": list(primary_state.get("harness_working_tree_files") or [])}
    if primary_state.get("dirty"):
        dirty = sorted(set((primary_state.get("staged_files") or []) + (primary_state.get("unstaged_files") or [])))
        return "primary_checkout_dirty", {"dirty_files": dirty[:_MAX_REPORTED_FILES]}
    untracked = set(primary_state.get("untracked_files") or [])
    collisions = sorted(untracked & set(changed_files))
    if collisions:
        return "primary_untracked_collision", {"collisions": collisions[:_MAX_REPORTED_FILES]}
    return "", {}


def _resolve_branch_diff(git_root: pathlib.Path, branch: str) -> tuple:
    br_proc = run_git(git_root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
    if br_proc.returncode != 0 or not br_proc.stdout.strip():
        return None, "", "", "", []
    branch_head = br_proc.stdout.strip()
    primary_head = run_git(git_root, ["rev-parse", "HEAD"], check=False).stdout.strip()
    mb_proc = run_git(git_root, ["merge-base", primary_head, branch_head], check=False)
    merge_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 else primary_head
    summary, changed = _diff_summary_and_files(git_root, merge_base, branch_head)
    return primary_head, branch_head, merge_base, summary, changed


def _preflight_integration(
    mission: dict,
    primary_state: dict,
    base_meta: dict,
    changed: list,
) -> Optional[dict]:
    primary_branch = str(primary_state.get("branch") or "")
    if _clean_worktree_or_dirty(str(mission.get("worktree_path") or ""), changed, base_meta):
        return _needs_merge_result(mission, primary_branch, "worktree_uncommitted_changes", base_meta)
    guarded = touches_guarded_harness_files(changed)
    if guarded and not bool(mission.get("allow_guarded")):
        return _needs_merge_result(mission, primary_branch, "guarded_harness_files_touched", {**base_meta, "guarded_files": guarded})
    unsafe_reason, unsafe_extra = _check_primary_safety(primary_state, changed)
    if unsafe_reason:
        return _needs_merge_result(mission, primary_branch, unsafe_reason, {**base_meta, **unsafe_extra})
    return None


def _count_ahead(git_root: pathlib.Path, merge_base: str, branch_head: str) -> int:
    ahead_raw = run_git(git_root, ["rev-list", "--count", f"{merge_base}..{branch_head}"], check=False).stdout.strip()
    return int(ahead_raw) if ahead_raw.isdigit() else 0


def _finalize_integrated(repo_raw: str, mission: dict, primary_branch: str, payload: dict) -> dict:
    wt_path = str(mission.get("worktree_path", "")).strip()
    cleaned = cleanup_clean_worktree(repo_raw, wt_path) if wt_path else False
    return {
        "status": "INTEGRATED",
        "branch": str(mission.get("worktree_branch", "")).strip(),
        "primary_branch": primary_branch,
        "worktree_cleaned": cleaned,
        "integrated_at": utc_now_iso(),
        **payload,
    }


def _finalize_no_changes(repo_raw: str, mission: dict, primary_branch: str, payload: dict) -> dict:
    wt_path = str(mission.get("worktree_path", "")).strip()
    cleaned = cleanup_clean_worktree(repo_raw, wt_path) if wt_path else False
    return {
        "status": "NO_CHANGES",
        "branch": str(mission.get("worktree_branch", "")).strip(),
        "primary_branch": primary_branch,
        "worktree_cleaned": cleaned,
        **payload,
    }


def _resolve_epic_diff(git_root: pathlib.Path, target_head: str, branch: str) -> tuple:
    br_proc = run_git(git_root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
    if br_proc.returncode != 0 or not br_proc.stdout.strip():
        return "", "", "", []
    branch_head = br_proc.stdout.strip()
    mb_proc = run_git(git_root, ["merge-base", target_head, branch_head], check=False)
    merge_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 else target_head
    summary, changed = _diff_summary_and_files(git_root, merge_base, branch_head)
    return branch_head, merge_base, summary, changed


def _find_branch_worktree(git_root: pathlib.Path, branch: str) -> Optional[pathlib.Path]:
    proc = run_git(git_root, ["worktree", "list", "--porcelain"], check=False)
    if proc.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch}"
    root_resolved = git_root.resolve()
    cur_path: Optional[pathlib.Path] = None
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line.startswith("worktree "):
            cur_path = pathlib.Path(line[len("worktree "):].strip())
        elif line == f"branch {target_ref}" and cur_path is not None:
            if cur_path.resolve() != root_resolved:
                return cur_path
        elif not line:
            cur_path = None
    return None


def _integrate_in_ephemeral_worktree(
    git_root: pathlib.Path,
    integration_branch: str,
    target_head: str,
    branch_spec: tuple,
) -> tuple:
    branch, merge_base, allow_guarded = branch_spec
    holder = _find_branch_worktree(git_root, integration_branch)
    if holder is not None:
        if holder.is_dir():
            st = run_git(holder, ["status", "--porcelain"], check=False)
            if st.returncode != 0 or st.stdout.strip():
                return False, "integration_branch_worktree_dirty", {"worktree_path": str(holder)}
            return _try_integrate_commits(holder, target_head, branch, merge_base, allow_guarded=allow_guarded)
        run_git(git_root, ["worktree", "prune"], check=False)
    tmp_parent = pathlib.Path(tempfile.mkdtemp(prefix="norn-epic-int-"))
    tmp_wt = tmp_parent / "wt"
    try:
        add = run_git(git_root, ["worktree", "add", str(tmp_wt), integration_branch], check=False)
        if add.returncode != 0:
            err = (add.stderr or add.stdout or "").strip()[-400:]
            return False, "ephemeral_worktree_failed", {"error": err}
        return _try_integrate_commits(tmp_wt, target_head, branch, merge_base, allow_guarded=allow_guarded)
    finally:
        prune_worktree(git_root, tmp_wt)
        shutil.rmtree(tmp_parent, ignore_errors=True)


def _integrate_into_epic_branch(
    git_root: pathlib.Path,
    repo_raw: str,
    mission: dict,
    integration_branch: str,
) -> dict:
    branch = str(mission.get("worktree_branch", "")).strip()
    primary_state = inspect_repo_state(repo_raw)
    primary_branch = str(primary_state.get("branch", ""))
    if primary_branch == integration_branch:
        return _needs_merge_result(mission, primary_branch, "integration_branch_checked_out_in_primary", {"integration_branch": integration_branch})
    target_head = ensure_epic_branch(repo_raw, integration_branch)["sha"]
    branch_head, merge_base, summary, changed = _resolve_epic_diff(git_root, target_head, branch)
    if not branch_head:
        return _needs_merge_result(mission, primary_branch, "branch_not_found", {"integration_branch": integration_branch})
    commit_count = _count_ahead(git_root, merge_base, branch_head)
    base_meta = {
        "integration_branch": integration_branch,
        "commit_count": commit_count,
        "diff_summary": summary,
        "changed_files": changed[:_MAX_REPORTED_FILES],
    }
    wt_dirty = _clean_worktree_or_dirty(str(mission.get("worktree_path", "")), changed, base_meta)
    if commit_count == 0 and not wt_dirty:
        return _finalize_no_changes(repo_raw, mission, primary_branch, {"integrated_sha": target_head[:7], **base_meta})
    if wt_dirty:
        return _needs_merge_result(mission, primary_branch, "worktree_uncommitted_changes", base_meta)
    allow_guarded = bool(mission.get("allow_guarded"))
    guarded = touches_guarded_harness_files(changed)
    if guarded and not allow_guarded:
        return _needs_merge_result(mission, primary_branch, "guarded_harness_files_touched", {**base_meta, "guarded_files": guarded})
    ok, method, extra = _integrate_in_ephemeral_worktree(git_root, integration_branch, target_head, (branch, merge_base, allow_guarded))
    if not ok:
        return _needs_merge_result(mission, primary_branch, method, {**base_meta, **extra})
    return _finalize_integrated(repo_raw, mission, primary_branch, {"method": method, **base_meta, **extra})


def _retry_after_primary_commit(
    git_root: pathlib.Path,
    repo_raw: str,
    mission: dict,
    commit_opts: Optional[dict],
    push_ctx: Optional[dict] = None,
) -> dict:
    from task.primary_commit import commit_primary_checkout

    branch = str(mission.get("worktree_branch", "")).strip()
    commit_res = commit_primary_checkout(repo_raw, opts=commit_opts)
    primary_state = inspect_repo_state(repo_raw)
    primary_branch = str(primary_state.get("branch", ""))
    if commit_res.get("status") not in ("COMMITTED", "CLEAN"):
        reason = f"primary_commit_{commit_res.get('reason') or 'halted'}"
        return _needs_merge_result(mission, primary_branch, reason, {"primary_commit": commit_res})
    primary_head, branch_head, merge_base, summary, changed = _resolve_branch_diff(git_root, branch)
    if primary_head is None:
        return _needs_merge_result(mission, primary_branch, "branch_not_found", {"primary_commit": commit_res})
    commit_count = _count_ahead(git_root, merge_base, branch_head)
    base_meta = {
        "commit_count": commit_count,
        "diff_summary": summary,
        "changed_files": changed[:_MAX_REPORTED_FILES],
        "primary_commit": commit_res,
    }
    blocked = _preflight_integration(mission, primary_state, base_meta, changed)
    if blocked is not None:
        return blocked
    ok, method, extra = _try_integrate_commits(git_root, primary_head, branch, merge_base, allow_guarded=bool(mission.get("allow_guarded")))
    if not ok:
        return _needs_merge_result(mission, primary_branch, method, {**base_meta, **extra})
    return _finalize_primary_integration(
        git_root, repo_raw, mission, (primary_branch, changed, push_ctx), {"method": method, **base_meta, **extra}
    )


def _finalize_primary_integration(
    git_root: pathlib.Path,
    repo_raw: str,
    mission: dict,
    primary_ctx: tuple,
    payload: dict,
) -> dict:
    primary_branch, changed, push_ctx = primary_ctx
    res = _finalize_integrated(repo_raw, mission, primary_branch, payload)
    res["push"] = maybe_auto_push(git_root, repo_raw, mission, primary_branch, opts=push_ctx)
    sync_opts = push_ctx.get("runtime_sync_opts") if isinstance(push_ctx, dict) else None
    res["runtime_sync"] = maybe_sync_local_runtime(git_root, repo_raw, mission, changed, opts=sync_opts)
    return res


def _build_push_ctx(root: Optional[pathlib.Path], push_opts: Optional[dict]) -> dict:
    ctx = dict(push_opts) if isinstance(push_opts, dict) else {}
    if root is not None and "root" not in ctx:
        ctx["root"] = root
    return ctx


def integrate_verified_mission(
    mission: dict,
    auto_commit_primary: bool = True,
    commit_opts: Optional[dict] = None,
    root: Optional[pathlib.Path] = None,
    push_opts: Optional[dict] = None,
) -> dict:
    """Safely integrate a verified worktree mission into epic/<id> or primary branch, else NEEDS_MERGE."""
    branch = str(mission.get("worktree_branch", "")).strip()
    repo_raw = str(mission.get("repo", "")).strip()
    if not branch or not repo_raw:
        return {"status": "SKIPPED", "reason": "no_worktree_branch"}
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_raw))
    except SwarmGitError:
        return {"status": "SKIPPED", "reason": "not_git_repo"}
    integration_branch = str(mission.get("integration_branch") or "").strip()
    if integration_branch:
        return _integrate_into_epic_branch(git_root, repo_raw, mission, integration_branch)
    push_ctx = _build_push_ctx(root, push_opts)
    primary_state = inspect_repo_state(repo_raw)
    primary_branch = str(primary_state.get("branch", ""))
    primary_head, branch_head, merge_base, summary, changed = _resolve_branch_diff(git_root, branch)
    if primary_head is None:
        return _needs_merge_result(mission, primary_branch, "branch_not_found")
    commit_count = _count_ahead(git_root, merge_base, branch_head)
    base_meta = {"commit_count": commit_count, "diff_summary": summary, "changed_files": changed[:_MAX_REPORTED_FILES]}
    if commit_count == 0 and not _clean_worktree_or_dirty(str(mission.get("worktree_path", "")), changed, base_meta):
        return _finalize_no_changes(repo_raw, mission, primary_branch, {"integrated_sha": primary_head[:7], **base_meta})
    blocked = _preflight_integration(mission, primary_state, base_meta, changed)
    if blocked is not None:
        if auto_commit_primary and blocked.get("reason") == "primary_checkout_dirty":
            return _retry_after_primary_commit(git_root, repo_raw, mission, commit_opts, push_ctx=push_ctx)
        return blocked
    ok, method, extra = _try_integrate_commits(git_root, primary_head, branch, merge_base, allow_guarded=bool(mission.get("allow_guarded")))
    if not ok:
        return _needs_merge_result(mission, primary_branch, method, {**base_meta, **extra})
    return _finalize_primary_integration(
        git_root, repo_raw, mission, (primary_branch, changed, push_ctx), {"method": method, **base_meta, **extra}
    )


def cleanup_dropped_mission_worktree(repo_raw: str, worktree_path: str, branch: str) -> dict:
    """Force-remove a dropped mission's worktree and delete its mission/<id> branch."""
    out = {"worktree_removed": False, "branch_deleted": False}
    repo_str = str(repo_raw or "").strip()
    wt_str = str(worktree_path or "").strip()
    br_str = str(branch or "").strip()
    if not repo_str:
        return out
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_str))
    except SwarmGitError:
        return out
    if wt_str:
        wt_path = pathlib.Path(wt_str)
        try:
            prune_worktree(git_root, wt_path)
            out["worktree_removed"] = not wt_path.exists()
        except SwarmGitError:
            out["worktree_removed"] = False
    if br_str.startswith("mission/"):
        res = run_git(git_root, ["branch", "-D", br_str], check=False)
        out["branch_deleted"] = res.returncode == 0
    return out


def apply_routine_auto_drop(mission: dict, reason: str, now_iso: str = "") -> dict:
    """Silently transition a routine auto-generated mission to AUTO_DROPPED and clean its worktree/branch."""
    ts = str(now_iso or "").strip() or utc_now_iso()
    drop_reason = str(reason or "routine_auto_dropped").strip()
    cleanup = cleanup_dropped_mission_worktree(
        str(mission.get("repo") or ""),
        str(mission.get("worktree_path") or ""),
        str(mission.get("worktree_branch") or ""),
    )
    mission.update({
        "status": "AUTO_DROPPED",
        "dropped_at": ts,
        "drop_reason": drop_reason,
        "last_halt_reason": drop_reason,
        "needs_verification": False,
        "auto_dropped_cleanup": cleanup,
    })
    return cleanup


worktree_is_dirty = _worktree_is_dirty
