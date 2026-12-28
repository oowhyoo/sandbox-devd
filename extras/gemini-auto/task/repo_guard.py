import pathlib
import re
from typing import Optional

from swarm.git_ops import SwarmGitError, create_task_worktree, ensure_git_repo, prune_worktree, run_git

GUARDRAIL_CONFIGS = (
    "ops/verify-harness.sh",
    "ops/hooks",
    "ops/harnesscheck",
    "ops/norn_oob_probe.py",
    "extras/gemini-auto/ops/norn_oob_probe.py",
    "ops/immutable_evaluators.sha256",
    "extras/gemini-auto/ops/immutable_evaluators.sha256",
    "task/meta_efficacy.py",
    "extras/gemini-auto/task/meta_efficacy.py",
    ".claude/settings.json",
    ".github/workflows/harness.yml",
)
_BASE_REF_CANDIDATES = ("main", "master", "origin/main", "origin/master")
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slugify(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", str(raw or "").strip()).strip("-.").lower()
    return cleaned or "mission"


def _parse_porcelain(output: str) -> tuple:
    staged, unstaged, untracked = [], [], []
    for line in output.splitlines():
        if len(line) < 4:
            continue
        idx_st, wt_st, rel = line[0], line[1], line[3:]
        if idx_st == "?" and wt_st == "?":
            untracked.append(rel)
            continue
        if idx_st not in (" ", "?"):
            staged.append(rel)
        if wt_st not in (" ", "?"):
            unstaged.append(rel)
    return staged, unstaged, untracked


def _resolve_merge_base(git_root: pathlib.Path) -> tuple:
    for cand in _BASE_REF_CANDIDATES:
        chk = run_git(git_root, ["rev-parse", "--verify", "--quiet", cand], check=False)
        if chk.returncode != 0:
            continue
        mb = run_git(git_root, ["merge-base", "HEAD", cand], check=False)
        if mb.returncode == 0 and mb.stdout.strip():
            return cand, mb.stdout.strip()
        return cand, chk.stdout.strip()
    return "", ""


def _collect_diff_names(*outputs: str) -> list:
    return sorted({
        line.strip()
        for out in outputs
        for line in out.splitlines()
        if line.strip()
    })


def _detect_harness_drift(git_root: pathlib.Path) -> dict:
    empty = {
        "commit_blocked": False,
        "commit_deferred": False,
        "commit_block_reason": "",
        "merge_base_ref": "",
        "merge_base_sha": "",
        "local_main_sha": "",
        "harness_drift_files": [],
        "harness_working_tree_modified": False,
        "harness_working_tree_files": [],
    }
    harness_sh = git_root / "ops" / "verify-harness.sh"
    if not harness_sh.is_file():
        return empty
    ci_scoped_lock = "GITHUB_ACTIONS" in harness_sh.read_text(encoding="utf-8", errors="ignore")
    base_ref, mb_sha = _resolve_merge_base(git_root)
    if not mb_sha:
        return empty
    diff_mb = run_git(git_root, ["diff", "--name-only", mb_sha, "--", *GUARDRAIL_CONFIGS], check=False)
    diff_idx = run_git(git_root, ["diff", "--cached", "--name-only", "--", *GUARDRAIL_CONFIGS], check=False)
    diff_wt = run_git(git_root, ["diff", "--name-only", "--", *GUARDRAIL_CONFIGS], check=False)
    wt_files = _collect_diff_names(diff_idx.stdout, diff_wt.stdout)
    drift = wt_files if ci_scoped_lock else _collect_diff_names(diff_mb.stdout, diff_idx.stdout, diff_wt.stdout)
    local_main = run_git(git_root, ["rev-parse", "--short", "--verify", "--quiet", "main"], check=False)
    local_main_sha = local_main.stdout.strip() if local_main.returncode == 0 else ""
    wt_mod = bool(wt_files)
    blocked = wt_mod if ci_scoped_lock else bool(drift)
    reason = "harness_working_tree_tampered" if wt_mod else ("harness_guardrail_merge_base_drift" if blocked else "")
    return {
        "commit_blocked": blocked,
        "commit_deferred": False,
        "commit_block_reason": reason,
        "merge_base_ref": base_ref,
        "merge_base_sha": mb_sha[:7],
        "local_main_sha": local_main_sha,
        "harness_drift_files": drift,
        "harness_working_tree_modified": wt_mod,
        "harness_working_tree_files": wt_files,
    }


def _non_git_state(repo_raw: str) -> dict:
    return {
        "repo": str(repo_raw or ""),
        "git_root": "",
        "rel_subdir": "",
        "is_git": False,
        "branch": "",
        "head_sha": "",
        "dirty": False,
        "staged_files": [],
        "unstaged_files": [],
        "untracked_files": [],
        "staged_count": 0,
        "unstaged_count": 0,
        "untracked_count": 0,
        "commit_blocked": False,
        "commit_deferred": False,
        "commit_block_reason": "",
        "merge_base_ref": "",
        "merge_base_sha": "",
        "local_main_sha": "",
        "harness_drift_files": [],
        "harness_working_tree_modified": False,
        "harness_working_tree_files": [],
    }


def inspect_repo_state(repo_raw: str) -> dict:
    raw = str(repo_raw or "").strip()
    if not raw:
        return _non_git_state("")
    cand = pathlib.Path(raw).expanduser()
    try:
        git_root = ensure_git_repo(cand)
    except SwarmGitError:
        return _non_git_state(raw)
    resolved = cand.resolve()
    try:
        rel_subdir = str(resolved.relative_to(git_root))
        if rel_subdir == ".":
            rel_subdir = ""
    except ValueError:
        rel_subdir = ""
    sym = run_git(git_root, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    branch = sym.stdout.strip() if sym.returncode == 0 else "DETACHED"
    head = run_git(git_root, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip()
    porcelain = run_git(git_root, ["status", "--porcelain"], check=False).stdout
    staged, unstaged, untracked = _parse_porcelain(porcelain)
    drift = _detect_harness_drift(git_root)
    return {
        "repo": raw,
        "git_root": str(git_root),
        "rel_subdir": rel_subdir,
        "is_git": True,
        "branch": branch,
        "head_sha": head,
        "dirty": bool(staged or unstaged),
        "staged_files": staged,
        "unstaged_files": unstaged,
        "untracked_files": untracked,
        "staged_count": len(staged),
        "unstaged_count": len(unstaged),
        "untracked_count": len(untracked),
        **drift,
    }


def _parse_opt_bool(raw: object) -> Optional[bool]:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if not val:
            return None
        if val in ("0", "false", "no", "off", "none", "direct", "shared"):
            return False
        return True
    return bool(raw)


_MERGE_STEP_KINDS = frozenset({"merge", "integrate", "shared_checkout"})


def is_merge_or_shared_step(mission: Optional[dict] = None) -> bool:
    m = mission if isinstance(mission, dict) else {}
    step_kind = str(m.get("step_kind") or m.get("phase") or "").strip().lower()
    return bool(m.get("merge_step") or m.get("shared_checkout") or step_kind in _MERGE_STEP_KINDS)


def should_use_worktree(
    state: dict,
    cfg: Optional[dict] = None,
    mission: Optional[dict] = None,
) -> bool:
    if not state.get("is_git"):
        return False
    m = mission if isinstance(mission, dict) else {}
    c = cfg if isinstance(cfg, dict) else {}
    if is_merge_or_shared_step(m):
        return False
    m_wt = _parse_opt_bool(m.get("worktree"))
    if m_wt is not None:
        return m_wt
    if str(m.get("integration_branch") or "").strip():
        return True
    if m.get("worktree_path") or m.get("worktree_branch"):
        return True
    if m.get("read_only"):
        return False
    c_wt = _parse_opt_bool(c.get("use_worktrees"))
    if c_wt is not None:
        return c_wt
    if m.get("expected_branch") or c.get("expected_branch"):
        return False
    return not bool(state.get("commit_blocked"))


def ensure_epic_branch(
    repo_raw: str,
    integration_branch: str,
    base_ref: str = "HEAD",
) -> dict:
    """Create or reuse an isolated epic/<id> branch without checking it out in the primary tree."""
    branch = str(integration_branch or "").strip()
    if not branch:
        raise SwarmGitError("ERR_INVALID_BRANCH", "integration_branch must be non-empty", exit_code=2)
    git_root = ensure_git_repo(pathlib.Path(repo_raw))
    ref = f"refs/heads/{branch}"
    chk = run_git(git_root, ["rev-parse", "--verify", "--quiet", ref], check=False)
    if chk.returncode == 0 and chk.stdout.strip():
        return {"git_root": str(git_root), "branch": branch, "sha": chk.stdout.strip(), "created": False}
    base_sha = run_git(git_root, ["rev-parse", base_ref]).stdout.strip()
    run_git(git_root, ["branch", branch, base_sha])
    return {"git_root": str(git_root), "branch": branch, "sha": base_sha, "created": True}


def prepare_mission_worktree(
    repo_raw: str,
    mission_id: str,
    worktree_root: pathlib.Path,
    base_branch: str = "",
) -> Optional[dict]:
    state = inspect_repo_state(repo_raw)
    if not state["is_git"]:
        return None
    git_root = pathlib.Path(state["git_root"])
    slug = _slugify(mission_id)
    wt_dir = (worktree_root / f"{git_root.name}-{slug}").resolve()
    branch = f"mission/{slug}"
    base = str(base_branch or "").strip()
    base_sha = ""
    if base:
        base_sha = ensure_epic_branch(repo_raw, base)["sha"]
    if not (wt_dir / ".git").exists():
        start_sha = base_sha or run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
        create_task_worktree(git_root, wt_dir, branch, start_sha)
    target_path = (wt_dir / state["rel_subdir"]).resolve() if state["rel_subdir"] else wt_dir
    out = {
        "git_root": str(git_root),
        "worktree_path": str(wt_dir),
        "target_path": str(target_path),
        "branch": branch,
        "dirty_main_checkout": bool(state.get("dirty")),
    }
    if base:
        out["base_branch"] = base
        out["base_sha"] = base_sha[:7]
    return out


def cleanup_clean_worktree(repo_raw: str, worktree_path: str) -> bool:
    wt = pathlib.Path(str(worktree_path or "")).expanduser()
    if not worktree_path or not wt.exists():
        return False
    st = run_git(wt, ["status", "--porcelain"], check=False)
    if st.returncode != 0 or st.stdout.strip():
        return False
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_raw))
    except SwarmGitError:
        return False
    prune_worktree(git_root, wt)
    return True


def _find_secondary_branch_worktree(git_root: pathlib.Path, branch: str) -> Optional[pathlib.Path]:
    proc = run_git(git_root, ["worktree", "list", "--porcelain"], check=False)
    if proc.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch}"
    root_resolved = git_root.resolve()
    cur: Optional[pathlib.Path] = None
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line.startswith("worktree "):
            cur = pathlib.Path(line[len("worktree "):].strip())
        elif line == f"branch {target_ref}" and cur is not None and cur.resolve() != root_resolved:
            return cur
        elif not line:
            cur = None
    return None


def release_epic_initializer_worktree(repo_raw: str, integration_branch: str, init_wt_path: str = "") -> bool:
    """Cleanly release a finished Epic initializer worktree on PLANNING -> RUNNING."""
    if not repo_raw:
        return False
    if init_wt_path and cleanup_clean_worktree(repo_raw, init_wt_path):
        return True
    if not integration_branch:
        return False
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_raw))
    except SwarmGitError:
        return False
    holder = _find_secondary_branch_worktree(git_root, integration_branch)
    return cleanup_clean_worktree(repo_raw, str(holder)) if holder is not None else False
