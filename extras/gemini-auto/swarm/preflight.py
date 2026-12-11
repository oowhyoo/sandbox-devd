import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
from typing import Optional

from swarm.git_ops import SwarmGitError, run_git
from swarm.lease_client import UnixLeaseClient

VALID_DIFFICULTIES = {"", "simple", "standard", "hard"}
VERIFY_HEAD_LINES = 20
VERIFY_TAIL_LINES = 25
RESPONSE_HEAD_LINES = 10
RESPONSE_TAIL_LINES = 15
MAX_PREVIEW_LINE_CHARS = 400
TTL_RENEW_FLOOR_SEC = 1800

BASE_SUMMARY_FIELDS = (
    "task_id",
    "title",
    "status",
    "difficulty",
    "branch",
    "commit_sha",
    "summary",
    "chat_url",
)
DIAGNOSTIC_STATUSES = {"NEEDS_REPAIR", "HALTED"}


def atomic_write_json(path: pathlib.Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cap_single_line(line: str, limit: int = MAX_PREVIEW_LINE_CHARS) -> str:
    if len(line) <= limit:
        return line
    half = max(16, limit // 2)
    omitted = len(line) - (half * 2)
    return f"{line[:half]} ...[omitted {omitted} chars]... {line[-half:]}"


def middle_out_lines(text: str, head_lines: int, tail_lines: int, log_path: str = "") -> str:
    norm = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not norm:
        return ""
    lines = norm.split("\n")
    total = len(lines)
    if total <= head_lines + tail_lines:
        return "\n".join(_cap_single_line(ln) for ln in lines)
    head = [_cap_single_line(ln) for ln in lines[:head_lines]]
    tail = [_cap_single_line(ln) for ln in lines[-tail_lines:]]
    omitted = total - head_lines - tail_lines
    hint = f"; inspect {log_path}" if log_path else ""
    marker = f"... [omitted {omitted} lines ({total} total){hint}] ..."
    return "\n".join(head + [marker] + tail)


def _diagnostic_summary_fields(task: dict) -> dict:
    extra = {
        "worktree": str(task.get("worktree") or ""),
        "verify_output": str(task.get("verify_output") or ""),
        "latest_response": str(task.get("latest_response") or ""),
    }
    vlog = str(task.get("verify_log") or "")
    if vlog:
        extra["verify_log"] = vlog
        if task.get("verify_lines"):
            extra["verify_lines"] = int(task["verify_lines"])
    rlog = str(task.get("response_log") or "")
    if rlog:
        extra["response_log"] = rlog
    return extra


def format_task_summary(task: dict) -> dict:
    out = {k: task.get(k, "") for k in BASE_SUMMARY_FIELDS}
    if task.get("status") in DIAGNOSTIC_STATUSES:
        out.update(_diagnostic_summary_fields(task))
    return out


def _validate_single_task(item: object, seen: set) -> str:
    if not isinstance(item, dict):
        raise SwarmGitError("ERR_INVALID_PLAN", "each task entry must be a JSON object", exit_code=2)
    tid = str(item.get("task_id") or "").strip()
    if not tid or "/" in tid or ".." in tid:
        raise SwarmGitError("ERR_INVALID_PLAN", f"invalid or missing task_id: {tid!r}", exit_code=2)
    if tid in seen:
        raise SwarmGitError("ERR_DUPLICATE_TASK_ID", f"duplicate task_id in plan: {tid}", exit_code=2)
    diff = str(item.get("difficulty") or "").strip().lower()
    if diff not in VALID_DIFFICULTIES:
        raise SwarmGitError("ERR_INVALID_DIFFICULTY", f"unsupported difficulty {diff!r} for task {tid}", exit_code=2)
    seen.add(tid)
    return tid


def _validate_task_deps(item: dict, all_ids: set) -> None:
    tid = str(item["task_id"]).strip()
    for dep in item.get("depends_on") or []:
        dep_id = str(dep).strip()
        if dep_id == tid or dep_id not in all_ids:
            raise SwarmGitError("ERR_UNKNOWN_DEPENDENCY", f"task {tid} depends on unknown/self task {dep_id!r}", exit_code=2)


def validate_tasks_schema(tasks: object, existing_ids: Optional[set] = None) -> list:
    if not isinstance(tasks, list) or not tasks:
        raise SwarmGitError("ERR_EMPTY_PLAN", "plan must contain a non-empty 'tasks' list", exit_code=2)
    known, seen_new = set(existing_ids or ()), set()
    for item in tasks:
        tid = _validate_single_task(item, seen_new)
        if tid in known:
            raise SwarmGitError("ERR_DUPLICATE_TASK_ID", f"task_id already registered: {tid}", exit_code=2)
    all_ids = known | seen_new
    for item in tasks:
        _validate_task_deps(item, all_ids)
    return tasks


def _read_plan_text(plan_arg: str, stdin_text: Optional[str]) -> str:
    spec = (plan_arg or "").strip()
    if not spec:
        raise SwarmGitError("ERR_MISSING_PLAN", "missing --plan (<path> or '-' for stdin)", exit_code=2)
    if spec == "-":
        if stdin_text is not None:
            return stdin_text
        if sys.stdin.isatty():
            raise SwarmGitError("ERR_EMPTY_PLAN", "--plan - expects plan JSON on stdin (got interactive TTY)", exit_code=2)
        return sys.stdin.read()
    path = pathlib.Path(spec).expanduser()
    if not path.is_file():
        raise SwarmGitError("ERR_PLAN_NOT_FOUND", f"plan file not found: {path}", exit_code=2)
    return path.read_text(encoding="utf-8")


def load_and_validate_plan(plan_arg: str, stdin_text: Optional[str] = None) -> list:
    raw = _read_plan_text(plan_arg, stdin_text).strip()
    if not raw:
        raise SwarmGitError("ERR_EMPTY_PLAN", "plan JSON input is empty", exit_code=2)
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SwarmGitError("ERR_INVALID_PLAN_JSON", f"invalid plan JSON: {exc}", exit_code=2) from exc
    tasks = doc.get("tasks") if isinstance(doc, dict) else doc
    return validate_tasks_schema(tasks)


def _read_json_safe(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def refresh_guard_control(state_root: pathlib.Path, now: Optional[float] = None) -> bool:
    ctl_path = state_root / "state" / "control.json"
    ctl = _read_json_safe(ctl_path)
    if not ctl or ctl.get("mode") == "login":
        return False
    status = _read_json_safe(state_root / "state" / "status.json")
    if status.get("stop_reason") in ("captcha_challenge", "auth_required"):
        return False
    ts = now if now is not None else time.time()
    ttl = int(ctl.get("ttl_sec") or 0)
    started = float(ctl.get("started_at") or 0.0)
    low_ttl = ttl > 0 and (ttl - (ts - started)) < TTL_RENEW_FLOOR_SEC
    if ctl.get("mode") != "standby" and status.get("mode") != "standby" and not low_ttl:
        return False
    ctl["mode"] = "guard"
    ctl["started_at"] = ts
    atomic_write_json(ctl_path, ctl)
    return True


def ensure_supervisor_awake(state_root: pathlib.Path, client: UnixLeaseClient, require_online: bool = True) -> dict:
    refresh_guard_control(state_root)
    if not require_online and not client.sock_path.exists():
        return {"ok": True, "skipped": True}
    code, doc = client.wake_supervisor()
    if code == 200 and doc.get("ok"):
        return doc
    err = (doc.get("error") or {}) if isinstance(doc, dict) else {}
    raise SwarmGitError(err.get("code") or f"HTTP_{code}", err.get("message") or "supervisor unavailable", exit_code=2)


def discard_empty_run(manifest: dict, run_dir: pathlib.Path) -> None:
    repo = pathlib.Path(manifest.get("repo") or "")
    rid = manifest.get("run_id") or run_dir.name
    if repo.is_dir():
        run_git(repo, ["update-ref", "-d", f"refs/swarm/{rid}/baseline"], check=False)
    shutil.rmtree(run_dir, ignore_errors=True)


def prune_stale_empty_runs(swarms_dir: pathlib.Path, max_age_sec: float = 1800.0, now: Optional[float] = None) -> int:
    if not swarms_dir.is_dir():
        return 0
    ts = now if now is not None else time.time()
    removed = 0
    for child in list(swarms_dir.iterdir()):
        if not child.is_dir():
            continue
        manifest = _read_json_safe(child / "manifest.json")
        if manifest.get("state") != "INITIALIZED" or manifest.get("tasks"):
            continue
        stamp = float(manifest.get("updated_at") or manifest.get("created_at") or 0.0)
        if stamp > 0 and (ts - stamp) >= max_age_sec:
            discard_empty_run(manifest, child)
            removed += 1
    return removed
