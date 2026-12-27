"""Epic Final E2E Verification Gate, Delivery Summary & Autonomous Fix-Loop.

Closes Phase 3 of docs/specs/norn-epic-harness.md:
- Auto-transitions RUNNING -> FINAL_VERIFY when all Epic children reach DONE.
- Runs full-suite regression on epic/<id> inside an ephemeral detached worktree
  (never touching the user's primary checkout).
- Dispatches a fresh-context, read-only E2E Critic (role=epic:critic) on PASS,
  or automatically spawns a targeted fix child mission on REJECT.
- Emits a concise human-ready delivery summary when the Epic reaches DONE.
"""

import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional, Sequence

from swarm.git_ops import SwarmGitError, ensure_git_repo, prune_worktree, run_git
from swarm.lease_client import UnixLeaseClient
from task.epic import (
    DEFAULT_EPICS_FILE,
    DEFAULT_EPICS_LOCK,
    EPIC_STATE_DONE,
    EPIC_STATE_FINAL_VERIFY,
    EPIC_STATE_PARKED,
    EPIC_STATE_RUNNING,
    compute_epic_status,
    default_progress_path,
    find_epic,
    read_epics,
    validate_epic_transition,
    write_progress_ledger,
)
from task.epic_progress import append_progress_entry
from task.meta_audit import (
    CRITIC_VERDICTS,
    META_STATE_FILE,
    _critic_dedup_hit,
    _record_critic_dispatch,
)
from task.mission import (
    DEFAULT_MISSIONS_FILE,
    read_done_ids,
    read_missions,
    read_missions_with_archive,
    write_missions_compacted,
)
from task.reports import append_mission_report
from task.service import cmd_new
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic, write_text_atomic

EPIC_CRITIC_ROLE = "epic:critic"
EPIC_CRITIC_TITLE = "GTask Epic E2E Critic"
EPIC_VERDICTS = ("PASS", "REJECT", "PARK")
MAX_EPIC_FINAL_VERIFY_RETRIES = 3
DEFAULT_DELIVERY_SUMMARY_FILE = "delivery-summary.md"
_DEFAULT_REGRESSION_TIMEOUT_SEC = 180
_MAX_OUTPUT_TAIL = 600


def delivery_summary_path(root: pathlib.Path, epic: dict) -> pathlib.Path:
    pfile = str(epic.get("progress_file") or "").strip()
    if pfile:
        return pathlib.Path(pfile).expanduser().with_name(DEFAULT_DELIVERY_SUMMARY_FILE)
    eid = str(epic.get("id") or "EPIC").strip()
    return default_progress_path(root, eid).with_name(DEFAULT_DELIVERY_SUMMARY_FILE)


def _normalize_verify_commands(raw_cmd: object) -> list:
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


def _detect_regression_commands(wt_path: pathlib.Path, epic: dict) -> list:
    explicit = _normalize_verify_commands(epic.get("verify_cmd"))
    if explicit:
        return explicit
    harness_sh = wt_path / "ops" / "verify-harness.sh"
    if harness_sh.is_file():
        return [["bash", str(harness_sh)]]
    tests_dir = wt_path / "tests"
    if tests_dir.is_dir() and any(tests_dir.glob("test_*.py")):
        return [[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]]
    if (wt_path / "go.mod").is_file():
        return [["go", "test", "./..."]]
    return []


