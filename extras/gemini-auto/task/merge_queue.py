"""Single-writer autonomous merge queue controller (ADR-011)."""

import fcntl
import hashlib
import os
import pathlib
import time
from typing import Callable, Optional

from swarm.git_ops import SwarmGitError, ensure_git_repo, run_git
from swarm.lease_client import UnixLeaseClient
from task.integrator import is_oob_integration_frozen
from task.primary_commit import compute_dirty_tree_fingerprint, prune_resolved_dirty_anomalies
from task.store import (
    TaskError,
    TaskStore,
    _FileLock,
    find_active_task_by_role,
    parse_iso_ts,
    utc_now_iso,
)

MERGE_QUEUE_STATUSES = frozenset({"READY_TO_MERGE", "NEEDS_MERGE"})
ACTIVE_AGENT_STATUSES = frozenset({"ACTIVE", "RUNNING", "STARTING"})
DEFAULT_MAX_MERGE_ATTEMPTS = 2
DEFAULT_MERGE_COOLDOWN_SEC = 300
_MAX_ERROR_TAIL = 1200
_REPO_WIDE_REDLINES = frozenset({"primary_harness_tampered", "secret_detected"})


def _is_unrecoverable_missing_branch(mission: dict, integration: Optional[dict]) -> bool:
    wt_raw = str((mission or {}).get("worktree_path") or "").strip()
    wt_exists = bool(wt_raw and pathlib.Path(wt_raw).expanduser().exists())
    commits = int((integration or {}).get("commit_count") or 0)
    return not wt_exists and commits == 0


def _first_nonempty(*vals) -> str:
    for v in vals:
        s = str(v).strip() if v is not None else ""
        if s:
            return s
    return ""


def init_merge_queue_meta(mission: dict, int_res: dict, now: str) -> dict:
    """Build or update mission["merge_queue"] metadata on READY_TO_MERGE entry."""
    m = mission if isinstance(mission, dict) else {}
    prev = dict(m.get("merge_queue") or {})
    integ = int_res if isinstance(int_res, dict) else {}
    return {
        **prev,
        "target_branch": _first_nonempty(m.get("integration_branch"), integ.get("primary_branch"), prev.get("target_branch"), "main"),
        "source_branch": _first_nonempty(m.get("worktree_branch"), integ.get("branch"), prev.get("source_branch")),
        "phase": _first_nonempty(prev.get("phase"), "TIER0"),
        "attempts": int(prev.get("attempts") or 0),
        "max_attempts": int(prev.get("max_attempts") or DEFAULT_MAX_MERGE_ATTEMPTS),
        "last_tier0_reason": _first_nonempty(integ.get("reason"), prev.get("last_tier0_reason")),
        "updated_at": now,
    }


def classify_merge_redline(mission: dict, reason: str, integration: Optional[dict] = None) -> str:
    """Return canonical redline class if failure must bypass Tier 1, else empty string."""
    raw = str(reason or "").strip().lower()
    if not raw:
        return ""
    if "secret" in raw:
        return "secret_detected"
    if "guarded_harness" in raw and not bool((mission or {}).get("allow_guarded")):
        return "guarded_harness_files_touched"
    if "primary_harness_tampered" in raw:
        return "primary_harness_tampered"
    if raw == "branch_missing_and_unrecoverable":
        return "branch_missing_and_unrecoverable"
    if raw == "branch_not_found" and _is_unrecoverable_missing_branch(mission, integration):
        return "branch_missing_and_unrecoverable"
    return ""


def target_lock_path(root: pathlib.Path, repo_root: str, target_branch: str) -> pathlib.Path:
    """Deterministic per-(repo_root, target_branch) lock file path."""
    digest = hashlib.sha1(f"{repo_root}\n{target_branch}".encode("utf-8")).hexdigest()[:12]
    return pathlib.Path(root) / "locks" / f"merge_{digest}.lock"


