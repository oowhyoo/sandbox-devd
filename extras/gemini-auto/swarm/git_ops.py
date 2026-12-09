import hashlib
import os
import pathlib
import shutil
import subprocess
import tempfile
from typing import Optional


class SwarmGitError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


def run_git(cwd: pathlib.Path, args: list, env: Optional[dict] = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise SwarmGitError("ERR_GIT_CMD", f"git {' '.join(args)} failed: {detail}")
    return proc


def ensure_git_repo(path: pathlib.Path) -> pathlib.Path:
    cand = pathlib.Path(path).expanduser().resolve()
    if not cand.exists():
        raise SwarmGitError("ERR_NOT_GIT_REPO", f"path does not exist: {cand}", exit_code=2)
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cand if cand.is_dir() else cand.parent),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise SwarmGitError("ERR_NOT_GIT_REPO", f"not a git repository: {cand}", exit_code=2)
    return pathlib.Path(proc.stdout.strip()).resolve()


def compute_tracked_status_digest(repo: pathlib.Path) -> str:
    head = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip().encode("utf-8")
    diff_proc = subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=str(repo), capture_output=True)
    h = hashlib.sha256()
    h.update(head + b"\n")
    h.update(diff_proc.stdout)
    return h.hexdigest()


def tracked_modified_paths(repo: pathlib.Path) -> set:
    proc = run_git(repo, ["diff", "--name-only", "HEAD"])
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def snapshot_dirty_baseline(repo: pathlib.Path, run_id: str) -> dict:
    orig_head = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    sym = run_git(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    target_branch = sym.stdout.strip() if sym.returncode == 0 else ""
    diff_check = subprocess.run(["git", "diff", "--quiet", "HEAD"], cwd=str(repo))
    staged_check = subprocess.run(["git", "diff", "--cached", "--quiet", "HEAD"], cwd=str(repo))
    if diff_check.returncode == 0 and staged_check.returncode == 0:
        return {
            "orig_head_sha": orig_head,
            "baseline_sha": orig_head,
            "has_dirty_baseline": False,
            "target_branch": target_branch,
        }
    git_dir = pathlib.Path(run_git(repo, ["rev-parse", "--git-dir"]).stdout.strip())
    if not git_dir.is_absolute():
        git_dir = (repo / git_dir).resolve()
    src_index = git_dir / "index"
    fd, tmp_idx_str = tempfile.mkstemp(prefix="gswarm-idx-")
    os.close(fd)
    tmp_idx = pathlib.Path(tmp_idx_str)
    try:
        if src_index.exists():
            shutil.copy2(src_index, tmp_idx)
        env = {**os.environ, "GIT_INDEX_FILE": str(tmp_idx)}
        run_git(repo, ["add", "-u"], env=env)
        tree_sha = run_git(repo, ["write-tree"], env=env).stdout.strip()
        commit_sha = run_git(repo, ["commit-tree", tree_sha, "-p", orig_head, "-m", f"swarm-baseline:{run_id}"], env=env).stdout.strip()
    finally:
        try:
            tmp_idx.unlink()
        except OSError:
            pass
    return {
        "orig_head_sha": orig_head,
        "baseline_sha": commit_sha,
        "has_dirty_baseline": True,
        "target_branch": target_branch,
    }


def _ensure_swarm_excluded(wt_dir: pathlib.Path) -> None:
    git_dir_raw = run_git(wt_dir, ["rev-parse", "--git-common-dir"]).stdout.strip()
    git_dir = pathlib.Path(git_dir_raw)
    if not git_dir.is_absolute():
        git_dir = (wt_dir / git_dir).resolve()
    info_dir = git_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    excl = info_dir / "exclude"
    existing = excl.read_text(encoding="utf-8") if excl.exists() else ""
    if ".swarm/" not in existing.splitlines():
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        excl.write_text(f"{existing}{prefix}.swarm/\n", encoding="utf-8")


def create_task_worktree(repo: pathlib.Path, wt_dir: pathlib.Path, branch: str, start_sha: str) -> None:
    if wt_dir.exists():
        prune_worktree(repo, wt_dir)
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["worktree", "add", "-B", branch, str(wt_dir), start_sha])
    _ensure_swarm_excluded(wt_dir)


def ensure_git_identity_env() -> dict:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "gswarm")
    env.setdefault("GIT_AUTHOR_EMAIL", "gswarm@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "gswarm")
    env.setdefault("GIT_COMMITTER_EMAIL", "gswarm@localhost")
    return env


def auto_commit_stray_edits(wt_dir: pathlib.Path, task_id: str) -> str:
    _ensure_swarm_excluded(wt_dir)
    st = run_git(wt_dir, ["status", "--porcelain"]).stdout.strip()
    if st:
        run_git(wt_dir, ["add", "-A"])
        st_after = run_git(wt_dir, ["status", "--porcelain"]).stdout.strip()
        if st_after:
            run_git(wt_dir, ["commit", "-m", f"chore(swarm): auto-commit remaining edits for {task_id}"], env=ensure_git_identity_env())
    return run_git(wt_dir, ["rev-parse", "HEAD"]).stdout.strip()


def prune_worktree(repo: pathlib.Path, wt_dir: pathlib.Path, branch: str = "", delete_branch: bool = False) -> None:
    if wt_dir.exists():
        run_git(repo, ["worktree", "remove", "--force", str(wt_dir)], check=False)
        if wt_dir.exists():
            shutil.rmtree(wt_dir, ignore_errors=True)
    run_git(repo, ["worktree", "prune"], check=False)
    if delete_branch and branch:
        run_git(repo, ["branch", "-D", branch], check=False)