def _collect_epic_commits(git_root: pathlib.Path, branch: str, base_ref: str = "") -> tuple:
    br = run_git(git_root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
    if br.returncode != 0 or not br.stdout.strip():
        return "", "", []
    head_sha = br.stdout.strip()
    ref = base_ref.strip() if base_ref else "HEAD"
    mb = run_git(git_root, ["merge-base", ref, head_sha], check=False)
    base_sha = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else ""
    rev_spec = f"{base_sha}..{head_sha}" if base_sha else head_sha
    log_proc = run_git(git_root, ["log", "--oneline", "--max-count=30", rev_spec], check=False)
    commits = [line.strip() for line in log_proc.stdout.splitlines() if line.strip()]
    return head_sha, head_sha[:7], commits


def _run_single_command(wt_path: pathlib.Path, cmd: list, timeout_sec: int) -> dict:
    cmd_str = " ".join(cmd)
    try:
        proc = subprocess.run(cmd, cwd=str(wt_path), capture_output=True, text=True, timeout=max(5, int(timeout_sec)))
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return {"cmd": cmd_str, "returncode": proc.returncode, "passed": proc.returncode == 0, "tail": combined[-_MAX_OUTPUT_TAIL:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        rc = 124 if isinstance(exc, subprocess.TimeoutExpired) else 1
        return {"cmd": cmd_str, "returncode": rc, "passed": False, "tail": str(exc)[-_MAX_OUTPUT_TAIL:]}


def _execute_regression_in_worktree(
    wt_path: pathlib.Path,
    epic: dict,
    runner: Optional[Callable],
    timeout_sec: int,
) -> tuple:
    if runner is not None:
        raw = runner(wt_path, epic) or {}
        passed = bool(raw.get("passed"))
        summary = str(raw.get("summary") or ("PASS" if passed else "FAIL")).strip()
        rc = int(raw["returncode"]) if raw.get("returncode") is not None else (0 if passed else 1)
        return passed, rc, summary, list(raw.get("commands") or [])
    commands = _detect_regression_commands(wt_path, epic)
    if not commands:
        return True, 0, "no_test_suite_detected", []
    results = []
    for cmd in commands:
        res = _run_single_command(wt_path, cmd, timeout_sec)
        results.append(res)
        if not res["passed"]:
            return False, res["returncode"], f"FAIL ({res['cmd']} rc={res['returncode']}): {res['tail'][-200:]}", results
    return True, 0, f"PASS ({len(results)} suite command(s))", results


def _failed_regression(branch: str, summary: str, now: str, rc: int = 2) -> dict:
    return {
        "passed": False,
        "integration_branch": branch,
        "head_sha": "",
        "short_sha": "",
        "commit_count": 0,
        "commits": [],
        "commands": [],
        "returncode": rc,
        "summary": summary,
        "checked_at": now,
    }


def run_epic_regression(
    epic: dict,
    base_ref: str = "",
    runner: Optional[Callable] = None,
    timeout_sec: int = _DEFAULT_REGRESSION_TIMEOUT_SEC,
) -> dict:
    """Run full-suite regression on epic/<id> inside an isolated detached worktree."""
    repo_raw = str(epic.get("repo") or "").strip()
    branch = str(epic.get("integration_branch") or "").strip()
    now = utc_now_iso()
    if not repo_raw or not branch:
        return _failed_regression(branch, "missing_repo_or_integration_branch", now)
    try:
        git_root = ensure_git_repo(pathlib.Path(repo_raw))
    except SwarmGitError as exc:
        return _failed_regression(branch, f"not_git_repo: {exc}", now)
    head_sha, short_sha, commits = _collect_epic_commits(git_root, branch, base_ref=base_ref)
    if not head_sha:
        return _failed_regression(branch, f"integration_branch_not_found: {branch}", now)
    tmp_parent = pathlib.Path(tempfile.mkdtemp(prefix="norn-epic-verify-"))
    tmp_wt = tmp_parent / "wt"
    try:
        add = run_git(git_root, ["worktree", "add", "--detach", str(tmp_wt), f"refs/heads/{branch}"], check=False)
        if add.returncode != 0:
            err = (add.stderr or add.stdout or "").strip()[-300:]
            passed, rc, summary, cmds = False, add.returncode, f"verify_worktree_failed: {err}", []
        else:
            passed, rc, summary, cmds = _execute_regression_in_worktree(tmp_wt, epic, runner, timeout_sec)
    finally:
        prune_worktree(git_root, tmp_wt)
        shutil.rmtree(tmp_parent, ignore_errors=True)
    return {
        "passed": passed,
        "integration_branch": branch,
        "head_sha": head_sha,
        "short_sha": short_sha,
        "commit_count": len(commits),
        "commits": commits,
        "commands": cmds,
        "returncode": rc,
        "summary": summary,
        "checked_at": now,
    }


def build_epic_critic_prompt(epic: dict, root: pathlib.Path, regression: dict) -> str:
    """Build fresh-context read-only E2E Critic prompt for epic/<id> final gate."""
    _ = root
    eid = str(epic.get("id") or "EPIC").strip()
    branch = str(epic.get("integration_branch") or "").strip()
    short_sha = str(regression.get("short_sha") or "").strip() or "HEAD"
    return " ".join([
        f"[GTask Epic E2E Critic] Fresh-context read-only final verification for Epic {eid}: {epic.get('title', '')}.",
        f"Target: repo={epic.get('repo', '')}, integration_branch={branch} (head={short_sha}, commits={int(regression.get('commit_count') or 0)}),",
        f"spec={epic.get('spec_file', '')}, progress={epic.get('progress_file', '')}.",
        f"Deterministic full-suite regression result on {branch}: {regression.get('summary', 'PASS')}.",
        f"STAGE 1 (Primary Evidence): Inspect `git log --oneline` and `git diff` on `{branch}`, read spec and progress ledger, and confirm all child missions landed cleanly.",
        f"STAGE 2 (Two-Axis E2E Check): Verify Standards Axis (AGENTS.md/REVIEW.md invariants, test integrity, zero hook bypass) and Spec Axis (audit the full `{branch}` integration branch against every EARS acceptance criterion in `{epic.get('spec_file', '')}`).",
        f"STAGE 3 (3-Way Verdict — emit PASS | REJECT | PARK): "
        f"(a) PASS: `~/.local/bin/devctl -- gtask epic verdict {eid} --verdict PASS --notes \"...\"`; "
        f"(b) REJECT: `~/.local/bin/devctl -- gtask epic verdict {eid} --verdict REJECT --notes \"...\" --fix-title \"...\" --fix-objective \"...\" --fix-criteria \"...\"`; "
        f"(c) PARK: `~/.local/bin/devctl -- gtask epic verdict {eid} --verdict PARK --notes \"...\"`.",
        "Guardrails: strictly read-only on target repo; never merge into main, never git push, never bypass hooks.",
    ])


def trigger_epic_critic(
    store: TaskStore,
    epic: dict,
    regression: dict,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Spawn a deduplicated, fresh-context, read-only helium E2E Critic for epic/<id>."""
    cfg = opts if isinstance(opts, dict) else {}
    eid = str(epic.get("id") or "").strip()
    head_sha = str(regression.get("short_sha") or regression.get("head_sha") or "head").strip()
    dedup_key = f"epic:{eid}:{head_sha}"
    spath = store.root / META_STATE_FILE
    prior = _critic_dedup_hit(spath, dedup_key, bool(cfg.get("force")))
    if prior is not None:
        return {
            "ok": True,
            "triggered": False,
            "skipped": True,
            "reason": "epic_critic_already_dispatched",
            "epic_id": eid,
            "head_sha": head_sha,
            "task_id": prior.get("task_id", ""),
        }
    task_opts = {
        "auto": True,
        "model": "helium",
        "fallback": False,
        "reuse": False,
        "title": f"{EPIC_CRITIC_TITLE}: {eid}",
        "role": EPIC_CRITIC_ROLE,
        "idle": "30m",
        "max_steers": 4,
        "prompt": build_epic_critic_prompt(epic, store.root, regression),
    }
    try:
        res = cmd_new(store, task_opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "triggered": False, "error": exc.code, "message": exc.message, "epic_id": eid}
    now_ts = int(time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"]))
    _record_critic_dispatch(spath, dedup_key, {"task_id": res.get("task_id", ""), "ts": now_ts, "reason": "epic_final_verify"})
    return {
        "ok": True,
        "triggered": True,
        "skipped": False,
        "reason": "epic_final_verify",
        "epic_id": eid,
        "head_sha": head_sha,
        "task_id": res.get("task_id", ""),
        "account": res.get("account", ""),
        "model": "helium",
        "role": EPIC_CRITIC_ROLE,
        "verdicts": list(CRITIC_VERDICTS),
    }


def _next_fix_mission_id(eid: str, existing_ids: set) -> str:
    idx = 1
    while f"{eid}-FIX-{idx:02d}" in existing_ids:
        idx += 1
    return f"{eid}-FIX-{idx:02d}"


def _build_fix_card(epic: dict, fix_id: str, reason: str, opts: dict, now: str) -> dict:
    eid = str(epic.get("id") or "EPIC").strip()
    branch = str(epic.get("integration_branch") or "").strip()
    title = str(opts.get("fix_title") or "").strip() or f"Fix E2E verification failure on {branch}"
    objective = str(opts.get("fix_objective") or "").strip() or (
        f"Resolve Final E2E Gate failure on integration branch `{branch}` for Epic {eid}: {reason}"
    )
    criteria = str(opts.get("fix_criteria") or "").strip() or (
        f"Root cause fixed on `{branch}` and full test suite + harness gates PASS."
    )
    return {
        "id": fix_id,
        "priority": max(1, int(epic.get("priority") or 30) - 5),
        "status": "PENDING",
        "repo": str(epic.get("repo") or ""),
        "model": str(epic.get("model") or "neon").lower(),
        "lock_scope": str(opts.get("lock_scope") or ""),
        "title": title,
        "objective": objective,
        "done_criteria": criteria,
        "depends_on": [],
        "epic_id": eid,
        "integration_branch": branch,
        "progress_file": str(epic.get("progress_file") or ""),
        "worktree": True,
        "fix_for_epic_verify": True,
        "created_at": now,
    }


def spawn_epic_fix_mission(
    root: pathlib.Path,
    epic: dict,
    reason: str,
    fix_opts: Optional[dict] = None,
) -> dict:
    """Atomically enqueue a targeted fix child mission on epic/<id>."""
    opts = fix_opts if isinstance(fix_opts, dict) else {}
    eid = str(epic.get("id") or "EPIC").strip()
    mpath = root / DEFAULT_MISSIONS_FILE
    now = utc_now_iso()
    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if fresh is None:
            fresh = {"config": {"enabled": False, "target_concurrency": 3}, "missions": [], "done_ids": []}
        missions = fresh.setdefault("missions", [])
        existing_ids = {str(m.get("id") or "").strip() for m in missions if isinstance(m, dict) and m.get("id")}
        existing_ids |= set(read_done_ids(fresh))
        fix_id = _next_fix_mission_id(eid, existing_ids)
        card = _build_fix_card(epic, fix_id, reason, opts, now)
        missions.append(card)
        write_missions_compacted(mpath, fresh)
    return card


def render_epic_delivery_summary(
    epic: dict,
    children: Sequence[dict],
    regression: Optional[dict],
    notes: str = "",
) -> str:
    """Render a concise, human-ready delivery summary for a verified DONE Epic."""
    eid = str(epic.get("id") or "EPIC").strip()
    title = str(epic.get("title") or "").strip()
    branch = str(epic.get("integration_branch") or "").strip()
    reg = regression if isinstance(regression, dict) else {}
    commits = list(reg.get("commits") or [])
    head_sha = str(reg.get("short_sha") or "").strip() or "-"
    lines = [
        f"# Epic Delivery Summary: {eid}" + (f" — {title}" if title else ""),
        "",
        f"- **Status:** {EPIC_STATE_DONE} (ready for human merge)",
        f"- **Integration Branch:** `{branch}` (head `{head_sha}`, {len(commits)} commit(s))",
        f"- **Repo:** `{epic.get('repo', '')}`",
        f"- **Completed:** `{epic.get('completed_at') or utc_now_iso()}`",
        "",
        "## Commits Ready for Merge",
    ]
    lines.extend([f"- `{c}`" for c in commits[:20]] if commits else ["- _(No commit list captured)_"])
    lines.extend(["", "## Child Missions Completed"])
    for child in children:
        lines.append(f"- `{child.get('id', '?')}` ({child.get('status', 'DONE')}): {child.get('title', '')}")
    lines.extend([
        "",
        "## Final E2E Verification",
        f"- **Regression:** {str(reg.get('summary') or 'PASS').strip()}",
        f"- **E2E Critic:** PASS" + (f" — {notes}" if notes else ""),
        "",
        "## Merge Command",
        f"`git merge --no-ff {branch}`",
        "",
    ])
    return "\n".join(lines)


def write_epic_delivery_summary(
    root: pathlib.Path,
    epic: dict,
    children: Sequence[dict],
    regression: Optional[dict],
    notes: str = "",
) -> tuple:
    summary_md = render_epic_delivery_summary(epic, children, regression, notes=notes)
    spath = delivery_summary_path(root, epic)
    write_text_atomic(spath, summary_md)
    report_record = {
        "id": str(epic.get("id") or "EPIC"),
        "status": EPIC_STATE_DONE,
        "verified": True,
        "title": f"Epic {epic.get('id', '')}: {epic.get('title', '')}".strip(),
        "repo": str(epic.get("repo") or ""),
    }
    reg = regression if isinstance(regression, dict) else {}
    note = f"Epic DONE on `{epic.get('integration_branch', '')}` ({reg.get('commit_count', 0)} commits, regression={reg.get('summary', 'PASS')}); summary={spath}"
    append_mission_report(root, report_record, notes=f"{note}; {notes}" if notes else note)
    return spath, summary_md


def _refresh_epic_progress_snapshot(root: pathlib.Path, epic: dict, entry: Optional[dict] = None) -> pathlib.Path:
    raw_pfile = str(epic.get("progress_file") or "").strip()
    pfile = pathlib.Path(raw_pfile).expanduser() if raw_pfile else default_progress_path(root, str(epic.get("id") or "EPIC"))
    entries = append_progress_entry(pfile, entry) if entry is not None else None
    all_missions = read_missions_with_archive(root)
    done_ids = read_done_ids(read_missions(root / DEFAULT_MISSIONS_FILE))
    children = compute_epic_status(epic, all_missions, done_ids)["children"]
    return write_progress_ledger(epic, children, entries=entries)


def _mark_epic_done_locked(epath: pathlib.Path, eid: str, notes: str, now: str) -> dict:
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None:
            raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
        cur = str(target.get("status") or "").upper()
        if not validate_epic_transition(cur, EPIC_STATE_DONE):
            raise TaskError("ERR_INVALID_TRANSITION", f"Cannot apply PASS verdict to Epic {eid} in state {cur}", 2)
        target.update({"status": EPIC_STATE_DONE, "completed_at": now, "updated_at": now})
        fv = dict(target.get("final_verify") or {})
        fv.update({"verdict": "PASS", "notes": notes, "verified_at": now})
        target["final_verify"] = fv
        if notes:
            target["notes"] = notes
        snap = dict(target)
        write_json_atomic(epath, doc)
    return snap


def _set_delivery_summary_file(epath: pathlib.Path, eid: str, spath: pathlib.Path) -> dict:
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None:
            return {}
        target["delivery_summary_file"] = str(spath)
        target["updated_at"] = utc_now_iso()
        snap = dict(target)
        write_json_atomic(epath, doc)
    return snap


def _apply_pass_verdict(store: TaskStore, epath: pathlib.Path, eid: str, notes: str) -> dict:
    now = utc_now_iso()
    epic_snap = _mark_epic_done_locked(epath, eid, notes, now)
    all_missions = read_missions_with_archive(store.root)
    done_ids = read_done_ids(read_missions(store.root / DEFAULT_MISSIONS_FILE))
    children = compute_epic_status(epic_snap, all_missions, done_ids)["children"]
    reg = (epic_snap.get("final_verify") or {}).get("regression") or {}
    spath, summary_md = write_epic_delivery_summary(store.root, epic_snap, children, reg, notes=notes)
    epic_snap = _set_delivery_summary_file(epath, eid, spath) or epic_snap
    _refresh_epic_progress_snapshot(
        store.root,
        epic_snap,
        entry={
            "ts": now,
            "epic_id": eid,
            "mission_id": f"{eid}:FINAL_VERIFY",
            "status": EPIC_STATE_DONE,
            "integration_branch": str(epic_snap.get("integration_branch") or ""),
            "integrated_sha": str(reg.get("short_sha") or ""),
            "summary": f"PASS: {notes or reg.get('summary', 'verified')}",
        },
    )
    return {
        "ok": True,
        "action": "verdict",
        "id": eid,
        "verdict": "PASS",
        "status": EPIC_STATE_DONE,
        "epic": epic_snap,
        "delivery_summary_file": str(spath),
        "delivery_summary": summary_md,
    }


def _mark_epic_rejected_locked(epath: pathlib.Path, eid: str, fix_id: str, notes: str, now: str) -> dict:
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None:
            raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
        children = list(target.get("child_mission_ids") or [])
        if fix_id not in children:
            children.append(fix_id)
        target["child_mission_ids"] = children
        target["status"] = EPIC_STATE_RUNNING
        target["final_verify_attempts"] = int(target.get("final_verify_attempts") or 0) + 1
        target["updated_at"] = now
        fv = dict(target.get("final_verify") or {})
        fv.update({"verdict": "REJECT", "notes": notes, "fix_mission_id": fix_id, "rejected_at": now})
        target["final_verify"] = fv
        if notes:
            target["notes"] = f"Final E2E REJECT -> spawned {fix_id}: {notes}"
        updated = dict(target)
        write_json_atomic(epath, doc)
    return updated


def _apply_reject_verdict(store: TaskStore, epath: pathlib.Path, eid: str, notes: str, fix_opts: Optional[dict]) -> dict:
    now = utc_now_iso()
    epic_snap = find_epic(read_epics(epath), eid)
    if epic_snap is None:
        raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
    cur = str(epic_snap.get("status") or "").upper()
    if int(epic_snap.get("final_verify_attempts") or 0) >= MAX_EPIC_FINAL_VERIFY_RETRIES:
        return _apply_park_verdict(store, epath, eid, f"Max Final E2E verify retries ({MAX_EPIC_FINAL_VERIFY_RETRIES}) reached: {notes}")
    if not validate_epic_transition(cur, EPIC_STATE_RUNNING):
        raise TaskError("ERR_INVALID_TRANSITION", f"Cannot apply REJECT verdict to Epic {eid} in state {cur}", 2)
    fix_card = spawn_epic_fix_mission(store.root, epic_snap, notes or "Final E2E Critic rejected", fix_opts=fix_opts)
    fix_id = fix_card["id"]
    updated = _mark_epic_rejected_locked(epath, eid, fix_id, notes, now)
    _refresh_epic_progress_snapshot(
        store.root,
        updated,
        entry={
            "ts": now,
            "epic_id": eid,
            "mission_id": f"{eid}:FINAL_VERIFY",
            "status": "REJECTED",
            "integration_branch": str(updated.get("integration_branch") or ""),
            "summary": f"REJECT -> spawned {fix_id}: {notes or 'regression/critic failure'}",
        },
    )
    return {
        "ok": True,
        "action": "verdict",
        "id": eid,
        "verdict": "REJECT",
        "status": EPIC_STATE_RUNNING,
        "fix_mission_id": fix_id,
        "fix_mission": fix_card,
        "epic": updated,
    }


def _apply_park_verdict(store: TaskStore, epath: pathlib.Path, eid: str, notes: str) -> dict:
    now = utc_now_iso()
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None:
            raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
        cur = str(target.get("status") or "").upper()
        if not validate_epic_transition(cur, EPIC_STATE_PARKED):
            raise TaskError("ERR_INVALID_TRANSITION", f"Cannot PARK Epic {eid} in state {cur}", 2)
        target.update({"status": EPIC_STATE_PARKED, "updated_at": now})
        fv = dict(target.get("final_verify") or {})
        fv.update({"verdict": "PARK", "notes": notes, "parked_at": now})
        target["final_verify"] = fv
        if notes:
            target["notes"] = notes
        updated = dict(target)
        write_json_atomic(epath, doc)
    _refresh_epic_progress_snapshot(
        store.root,
        updated,
        entry={
            "ts": now,
            "epic_id": eid,
            "mission_id": f"{eid}:FINAL_VERIFY",
            "status": EPIC_STATE_PARKED,
            "integration_branch": str(updated.get("integration_branch") or ""),
            "summary": f"PARKED: {notes or 'needs human decision'}",
        },
    )
    return {"ok": True, "action": "verdict", "id": eid, "verdict": "PARK", "status": EPIC_STATE_PARKED, "epic": updated}


def apply_epic_verdict(
    store: TaskStore,
    epic_id: str,
    verdict: str,
    notes: str = "",
    fix_opts: Optional[dict] = None,
) -> dict:
    """Apply E2E Critic verdict (PASS | REJECT | PARK) to an Epic in FINAL_VERIFY."""
    eid = str(epic_id or "").strip()
    if not eid:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic verdict requires <ID>", 2)
    v = str(verdict or "").strip().upper()
    if v not in EPIC_VERDICTS:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid verdict {verdict!r} (expected PASS, REJECT, or PARK)", 2)
    epath = store.root / DEFAULT_EPICS_FILE
    if v == "PASS":
        return _apply_pass_verdict(store, epath, eid, notes)
    if v == "REJECT":
        return _apply_reject_verdict(store, epath, eid, notes, fix_opts)
    return _apply_park_verdict(store, epath, eid, notes)


def _transition_to_final_verify(epath: pathlib.Path, eid: str) -> Optional[dict]:
    now = utc_now_iso()
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None:
            return None
        cur = str(target.get("status") or "").upper()
        if cur == EPIC_STATE_FINAL_VERIFY:
            return dict(target)
        if not validate_epic_transition(cur, EPIC_STATE_FINAL_VERIFY):
            return None
        target.update({"status": EPIC_STATE_FINAL_VERIFY, "updated_at": now})
        fv = dict(target.get("final_verify") or {})
        fv["entered_at"] = now
        target["final_verify"] = fv
        updated = dict(target)
        write_json_atomic(epath, doc)
    return updated


def _record_final_verify_run(epath: pathlib.Path, eid: str, regression: dict, critic_res: Optional[dict]) -> None:
    now = utc_now_iso()
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None:
            return
        fv = dict(target.get("final_verify") or {})
        fv["regression"] = regression
        if isinstance(critic_res, dict) and critic_res.get("task_id"):
            fv["critic_task_id"] = critic_res["task_id"]
            fv["critic_head_sha"] = str(regression.get("short_sha") or "")
            fv["critic_dispatched_at"] = now
        target["final_verify"] = fv
        target["updated_at"] = now
        write_json_atomic(epath, doc)


def _is_single_session_verified_child(child: object, epic_single: bool) -> bool:
    if not isinstance(child, dict):
        return False
    if str(child.get("status") or "").upper() != "DONE" or not child.get("verified"):
        return False
    return epic_single or bool(child.get("single_session_executed"))


def _all_epic_children_l2_verified(root: pathlib.Path, epic: dict) -> bool:
    child_ids = [str(cid).strip() for cid in (epic.get("child_mission_ids") or ()) if str(cid).strip()]
    if not child_ids:
        return False
    by_id = {str(m["id"]).strip(): m for m in read_missions_with_archive(root) if isinstance(m, dict) and m.get("id")}
    epic_single = bool(epic.get("single_session_executed"))
    return all(_is_single_session_verified_child(by_id.get(cid), epic_single) for cid in child_ids)


def _mark_single_session_l2_verified(epath: pathlib.Path, eid: str) -> None:
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        target = find_epic(doc, eid)
        if target is None or target.get("single_session_l2_verified"):
            return
        target["single_session_l2_verified"] = True
        target["updated_at"] = utc_now_iso()
        write_json_atomic(epath, doc)


def _maybe_complete_single_session_epic(store: TaskStore, epic: dict, regression: dict, cfg: dict) -> Optional[dict]:
    if str(epic.get("execution_tier") or "") != "single_session" or cfg.get("force"):
        return None
    verified = bool(
        cfg.get("single_session_l2_verified")
        or epic.get("single_session_l2_verified")
        or _all_epic_children_l2_verified(store.root, epic)
    )
    if not verified:
        return None
    eid = str(epic.get("id") or "")
    if not epic.get("single_session_l2_verified"):
        _mark_single_session_l2_verified(store.root / DEFAULT_EPICS_FILE, eid)
    summary = str(regression.get("summary") or "PASS")
    verdict = apply_epic_verdict(store, eid, "PASS", notes=f"Single-session L2 Critic verified + deterministic regression PASS ({summary})")
    return {"ok": True, "action": "verify", "id": eid, "outcome": "single_session_l2_verified", "regression": regression, "verdict": verdict}


def run_epic_final_gate(
    store: TaskStore,
    epic_id: str,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Run Final E2E Gate (regression + fresh-context E2E Critic or auto-fix) for one Epic."""
    cfg = opts if isinstance(opts, dict) else {}
    eid = str(epic_id or "").strip()
    if not eid:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic verify requires <ID>", 2)
    epath = store.root / DEFAULT_EPICS_FILE
    epic = _transition_to_final_verify(epath, eid)
    if epic is None:
        raise TaskError("ERR_INVALID_TRANSITION", f"Epic {eid!r} not found or cannot enter FINAL_VERIFY", 2)
    _refresh_epic_progress_snapshot(store.root, epic)
    regression = run_epic_regression(
        epic,
        base_ref=str(cfg.get("base_ref") or ""),
        runner=cfg.get("regression_runner"),
        timeout_sec=int(cfg.get("timeout_sec") or _DEFAULT_REGRESSION_TIMEOUT_SEC),
    )
    _record_final_verify_run(epath, eid, regression, None)
    if not regression.get("passed"):
        rej = apply_epic_verdict(
            store,
            eid,
            "REJECT",
            notes=f"Final E2E regression failed on {epic.get('integration_branch', '')}: {regression.get('summary', '')}",
        )
        return {
            "ok": True,
            "action": "verify",
            "id": eid,
            "outcome": "regression_rejected" if rej["status"] == EPIC_STATE_RUNNING else "parked_max_retries",
            "regression": regression,
            "verdict": rej,
        }
    fast_pass = _maybe_complete_single_session_epic(store, epic, regression, cfg)
    if fast_pass is not None:
        return fast_pass
    critic = trigger_epic_critic(store, epic, regression, opts=cfg, client_factory=client_factory)
    _record_final_verify_run(epath, eid, regression, critic)
    return {
        "ok": bool(critic.get("ok", True)),
        "action": "verify",
        "id": eid,
        "outcome": "critic_dispatched" if critic.get("triggered") else str(critic.get("reason") or "critic_skipped"),
        "regression": regression,
        "critic": critic,
    }


def _needs_final_verify_gate(epic: dict, all_missions: Sequence[dict], done_ids: Sequence[str]) -> bool:
    cur = str(epic.get("status") or "").upper()
    if cur == EPIC_STATE_RUNNING:
        return compute_epic_status(epic, all_missions, done_ids)["recommended_state"] == EPIC_STATE_FINAL_VERIFY
    if cur == EPIC_STATE_FINAL_VERIFY:
        fv = epic.get("final_verify") if isinstance(epic.get("final_verify"), dict) else {}
        return not bool(fv.get("critic_task_id"))
    return False


def reconcile_epics_final_gate(
    store: TaskStore,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Patrol hook: auto-trigger Final E2E Gate for any Epic whose children are all DONE."""
    doc = read_epics(store.root / DEFAULT_EPICS_FILE)
    epics = [e for e in (doc.get("epics") or []) if isinstance(e, dict) and e.get("id")]
    if not epics:
        return {"checked": 0, "triggered": 0, "actions": []}
    all_missions = read_missions_with_archive(store.root)
    done_ids = read_done_ids(read_missions(store.root / DEFAULT_MISSIONS_FILE))
    actions = []
    for epic in epics:
        if not _needs_final_verify_gate(epic, all_missions, done_ids):
            continue
        eid = str(epic["id"])
        try:
            actions.append(run_epic_final_gate(store, eid, opts=opts, client_factory=client_factory))
        except TaskError as exc:
            actions.append({"ok": False, "id": eid, "error": exc.code, "message": exc.message})
    return {"checked": len(epics), "triggered": len(actions), "actions": actions}
