"""Post-push CI state persistence and asynchronous GitHub Actions watcher (NORN-29)."""

import json
import pathlib
import re
import subprocess
import time
from typing import Callable, Optional

from task.store import TaskError, TaskStore, _FileLock, parse_iso_ts, utc_now_iso, write_json_atomic

CI_WATCH_STATE_FILE = "ci_watch_state.json"
CI_WATCH_LOCK_FILE = ".ci_watch.lock"
CI_WATCH_VERSION = 1
MAX_TRACKED_ENTRIES = 50
MAX_PUSH_ANOMALIES = 20
DEFAULT_CI_TIMEOUT_SEC = 1800
DEFAULT_MAX_AUTO_FIX = 2
MAX_LOG_EXCERPT_CHARS = 1800
GH_CMD_TIMEOUT_SEC = 15
_OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")


def _empty_state() -> dict:
    return {
        "version": CI_WATCH_VERSION,
        "entries": [],
        "consecutive_failures": {},
        "push_anomalies": [],
        "updated_at": "",
    }


def read_ci_watch_state(root: pathlib.Path) -> dict:
    path = pathlib.Path(root) / CI_WATCH_STATE_FILE
    if not path.is_file():
        return _empty_state()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_state()
    if not isinstance(doc, dict):
        return _empty_state()
    return {
        "version": CI_WATCH_VERSION,
        "entries": list(doc.get("entries") or []) if isinstance(doc.get("entries"), list) else [],
        "consecutive_failures": dict(doc.get("consecutive_failures") or {}) if isinstance(doc.get("consecutive_failures"), dict) else {},
        "push_anomalies": list(doc.get("push_anomalies") or []) if isinstance(doc.get("push_anomalies"), list) else [],
        "updated_at": str(doc.get("updated_at") or ""),
    }


def record_pending_push(root: pathlib.Path, record: dict) -> dict:
    """Persist a newly pushed commit for async CI polling and clear prior push failure for that repo."""
    root_path = pathlib.Path(root)
    entry = {
        "repo": str(record.get("repo") or "").strip(),
        "repo_name": str(record.get("repo_name") or "").strip(),
        "mission_id": str(record.get("mission_id") or "").strip(),
        "pushed_sha": str(record.get("pushed_sha") or "").strip(),
        "branch": str(record.get("branch") or "").strip(),
        "pushed_at": str(record.get("pushed_at") or utc_now_iso()),
        "ci_status": "PENDING",
        "runs": [],
        "failed_log_excerpt": "",
        "fix_mission_id": "",
        "escalated": False,
        "consecutive_failures": 0,
        "checked_at": "",
    }
    with _FileLock(root_path / CI_WATCH_LOCK_FILE):
        state = read_ci_watch_state(root_path)
        entries = [
            e for e in state["entries"]
            if not (e.get("repo_name") == entry["repo_name"] and e.get("pushed_sha") == entry["pushed_sha"])
        ]
        entries.append(entry)
        state["entries"] = entries[-MAX_TRACKED_ENTRIES:]
        state["push_anomalies"] = [
            a for a in state["push_anomalies"]
            if str(a.get("repo_name") or "") != entry["repo_name"]
        ]
        state["updated_at"] = utc_now_iso()
        write_json_atomic(root_path / CI_WATCH_STATE_FILE, state)
    return entry


def record_push_failure(root: pathlib.Path, failure: dict) -> dict:
    """Persist a non-destructive push failure anomaly without modifying local git state."""
    root_path = pathlib.Path(root)
    anom = {
        "account": "host",
        "kind": "push_failure",
        "repo": str(failure.get("repo") or "").strip(),
        "repo_name": str(failure.get("repo_name") or "").strip(),
        "mission_id": str(failure.get("mission_id") or "").strip(),
        "branch": str(failure.get("branch") or "").strip(),
        "sha": str(failure.get("sha") or "").strip(),
        "error": str(failure.get("error") or "").strip()[-400:],
        "failed_at": str(failure.get("failed_at") or utc_now_iso()),
        "count": 1,
        "window_sec": 0,
    }
    with _FileLock(root_path / CI_WATCH_LOCK_FILE):
        state = read_ci_watch_state(root_path)
        anoms = [
            a for a in state["push_anomalies"]
            if str(a.get("repo_name") or "") != anom["repo_name"]
        ]
        anoms.append(anom)
        state["push_anomalies"] = anoms[-MAX_PUSH_ANOMALIES:]
        state["updated_at"] = utc_now_iso()
        write_json_atomic(root_path / CI_WATCH_STATE_FILE, state)
    return anom


def _default_gh_runner(cmd: list, cwd: str) -> tuple:
    run_cwd = cwd if (cwd and pathlib.Path(cwd).is_dir()) else None
    try:
        proc = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True, timeout=GH_CMD_TIMEOUT_SEC)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _fetch_commit_runs(runner: Callable, repo: str, sha: str) -> tuple:
    cmd = ["gh", "run", "list", "--commit", sha, "--json", "databaseId,workflowName,status,conclusion,url"]
    code, out, err = runner(cmd, repo)
    if code != 0:
        return None, (err or out or "gh run list failed").strip()[-300:]
    try:
        parsed = json.loads(out or "[]")
    except json.JSONDecodeError as exc:
        return None, f"invalid gh json: {exc}"
    if not isinstance(parsed, list):
        return None, "unexpected gh run list payload"
    return [r for r in parsed if isinstance(r, dict)], ""


