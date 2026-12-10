import pathlib
import subprocess

from swarm.git_ops import (
    SwarmGitError,
    auto_commit_stray_edits,
    compute_tracked_status_digest,
    create_task_worktree,
    ensure_git_identity_env,
    prune_worktree,
    run_git,
    snapshot_dirty_baseline,
)
from swarm.orchestrator import SwarmOrchestrator
from swarm.preflight import VERIFY_HEAD_LINES, VERIFY_TAIL_LINES, middle_out_lines


def _verified_active_tasks(manifest: dict) -> list:
    active = [manifest["tasks"][tid] for tid in manifest["task_order"] if manifest["tasks"][tid]["status"] != "CANCELED"]
    if not active:
        raise SwarmGitError("ERR_NO_ACTIVE_TASKS", "no active tasks in swarm run")
    not_green = [t["task_id"] for t in active if t["status"] != "VERIFIED"]
    if not_green:
        raise SwarmGitError("ERR_TASKS_NOT_GREEN", f"all active tasks must be VERIFIED before integrate (not green: {not_green})")
    return active


def _conflicted_files(wt_dir: pathlib.Path) -> list:
    proc = run_git(wt_dir, ["diff", "--name-only", "--diff-filter=U"], check=False)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _has_conflict_markers(path: pathlib.Path) -> bool:
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(("<<<<<<< ", ">>>>>>> ")) or line == "=======":
            return True
    return False


def _merge_branches_serially(int_wt: pathlib.Path, branches: list) -> tuple:
    env = ensure_git_identity_env()
    for idx, br in enumerate(branches):
        proc = subprocess.run(
            ["git", "merge", "--no-ff", "--no-edit", br],
            cwd=str(int_wt),
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            conflicts = _conflicted_files(int_wt)
            detail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-2000:]
            return False, branches[idx + 1:], conflicts, detail
    return True, [], [], ""


def _run_integration_verify(int_wt: pathlib.Path, verify_cmd: str) -> tuple:
    cmd = (verify_cmd or "").strip()
    if not cmd:
        return True, ""
    proc = subprocess.run(cmd, shell=True, cwd=str(int_wt), capture_output=True, text=True)
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-4000:]
    return proc.returncode == 0, out


def _build_ready_branch(repo: pathlib.Path, int_wt: pathlib.Path, manifest: dict, task_ids: list) -> str:
    run_id = manifest["run_id"]
    ready_branch = f"swarm/ready/{run_id}"
    env = ensure_git_identity_env()
    if not manifest.get("has_dirty_baseline"):
        ready_sha = run_git(int_wt, ["rev-parse", "HEAD"]).stdout.strip()
    else:
        tree_sha = run_git(int_wt, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        msg = f"feat(swarm): integrate {run_id} ({', '.join(task_ids)})"
        ready_sha = run_git(repo, ["commit-tree", tree_sha, "-p", manifest["orig_head_sha"], "-m", msg], env=env).stdout.strip()
    run_git(repo, ["branch", "-f", ready_branch, ready_sha])
    return ready_sha


def _untracked_collisions(repo: pathlib.Path, orig_sha: str, ready_sha: str) -> list:
    untracked = {
        line.strip()
        for line in run_git(repo, ["ls-files", "--others", "--exclude-standard"]).stdout.splitlines()
        if line.strip()
    }
    if not untracked:
        return []
    added = {
        line.strip()
        for line in run_git(repo, ["diff", "--name-only", orig_sha, ready_sha]).stdout.splitlines()
        if line.strip()
    }
    return sorted(untracked & added)


def _check_main_checkout_safety(repo: pathlib.Path, manifest: dict, ready_sha: str) -> tuple:
    cur_head = run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    if cur_head != manifest["orig_head_sha"]:
        return False, "head_moved_during_run", {}
    collisions = _untracked_collisions(repo, manifest["orig_head_sha"], ready_sha)
    if collisions:
        return False, f"untracked_collision:{','.join(collisions)}", {}
    cur_digest = compute_tracked_status_digest(repo)
    if cur_digest == manifest["pre_status_digest"]:
        return True, "clean_writeback", {}
    post_snap = snapshot_dirty_baseline(repo, manifest["run_id"] + "_post")
    post_sha = post_snap["baseline_sha"]
    user_delta = {
        f.strip()
        for f in run_git(repo, ["diff", "--name-only", manifest["baseline_sha"], post_sha]).stdout.splitlines()
        if f.strip()
    }
    swarm_delta = {
        f.strip()
        for f in run_git(repo, ["diff", "--name-only", manifest["baseline_sha"], ready_sha]).stdout.splitlines()
        if f.strip()
    }
    overlap = sorted(user_delta & swarm_delta)
    if overlap:
        return False, f"concurrent_overlapping_edits:{','.join(overlap)}", {}
    carry = {}
    for rel in user_delta:
        full = repo / rel
        carry[rel] = full.read_bytes() if full.exists() else None
    return True, "merged_non_overlapping_local_edits", carry


def _apply_checkout_update(repo: pathlib.Path, target_branch: str, ready_sha: str, carry_files: dict) -> None:
    if target_branch:
        run_git(repo, ["checkout", "-f", "-B", target_branch, ready_sha])
    else:
        run_git(repo, ["checkout", "-f", "--detach", ready_sha])
    for rel, raw in carry_files.items():
        dst = repo / rel
        if raw is None:
            if dst.exists():
                dst.unlink()
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw)