def _try_acquire_target_lock(lock_path: pathlib.Path) -> Optional[int]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _release_target_lock(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _git_head_sha(git_root: pathlib.Path, ref: str) -> str:
    if not ref:
        return ""
    proc = run_git(git_root, ["rev-parse", ref], check=False)
    return proc.stdout.strip()[:12] if proc.returncode == 0 else ""


def compute_merge_fingerprint(git_root: pathlib.Path, target_branch: str, source_branch: str, reason: str) -> str:
    """Compute state fingerprint sha1(target_head + source_head + dirty_tree_fp + tier0_reason)[:12]."""
    target_head = _git_head_sha(git_root, target_branch) or _git_head_sha(git_root, "HEAD")
    source_head = _git_head_sha(git_root, source_branch)
    dirty_fp = compute_dirty_tree_fingerprint(git_root)
    payload = f"{target_head}|{source_head}|{dirty_fp}|{reason}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _empty_summary() -> dict:
    return {"checked": 0, "queued": 0, "committed_repos": [], "integrated_ids": [], "dispatched_agents": [], "active_agents": [], "parked": [], "skipped_cooldown": [], "skipped_locked": []}


def _resolve_target_branch(git_root: pathlib.Path, mission: dict) -> str:
    explicit = str(mission.get("integration_branch") or "").strip()
    if explicit:
        return explicit
    proc = run_git(git_root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
    branch = proc.stdout.strip() if proc.returncode == 0 else ""
    if branch and branch != "HEAD":
        return branch
    return "main"


def _mission_sort_key(mission: dict) -> tuple:
    try:
        prio = int(mission.get("priority") if mission.get("priority") is not None else 50)
    except (TypeError, ValueError):
        prio = 50
    verified_at = str(mission.get("verified_at") or mission.get("created_at") or "")
    created_at = str(mission.get("created_at") or "")
    return (prio, verified_at, created_at, str(mission.get("id") or ""))


def _resolve_queued_mission_target(mission: object, filter_repo: Optional[pathlib.Path]) -> Optional[tuple]:
    if not isinstance(mission, dict):
        return None
    if str(mission.get("status") or "").upper() not in MERGE_QUEUE_STATUSES:
        return None
    repo_raw = str(mission.get("repo") or "").strip()
    if not repo_raw:
        return None
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_raw))
    except SwarmGitError:
        return None
    if filter_repo is not None and git_root.resolve() != filter_repo.resolve():
        return None
    return repo_raw, git_root, _resolve_target_branch(git_root, mission)


def _group_queued_missions(missions: list, filter_repo: Optional[pathlib.Path] = None) -> dict:
    groups: dict = {}
    for m in missions or []:
        resolved = _resolve_queued_mission_target(m, filter_repo)
        if resolved is None:
            continue
        repo_raw, git_root, target_branch = resolved
        key = (str(git_root), target_branch)
        groups.setdefault(key, {"repo_raw": repo_raw, "git_root": git_root, "target_branch": target_branch, "missions": []})
        groups[key]["missions"].append(m)
    for grp in groups.values():
        grp["missions"].sort(key=_mission_sort_key)
    return groups


def _collect_gate_error_tails(integ: dict) -> list:
    pc = integ.get("primary_commit") if isinstance(integ.get("primary_commit"), dict) else {}
    out = []
    for gate in pc.get("gates") or []:
        if isinstance(gate, dict) and gate.get("returncode"):
            tail = str(gate.get("output_tail") or "").strip()
            if tail:
                out.append(tail)
    return out


def _extract_failure_info(res: dict) -> tuple:
    integ = res.get("integration") if isinstance(res.get("integration"), dict) else {}
    reason = str(integ.get("reason") or res.get("reason") or "unknown_integration_error").strip()
    parts = [str(integ.get(k) or res.get(k) or "").strip() for k in ("error", "diff_summary")]
    parts = [p for p in parts if p]
    conflicts = integ.get("conflicts") or []
    if conflicts:
        parts.append("conflicts: " + ", ".join(str(c) for c in conflicts[:10]))
    parts.extend(_collect_gate_error_tails(integ))
    raw_tail = " | ".join(parts) if parts else reason
    return reason, raw_tail[-_MAX_ERROR_TAIL:], integ