def _fetch_failed_log_excerpt(runner: Callable, repo: str, failed_runs: list) -> str:
    for run in failed_runs:
        rid = run.get("databaseId")
        if rid in (None, ""):
            continue
        code, out, err = runner(["gh", "run", "view", str(rid), "--log-failed"], repo)
        text = (out if code == 0 else (out or err)).strip()
        if text:
            return text[-MAX_LOG_EXCERPT_CHARS:]
    return ""


def _evaluate_runs(runs: list, age_sec: float, timeout_sec: int) -> tuple:
    if not runs:
        return ("TIMEOUT" if age_sec >= timeout_sec else "PENDING"), []
    incomplete = [r for r in runs if str(r.get("status") or "").strip().lower() != "completed"]
    if incomplete:
        return ("TIMEOUT" if age_sec >= timeout_sec else "PENDING"), incomplete
    failed = [
        r for r in runs
        if str(r.get("conclusion") or "").strip().lower() not in _OK_CONCLUSIONS
    ]
    if failed:
        return "FAILURE", failed
    return "SUCCESS", []


def _fix_mission_id(repo_name: str, sha: str) -> str:
    slug = _SLUG_RE.sub("-", str(repo_name or "repo").strip()).strip("-").upper()[:16] or "REPO"
    short_sha = str(sha or "head")[:7].upper()
    return f"CI-FIX-{slug}-{short_sha}"


def _build_ci_fix_mission_opts(entry: dict) -> dict:
    repo_name = str(entry.get("repo_name") or "")
    sha = str(entry.get("pushed_sha") or "")
    mid = _fix_mission_id(repo_name, sha)
    sha_short = sha[:10]
    branch = str(entry.get("branch") or "")
    urls = ", ".join(str(r.get("url") or "") for r in (entry.get("failed_runs") or [])[:3] if r.get("url"))
    excerpt = str(entry.get("failed_log_excerpt") or "").strip()[-800:]
    parts = [f"Fix GitHub Actions CI {entry.get('ci_status', 'FAILURE')} on {repo_name} branch {branch} commit {sha_short}."]
    if urls:
        parts.append(f"Runs: {urls}.")
    if excerpt:
        parts.append(f"Failed log tail:\n{excerpt}")
    return {
        "id": mid,
        "priority": 15,
        "repo": str(entry.get("repo") or ""),
        "model": "neon",
        "title": f"Fix CI failure on {repo_name} ({sha_short})",
        "objective": " ".join(parts),
        "done_criteria": "Root cause fixed, local unit tests and harness checks PASS, changes committed cleanly.",
    }


def _enqueue_ci_fix_mission(store: TaskStore, entry: dict) -> str:
    from task.mission import cmd_mission

    opts = _build_ci_fix_mission_opts(entry)
    mid = opts["id"]
    try:
        res = cmd_mission(store, action="add", opts=opts)
        return str(res.get("id") or mid)
    except TaskError as exc:
        return mid if exc.code == "ERR_DUPLICATE_MISSION" else ""


def _build_ci_anomaly(entry: dict) -> dict:
    failed_runs = entry.get("failed_runs") or []
    return {
        "account": "host",
        "kind": "ci_failure",
        "repo": str(entry.get("repo") or ""),
        "repo_name": str(entry.get("repo_name") or ""),
        "branch": str(entry.get("branch") or ""),
        "pushed_sha": str(entry.get("pushed_sha") or ""),
        "mission_id": str(entry.get("mission_id") or ""),
        "ci_status": str(entry.get("ci_status") or "FAILURE"),
        "failed_runs": [
            {
                "databaseId": r.get("databaseId"),
                "workflowName": r.get("workflowName"),
                "conclusion": r.get("conclusion"),
                "url": r.get("url"),
            }
            for r in failed_runs[:5]
        ],
        "failed_log_excerpt": str(entry.get("failed_log_excerpt") or ""),
        "fix_mission_id": str(entry.get("fix_mission_id") or ""),
        "consecutive_failures": int(entry.get("consecutive_failures") or 0),
        "escalated": bool(entry.get("escalated")),
        "count": len(failed_runs) or 1,
        "window_sec": 0,
    }


def _collect_active_anomalies(state: dict) -> list:
    anomalies = list(state.get("push_anomalies") or [])
    latest_by_repo = {}
    for entry in state.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        rname = str(entry.get("repo_name") or entry.get("repo") or "")
        if rname:
            latest_by_repo[rname] = entry
    for entry in latest_by_repo.values():
        if entry.get("ci_status") in ("FAILURE", "TIMEOUT"):
            anomalies.append(_build_ci_anomaly(entry))
    return anomalies