def _cleanup_completed_run(orch: SwarmOrchestrator, manifest: dict, int_wt: pathlib.Path, delete_ready: bool) -> None:
    repo = pathlib.Path(manifest["repo"])
    for tid in manifest["task_order"]:
        task = manifest["tasks"][tid]
        if task.get("lease_id"):
            orch.client.release_lease(task["lease_id"])
            task["lease_id"] = ""
        prune_worktree(repo, pathlib.Path(task["worktree"]), task["branch"], delete_branch=True)
    merge_branch = f"swarm/merge/{manifest['run_id']}"
    prune_worktree(repo, int_wt, merge_branch, delete_branch=True)
    if delete_ready:
        run_git(repo, ["branch", "-D", f"swarm/ready/{manifest['run_id']}"], check=False)


def _complete_verified_integration(orch: SwarmOrchestrator, manifest: dict, int_wt: pathlib.Path, active_tasks: list, verify_cmd: str) -> dict:
    ok, out = _run_integration_verify(int_wt, verify_cmd)
    if not ok:
        log_path = int_wt / ".swarm-integrate-verify.log"
        log_path.write_text(out + ("\n" if out else ""), encoding="utf-8")
        vlines = len(out.splitlines()) if out else 0
        short_out = middle_out_lines(out, VERIFY_HEAD_LINES, VERIFY_TAIL_LINES, str(log_path))
        manifest["state"] = "INTEGRATION_VERIFY_FAILED"
        manifest["integration"] = {"worktree": str(int_wt), "pending_branches": [], "verify_cmd": verify_cmd, "verify_output": short_out, "verify_log": str(log_path), "verify_lines": vlines}
        orch.save_manifest(manifest)
        return {"ok": False, "run_id": manifest["run_id"], "status": "VERIFY_FAILED", "integration_worktree": str(int_wt), "verify_output": short_out, "verify_log": str(log_path), "verify_lines": vlines}
    repo = pathlib.Path(manifest["repo"])
    task_ids = [t["task_id"] for t in active_tasks]
    ready_sha = _build_ready_branch(repo, int_wt, manifest, task_ids)
    ready_branch = f"swarm/ready/{manifest['run_id']}"
    can_write, reason, carry = _check_main_checkout_safety(repo, manifest, ready_sha)
    if can_write:
        _apply_checkout_update(repo, manifest.get("target_branch", ""), ready_sha, carry)
        _cleanup_completed_run(orch, manifest, int_wt, delete_ready=True)
        manifest["state"] = "INTEGRATED"
        manifest["integrated_sha"] = ready_sha
        orch.save_manifest(manifest)
        return {"ok": True, "run_id": manifest["run_id"], "status": "INTEGRATED", "integrated_sha": ready_sha, "target_branch": manifest.get("target_branch", ""), "writeback": reason}
    _cleanup_completed_run(orch, manifest, int_wt, delete_ready=False)
    manifest["state"] = "READY_BRANCH_SAVED"
    manifest["integrated_sha"] = ready_sha
    orch.save_manifest(manifest)
    return {"ok": True, "run_id": manifest["run_id"], "status": "READY_BRANCH_SAVED", "ready_branch": ready_branch, "integrated_sha": ready_sha, "writeback": reason}