def _update_mission_under_lock(root: pathlib.Path, mid: str, mutator: Callable) -> bool:
    from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted

    mpath = root / DEFAULT_MISSIONS_FILE
    if not mpath.is_file():
        return False
    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if not fresh:
            return False
        for m in fresh.get("missions") or []:
            if isinstance(m, dict) and str(m.get("id") or "") == mid:
                mutator(m)
                write_missions_compacted(mpath, fresh)
                return True
    return False


def _find_active_merge_agent(store: TaskStore, expected_title: str, tracked_ids: list) -> Optional[dict]:
    for tid in tracked_ids:
        rec = store.get_task(tid) if tid else None
        if isinstance(rec, dict) and str(rec.get("status") or "").upper() in ACTIVE_AGENT_STATUSES:
            return rec
    hit = find_active_task_by_role(store, "merge_agent", expected_title)
    if isinstance(hit, dict) and str(hit.get("status") or "").upper() in ACTIVE_AGENT_STATUSES:
        return hit
    return None


def _build_merge_agent_prompt(ctx: dict) -> str:
    blocked_ids = ", ".join(ctx["blocked_mission_ids"]) or ctx["mission_id"]
    return (
        f"Resolve merge queue blocker for mission {ctx['mission_id']} in {ctx['repo_root']} "
        f"(source_branch={ctx['source_branch']}, target_branch={ctx['target_branch']}, "
        f"worktree_path={ctx['worktree_path'] or '(none)'}). "
        f"Blocked queue missions: {blocked_ids}. "
        f"Tier 0 failure reason: {ctx['reason']}. "
        f"Error tail: {ctx['error_tail']}. "
        "Contract: Resolve the exact blocker (split/fix dirty primary checkout, resolve merge/cherry-pick "
        f"conflict onto {ctx['target_branch']}, or fix failing gate/tests without --no-verify), "
        "never touch secrets or protected harness files, leave target_branch clean and green, "
        f"and run `gtask mission integrate {ctx['mission_id']}`."
    )


def _in_cooldown(mq: dict, fp: str, cooldown_sec: int) -> bool:
    if cooldown_sec <= 0 or str(mq.get("last_fingerprint") or "") != fp:
        return False
    prev_ts = parse_iso_ts(mq.get("updated_at"))
    if prev_ts is None:
        return False
    return (time.time() - prev_ts) < cooldown_sec


def _default_integrate(store: TaskStore, mission: dict, client_factory: Callable) -> dict:
    from task.mission import cmd_mission

    mid = str(mission.get("id") or "").strip()
    return cmd_mission(
        store,
        action="integrate",
        opts={"id": mid, "notes": "Autonomous merge queue Tier 0 integration"},
        client_factory=client_factory,
    )


def _record_committed_repo(res: dict, repo_key: str, out: dict) -> None:
    integ = res.get("integration") if isinstance(res.get("integration"), dict) else {}
    pc = integ.get("primary_commit") if isinstance(integ.get("primary_commit"), dict) else {}
    if pc.get("status") in ("COMMITTED", "CLEAN") and repo_key not in out["committed_repos"]:
        out["committed_repos"].append(repo_key)