def _poll_single_entry(entry: dict, runner: Callable, now_ts: float, timeout_sec: int) -> tuple:
    pushed_ts = parse_iso_ts(entry.get("pushed_at")) or now_ts
    age_sec = max(0.0, now_ts - pushed_ts)
    runs, err = _fetch_commit_runs(runner, str(entry.get("repo") or ""), str(entry.get("pushed_sha") or ""))
    if runs is None:
        return ("TIMEOUT" if age_sec >= timeout_sec else "PENDING"), [], "", err
    status, failed_runs = _evaluate_runs(runs, age_sec, timeout_sec)
    excerpt = ""
    if status in ("FAILURE", "TIMEOUT"):
        excerpt = _fetch_failed_log_excerpt(runner, str(entry.get("repo") or ""), failed_runs)
    return status, runs, excerpt, ""


def _apply_ci_transition(store: TaskStore, entry: dict, outcome: tuple, streak_map: dict, max_fix: int) -> tuple:
    status, runs, excerpt, poll_err = outcome
    rname = str(entry.get("repo_name") or entry.get("repo") or "")
    entry["checked_at"] = utc_now_iso()
    if poll_err:
        entry["last_poll_error"] = poll_err
    else:
        entry.pop("last_poll_error", None)
        entry["runs"] = runs[:10]
    if status == "PENDING":
        return False, ""
    entry["ci_status"] = status
    if status == "SUCCESS":
        streak_map[rname] = 0
        entry["consecutive_failures"] = 0
        entry["escalated"] = False
        return True, ""
    streak = int(streak_map.get(rname) or 0) + 1
    streak_map[rname] = streak
    entry["consecutive_failures"] = streak
    entry["failed_runs"] = [
        r for r in runs if str(r.get("conclusion") or "").strip().lower() not in _OK_CONCLUSIONS
    ][:5]
    entry["failed_log_excerpt"] = excerpt
    if streak >= max_fix:
        entry["escalated"] = True
        return True, ""
    entry["escalated"] = False
    if not entry.get("fix_mission_id"):
        created = _enqueue_ci_fix_mission(store, entry)
        if created:
            entry["fix_mission_id"] = created
            return True, created
    return True, ""


def _merge_polled_updates(root: pathlib.Path, updates: dict, streak_map: dict) -> dict:
    with _FileLock(root / CI_WATCH_LOCK_FILE):
        fresh = read_ci_watch_state(root)
        for idx, item in enumerate(fresh["entries"]):
            key = (str(item.get("repo_name") or ""), str(item.get("pushed_sha") or ""))
            if key in updates:
                fresh["entries"][idx] = updates[key]
        fresh["consecutive_failures"].update(streak_map)
        fresh["updated_at"] = utc_now_iso()
        write_json_atomic(root / CI_WATCH_STATE_FILE, fresh)
        return fresh


def _process_pending_entries(store: TaskStore, pending: list, streak_map: dict, cfg: dict) -> tuple:
    runner = cfg.get("gh_runner") or _default_gh_runner
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    timeout_sec = int(cfg.get("ci_timeout_sec") or DEFAULT_CI_TIMEOUT_SEC)
    max_fix = max(1, int(cfg.get("max_auto_fix_attempts") or DEFAULT_MAX_AUTO_FIX))
    updates, enqueued = {}, []
    counts = {"pending": 0, "succeeded": 0, "failed": 0}
    for entry in pending:
        outcome = _poll_single_entry(entry, runner, now_ts, timeout_sec)
        _, fix_mid = _apply_ci_transition(store, entry, outcome, streak_map, max_fix)
        if fix_mid:
            enqueued.append(fix_mid)
        st = entry.get("ci_status")
        key = "succeeded" if st == "SUCCESS" else ("failed" if st in ("FAILURE", "TIMEOUT") else "pending")
        counts[key] += 1
        updates[(str(entry.get("repo_name") or ""), str(entry.get("pushed_sha") or ""))] = entry
    return updates, enqueued, counts


def poll_post_push_ci(store: TaskStore, opts: Optional[dict] = None) -> dict:
    """Asynchronously poll GitHub Actions runs for pending pushed commits on patrol ticks."""
    cfg = opts if isinstance(opts, dict) else {}
    state = read_ci_watch_state(store.root)
    pending = [dict(e) for e in state["entries"] if isinstance(e, dict) and e.get("ci_status") == "PENDING"]
    if not pending:
        return {
            "checked": 0, "pending": 0, "succeeded": 0, "failed": 0,
            "enqueued_fix_missions": [], "anomalies": _collect_active_anomalies(state),
        }
    streak_map = dict(state.get("consecutive_failures") or {})
    updates, enqueued, counts = _process_pending_entries(store, pending, streak_map, cfg)
    merged = _merge_polled_updates(store.root, updates, streak_map)
    return {
        "checked": len(pending),
        "pending": counts["pending"],
        "succeeded": counts["succeeded"],
        "failed": counts["failed"],
        "enqueued_fix_missions": enqueued,
        "anomalies": _collect_active_anomalies(merged),
    }