def integrate_run(orch: SwarmOrchestrator, run_id: str, verify_cmd: str = "") -> dict:
    manifest = orch.load_manifest(run_id)
    active = _verified_active_tasks(manifest)
    repo = pathlib.Path(manifest["repo"])
    int_wt = orch.run_dir(run_id) / "integration"
    merge_branch = f"swarm/merge/{run_id}"
    create_task_worktree(repo, int_wt, merge_branch, manifest["baseline_sha"])
    branches = [t["branch"] for t in active]
    merged_ok, remaining, conflicts, detail = _merge_branches_serially(int_wt, branches)
    if not merged_ok:
        manifest["state"] = "INTEGRATION_CONFLICT"
        manifest["integration"] = {"worktree": str(int_wt), "pending_branches": remaining, "verify_cmd": verify_cmd, "conflicts": conflicts}
        orch.save_manifest(manifest)
        return {"ok": False, "run_id": run_id, "status": "CONFLICT", "integration_worktree": str(int_wt), "conflicts": conflicts, "detail": detail}
    return _complete_verified_integration(orch, manifest, int_wt, active, verify_cmd)


def finalize_run(orch: SwarmOrchestrator, run_id: str, verify_cmd: str = "") -> dict:
    manifest = orch.load_manifest(run_id)
    active = _verified_active_tasks(manifest)
    integ = manifest.get("integration") or {}
    int_wt = pathlib.Path(integ.get("worktree") or (orch.run_dir(run_id) / "integration"))
    if not int_wt.exists():
        raise SwarmGitError("ERR_NO_INTEGRATION_WORKTREE", f"missing integration worktree: {int_wt}", exit_code=2)
    still_marked = [rel for rel in _conflicted_files(int_wt) if _has_conflict_markers(int_wt / rel)]
    if still_marked:
        raise SwarmGitError("ERR_UNRESOLVED_CONFLICTS", f"unresolved conflicts remain in {int_wt}: {still_marked}")
    git_dir = pathlib.Path(run_git(int_wt, ["rev-parse", "--git-dir"]).stdout.strip())
    if not git_dir.is_absolute():
        git_dir = (int_wt / git_dir).resolve()
    if (git_dir / "MERGE_HEAD").exists():
        run_git(int_wt, ["add", "-A"])
        run_git(int_wt, ["commit", "--no-edit"], env=ensure_git_identity_env())
    else:
        auto_commit_stray_edits(int_wt, "integration-fix")
    pending = list(integ.get("pending_branches") or [])
    if pending:
        merged_ok, remaining, new_conflicts, detail = _merge_branches_serially(int_wt, pending)
        if not merged_ok:
            integ["pending_branches"], integ["conflicts"] = remaining, new_conflicts
            manifest["state"] = "INTEGRATION_CONFLICT"
            orch.save_manifest(manifest)
            return {"ok": False, "run_id": run_id, "status": "CONFLICT", "integration_worktree": str(int_wt), "conflicts": new_conflicts, "detail": detail}
    eff_verify = verify_cmd if verify_cmd else str(integ.get("verify_cmd") or "")
    return _complete_verified_integration(orch, manifest, int_wt, active, eff_verify)