class MergeQueueController:
    """Single-writer per-(repo, target_branch) autonomous merge queue."""

    def __init__(
        self,
        store: TaskStore,
        opts: Optional[dict] = None,
        client_factory: Callable = UnixLeaseClient,
    ):
        self.store = store
        self.cfg = dict(opts) if isinstance(opts, dict) else {}
        self.client_factory = client_factory
        self._integrate_fn = self.cfg.get("integrate_fn") or _default_integrate

    def drain_queue(self) -> dict:
        from task.mission import DEFAULT_MISSIONS_FILE, read_missions

        out = _empty_summary()
        if self.cfg.get("enabled") is False:
            return out
        mdoc = read_missions(self.store.root / DEFAULT_MISSIONS_FILE) or {}
        filter_repo = pathlib.Path(self.cfg["filter_repo"]) if self.cfg.get("filter_repo") else None
        groups = _group_queued_missions(mdoc.get("missions") or [], filter_repo=filter_repo)
        out["checked"] = len(groups)
        out["queued"] = sum(len(g["missions"]) for g in groups.values())
        for (repo_key, target_branch), grp in groups.items():
            if target_branch == "main" and is_oob_integration_frozen(self.store.root, grp["git_root"]):
                out["skipped_locked"].append({"repo": repo_key, "target_branch": target_branch, "reason": "oob_integration_freeze"})
                continue
            lpath = target_lock_path(self.store.root, repo_key, target_branch)
            fd = _try_acquire_target_lock(lpath)
            if fd is None:
                out["skipped_locked"].append({"repo": repo_key, "target_branch": target_branch})
                continue
            try:
                self._drain_target_group(repo_key, target_branch, grp, out)
            finally:
                _release_target_lock(fd)
        return out

    def _build_mq_state(self, mission: dict, target_branch: str, updates: dict) -> dict:
        prev = dict(mission.get("merge_queue") or {})
        max_att = int(prev.get("max_attempts") or self.cfg.get("max_attempts") or DEFAULT_MAX_MERGE_ATTEMPTS)
        return {
            **prev,
            "target_branch": target_branch,
            "source_branch": str(mission.get("worktree_branch") or "").strip(),
            "attempts": int(prev.get("attempts") or 0),
            "max_attempts": max_att,
            "updated_at": utc_now_iso(),
            **updates,
        }

    def _park_mission(self, mission: dict, target_branch: str, blocker_reason: str, info: tuple, out: dict) -> None:
        mid = str(mission.get("id") or "").strip()
        reason, error_tail = info
        mq_state = self._build_mq_state(
            mission, target_branch, {"phase": "PARKED", "last_tier0_reason": reason, "last_error_tail": error_tail}
        )
        now = mq_state["updated_at"]

        def _mutate(m: dict) -> None:
            m["status"] = "PARKED_NEEDS_DECISION"
            m["blocker_reason"] = blocker_reason
            m["parked_at"] = now
            m["merge_queue"] = mq_state

        _update_mission_under_lock(self.store.root, mid, _mutate)
        out["parked"].append({"id": mid, "target_branch": target_branch, "blocker_reason": blocker_reason, "reason": reason})

    def _dispatch_merge_agent(self, mission: dict, grp: dict, fail_ctx: dict, out: dict) -> None:
        from task.service import cmd_new

        mid = str(mission.get("id") or "").strip()
        target_branch = grp["target_branch"]
        git_root = grp["git_root"]
        title = f"Merge Queue: {git_root.name}:{target_branch}"
        model = str(self.cfg.get("merge_agent_model") or "neon")
        blocked_ids = [str(m.get("id") or "").strip() for m in grp["missions"] if m.get("id")]
        prompt = _build_merge_agent_prompt({
            "mission_id": mid,
            "repo_root": str(git_root),
            "source_branch": str(mission.get("worktree_branch") or "").strip(),
            "target_branch": target_branch,
            "worktree_path": str(mission.get("worktree_path") or "").strip(),
            "reason": fail_ctx["reason"],
            "error_tail": fail_ctx["error_tail"],
            "blocked_mission_ids": blocked_ids,
        })
        try:
            res = cmd_new(
                self.store,
                {"auto": True, "model": model, "title": title, "role": "merge_agent", "idle": "30m", "auto_release": True, "prompt": prompt},
                client_factory=self.client_factory,
            )
        except TaskError:
            return
        task_id = str(res.get("task_id") or "")
        prev_attempts = int((mission.get("merge_queue") or {}).get("attempts") or 0)
        mq_state = self._build_mq_state(
            mission,
            target_branch,
            {
                "phase": "TIER1_AGENT_ACTIVE",
                "attempts": prev_attempts + 1,
                "last_tier0_reason": fail_ctx["reason"],
                "last_error_tail": fail_ctx["error_tail"],
                "last_fingerprint": fail_ctx["fp"],
                "agent_task_id": task_id,
            },
        )
        _update_mission_under_lock(self.store.root, mid, lambda m: m.__setitem__("merge_queue", mq_state))
        out["dispatched_agents"].append({"id": mid, "task_id": task_id, "target_branch": target_branch, "reason": fail_ctx["reason"]})

    def _handle_tier1_escalation(self, mission: dict, grp: dict, fail_info: tuple, out: dict) -> bool:
        reason, error_tail = fail_info
        target_branch = grp["target_branch"]
        mq = dict(mission.get("merge_queue") or {})
        attempts = int(mq.get("attempts") or 0)
        max_attempts = int(mq.get("max_attempts") or self.cfg.get("max_attempts") or DEFAULT_MAX_MERGE_ATTEMPTS)
        if attempts >= max_attempts:
            self._park_mission(mission, target_branch, f"merge_queue_exhausted:{reason}", (reason, error_tail), out)
            return True
        source_branch = str(mission.get("worktree_branch") or "").strip()
        fp = compute_merge_fingerprint(grp["git_root"], target_branch, source_branch, reason)
        cooldown = int(self.cfg.get("cooldown_sec") if self.cfg.get("cooldown_sec") is not None else DEFAULT_MERGE_COOLDOWN_SEC)
        if _in_cooldown(mq, fp, cooldown):
            mq_cd = self._build_mq_state(mission, target_branch, {"phase": "COOLDOWN", "last_tier0_reason": reason, "last_error_tail": error_tail, "last_fingerprint": fp})
            _update_mission_under_lock(self.store.root, str(mission.get("id") or ""), lambda m: m.__setitem__("merge_queue", mq_cd))
            out["skipped_cooldown"].append({"id": str(mission.get("id") or ""), "target_branch": target_branch, "fingerprint": fp})
            return False
        self._dispatch_merge_agent(mission, grp, {"reason": reason, "error_tail": error_tail, "fp": fp}, out)
        return False

    def _process_group_mission(self, mission: dict, repo_key: str, grp: dict, out: dict) -> bool:
        mid = str(mission.get("id") or "").strip()
        if not mid:
            return True
        res = self._integrate_fn(self.store, mission, self.client_factory)
        _record_committed_repo(res, repo_key, out)
        if str(res.get("status") or "").upper() == "DONE":
            out["integrated_ids"].append(mid)
            return True
        reason, error_tail, integ_dict = _extract_failure_info(res)
        redline = classify_merge_redline(mission, reason, integ_dict)
        if redline:
            self._park_mission(mission, grp["target_branch"], f"merge_redline:{redline}", (reason, error_tail), out)
            return redline not in _REPO_WIDE_REDLINES
        return self._handle_tier1_escalation(mission, grp, (reason, error_tail), out)

    def _drain_target_group(self, repo_key: str, target_branch: str, grp: dict, out: dict) -> None:
        title = f"Merge Queue: {grp['git_root'].name}:{target_branch}"
        tracked_ids = [str((m.get("merge_queue") or {}).get("agent_task_id") or "") for m in grp["missions"]]
        active_agent = _find_active_merge_agent(self.store, title, tracked_ids)
        if active_agent is not None:
            out["active_agents"].append({"repo": repo_key, "target_branch": target_branch, "task_id": str(active_agent.get("task_id") or "")})
            return
        for mission in grp["missions"]:
            if not self._process_group_mission(mission, repo_key, grp, out):
                break


def drain_merge_queue(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Drain all READY_TO_MERGE / NEEDS_MERGE missions via the 3-tier merge queue."""
    return MergeQueueController(store, opts=opts, client_factory=client_factory).drain_queue()
