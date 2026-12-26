"""Host-side File-Spool executor for in-session POLICY_DECISION_DENY recovery.

Default-trust design:
  - Any non-privileged executable runs directly via shell=False (no narrow allowlist).
  - Privilege-escalation binaries (sudo, su, doas, pkexec) are blocked by default,
    with an explicit ALLOWED_SUDO_PREFIXES hook for future selective exemptions.
Protocol (under <root>/spool/):
  1. Caller atomically writes <root>/spool/inbox/<id>.json with either:
     - Single command: {id, cwd, argv, timeout_sec?}
     - Batch commands: {id, cwd, steps: [[...], ...], parallel?: true, timeout_sec?}
  2. Host (gtask-spool.path / patrol / dispatcher) atomically claims inbox/<id>.json -> running/<id>.json.
  3. Host validates request, executes concurrently (no head-of-line blocking, shell=False),
     writes result to outbox/<id>.json, and removes running/<id>.json.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import pathlib
import re
import subprocess
import time
from typing import Optional, Sequence

from task.store import utc_now_iso, write_json_atomic

SPOOL_DIRNAME = "spool"
DEFAULT_TIMEOUT_SEC = 120
MAX_TIMEOUT_SEC = 300
MAX_OUTPUT_BYTES = 32768
DEFAULT_OUTBOX_TTL_SEC = 30 * 86400
DEFAULT_OUTBOX_MAX_BYTES = 100 * 1024 * 1024
MAX_CONCURRENT_WORKERS = 8
MAX_BATCH_STEPS = 32
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

BLOCKED_PRIVILEGE_COMMANDS = frozenset({"sudo", "su", "doas", "pkexec"})
ALLOWED_SUDO_PREFIXES: tuple = ()


def ensure_spool_dirs(root: pathlib.Path) -> dict:
    base = pathlib.Path(root) / SPOOL_DIRNAME
    dirs = {
        "base": base,
        "inbox": base / "inbox",
        "running": base / "running",
        "outbox": base / "outbox",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def _matches_sudo_exemption(argv: Sequence[str], allowed_sudo_prefixes: Sequence[Sequence[str]]) -> bool:
    if not allowed_sudo_prefixes:
        return False
    tail = [a for a in argv[1:] if a != "-n"]
    return any(len(tail) >= len(pref) and tail[: len(pref)] == list(pref) for pref in allowed_sudo_prefixes)


def _validate_argv(
    argv: object,
    allowed_sudo_prefixes: Sequence[Sequence[str]] = ALLOWED_SUDO_PREFIXES,
) -> Optional[str]:
    if not isinstance(argv, list) or not argv:
        return "invalid_argv"
    if not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
        return "invalid_argv"
    cmd_name = pathlib.Path(argv[0]).name
    if cmd_name in BLOCKED_PRIVILEGE_COMMANDS:
        if cmd_name == "sudo" and _matches_sudo_exemption(argv, allowed_sudo_prefixes):
            return None
        return f"privilege_command_blocked:{cmd_name}"
    return None


def _validate_steps(
    raw_steps: object,
    allowed_sudo_prefixes: Sequence[Sequence[str]] = ALLOWED_SUDO_PREFIXES,
) -> tuple:
    if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > MAX_BATCH_STEPS:
        return None, "invalid_steps"
    validated = []
    for step in raw_steps:
        err = _validate_argv(step, allowed_sudo_prefixes=allowed_sudo_prefixes)
        if err:
            return None, err
        validated.append(list(step))
    return validated, None


def _validate_cwd(raw_cwd: str) -> tuple:
    text = str(raw_cwd or "").strip()
    target = pathlib.Path(text).expanduser().resolve() if text else pathlib.Path.home().resolve()
    if not target.is_dir():
        return None, "cwd_not_found"
    return target, None


def _parse_timeout(raw_value: object) -> int:
    try:
        raw_t = int(raw_value or DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        raw_t = DEFAULT_TIMEOUT_SEC
    return max(1, min(MAX_TIMEOUT_SEC, raw_t))


def validate_spool_request(
    req: dict,
    fallback_id: str,
    allowed_sudo_prefixes: Sequence[Sequence[str]] = ALLOWED_SUDO_PREFIXES,
) -> tuple:
    if not isinstance(req, dict):
        return None, "invalid_json_object"
    req_id = str(req.get("id") or fallback_id).strip()
    if not _SAFE_ID_RE.match(req_id):
        return None, "invalid_request_id"
    cwd, cwd_err = _validate_cwd(req.get("cwd") or "")
    if cwd_err:
        return None, cwd_err
    timeout_sec = _parse_timeout(req.get("timeout_sec"))
    if "steps" in req:
        steps, steps_err = _validate_steps(req.get("steps"), allowed_sudo_prefixes=allowed_sudo_prefixes)
        if steps_err:
            return None, steps_err
        parallel = bool(req.get("parallel", True))
        return {"id": req_id, "cwd": cwd, "steps": steps, "parallel": parallel, "timeout_sec": timeout_sec}, None
    argv_err = _validate_argv(req.get("argv"), allowed_sudo_prefixes=allowed_sudo_prefixes)
    if argv_err:
        return None, argv_err
    return {"id": req_id, "cwd": cwd, "argv": list(req["argv"]), "timeout_sec": timeout_sec}, None


def _truncate_text(raw: bytes) -> tuple:
    truncated = len(raw) > MAX_OUTPUT_BYTES
    clipped = raw[:MAX_OUTPUT_BYTES] if truncated else raw
    return clipped.decode("utf-8", errors="replace"), truncated


def _run_argv(argv: Sequence[str], cwd: pathlib.Path, timeout_sec: int) -> dict:
    started_at = utc_now_iso()
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            shell=False,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
        stdout, out_trunc = _truncate_text(proc.stdout or b"")
        stderr, err_trunc = _truncate_text(proc.stderr or b"")
        status = "ok" if proc.returncode == 0 else "error"
        exit_code = int(proc.returncode)
    except subprocess.TimeoutExpired as exc:
        stdout, out_trunc = _truncate_text(exc.stdout or b"")
        stderr, err_trunc = _truncate_text(exc.stderr or b"")
        status = "timeout"
        exit_code = 124
    except OSError as exc:
        stdout, out_trunc = "", False
        stderr, err_trunc = str(exc), False
        status = "error"
        exit_code = 127
    dur_ms = int((time.monotonic() - t0) * 1000)
    return {
        "status": status,
        "exit_code": exit_code,
        "argv": list(argv),
        "stdout": stdout,
        "stderr": stderr,
        "stdout_truncated": out_trunc,
        "stderr_truncated": err_trunc,
        "dur_ms": dur_ms,
        "started_at": started_at,
        "finished_at": utc_now_iso(),
    }


def _summarize_batch_status(results: Sequence[dict]) -> tuple:
    if any(r["status"] == "timeout" for r in results):
        return "timeout", 124
    for r in results:
        if r["exit_code"] != 0:
            return "error", int(r["exit_code"])
    return "ok", 0


def _run_batch_request(spec: dict) -> dict:
    started_at = utc_now_iso()
    t0 = time.monotonic()
    steps = spec["steps"]
    cwd = spec["cwd"]
    timeout_sec = spec["timeout_sec"]
    if spec["parallel"] and len(steps) > 1:
        workers = min(MAX_CONCURRENT_WORKERS, len(steps))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda av: _run_argv(av, cwd, timeout_sec), steps))
    else:
        results = [_run_argv(av, cwd, timeout_sec) for av in steps]
    status, exit_code = _summarize_batch_status(results)
    return {
        "id": spec["id"],
        "status": status,
        "exit_code": exit_code,
        "cwd": str(cwd),
        "parallel": spec["parallel"],
        "count": len(results),
        "results": results,
        "dur_ms": int((time.monotonic() - t0) * 1000),
        "started_at": started_at,
        "finished_at": utc_now_iso(),
    }


def _run_validated_request(spec: dict) -> dict:
    if "steps" in spec:
        return _run_batch_request(spec)
    res = _run_argv(spec["argv"], spec["cwd"], spec["timeout_sec"])
    return {"id": spec["id"], "cwd": str(spec["cwd"]), **res}


def _claim_request_file(inbox_path: pathlib.Path, running_dir: pathlib.Path) -> Optional[pathlib.Path]:
    target = running_dir / inbox_path.name
    try:
        os.replace(inbox_path, target)
    except OSError:
        return None
    return target


def _process_single_file(
    running_path: pathlib.Path,
    outbox_dir: pathlib.Path,
    allowed_sudo_prefixes: Sequence[Sequence[str]] = ALLOWED_SUDO_PREFIXES,
) -> dict:
    fallback_id = running_path.stem
    try:
        raw_doc = json.loads(running_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result = {
            "id": fallback_id,
            "status": "rejected",
            "exit_code": 2,
            "error": f"malformed_json:{exc}",
            "finished_at": utc_now_iso(),
        }
        write_json_atomic(outbox_dir / f"{fallback_id}.json", result)
        return result
    spec, err = validate_spool_request(raw_doc, fallback_id, allowed_sudo_prefixes=allowed_sudo_prefixes)
    if err:
        req_id = str(raw_doc.get("id") or fallback_id).strip() if isinstance(raw_doc, dict) else fallback_id
        safe_name = req_id if _SAFE_ID_RE.match(req_id) else fallback_id
        result = {
            "id": safe_name,
            "status": "rejected",
            "exit_code": 2,
            "error": err,
            "finished_at": utc_now_iso(),
        }
        write_json_atomic(outbox_dir / f"{safe_name}.json", result)
        return result
    result = _run_validated_request(spec)
    write_json_atomic(outbox_dir / f"{spec['id']}.json", result)
    return result


def _execute_and_cleanup(
    running_path: pathlib.Path,
    outbox_dir: pathlib.Path,
    allowed_sudo_prefixes: Sequence[Sequence[str]],
) -> dict:
    try:
        res = _process_single_file(running_path, outbox_dir, allowed_sudo_prefixes=allowed_sudo_prefixes)
        return {"id": res["id"], "status": res["status"], "exit_code": res["exit_code"]}
    finally:
        try:
            running_path.unlink(missing_ok=True)
        except OSError:
            pass


def _claim_available_batch(dirs: dict, limit: int) -> list:
    claimed = []
    for inbox_path in sorted(dirs["inbox"].glob("*.json")):
        if len(claimed) >= limit:
            break
        if inbox_path.name.startswith("."):
            continue
        running_path = _claim_request_file(inbox_path, dirs["running"])
        if running_path is not None:
            claimed.append(running_path)
    return claimed


def _collect_outbox_entries(outbox_dir: pathlib.Path) -> tuple:
    entries = []
    total_bytes = 0
    for fpath in outbox_dir.glob("*.json"):
        try:
            st = fpath.stat()
        except OSError:
            continue
        total_bytes += st.st_size
        entries.append((st.st_mtime, st.st_size, fpath))
    entries.sort(key=lambda item: item[0])
    return entries, total_bytes


def prune_spool_outbox(
    root: pathlib.Path,
    max_age_sec: int = DEFAULT_OUTBOX_TTL_SEC,
    max_total_bytes: int = DEFAULT_OUTBOX_MAX_BYTES,
    now_ts: Optional[float] = None,
) -> int:
    dirs = ensure_spool_dirs(root)
    entries, total_bytes = _collect_outbox_entries(dirs["outbox"])
    limit = max(0, int(max_total_bytes))
    if total_bytes <= limit:
        return 0
    cutoff = (time.time() if now_ts is None else float(now_ts)) - max(60, int(max_age_sec))
    removed = 0
    for mtime, size, fpath in entries:
        if total_bytes <= limit or mtime >= cutoff:
            break
        try:
            fpath.unlink()
            total_bytes -= size
            removed += 1
        except OSError:
            continue
    return removed


def _partition_done_futures(in_flight: list, processed: list) -> list:
    still_running = []
    for fut in in_flight:
        if fut.done():
            processed.append(fut.result())
        else:
            still_running.append(fut)
    return still_running


def _submit_available(pool: ThreadPoolExecutor, dirs: dict, budget: int, allowed_sudo_prefixes: Sequence[Sequence[str]]) -> tuple:
    if budget <= 0:
        return [], 0
    claimed = _claim_available_batch(dirs, budget)
    futs = [pool.submit(_execute_and_cleanup, rp, dirs["outbox"], allowed_sudo_prefixes) for rp in claimed]
    return futs, budget - len(claimed)


def process_spool_inbox(
    root: pathlib.Path,
    allowed_sudo_prefixes: Sequence[Sequence[str]] = ALLOWED_SUDO_PREFIXES,
    max_items: int = 16,
    poll_interval_sec: float = 0.15,
) -> dict:
    dirs = ensure_spool_dirs(root)
    processed = []
    budget = max(1, int(max_items))
    in_flight = []
    delay = max(0.05, float(poll_interval_sec))
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_WORKERS) as pool:
        while True:
            new_futs, budget = _submit_available(pool, dirs, budget, allowed_sudo_prefixes)
            in_flight.extend(new_futs)
            if not in_flight:
                break
            in_flight = _partition_done_futures(in_flight, processed)
            if in_flight:
                time.sleep(delay)
    pruned = prune_spool_outbox(root)
    return {"processed": processed, "count": len(processed), "pruned": pruned}


def _cli_main() -> int:
    default_root = pathlib.Path.home() / ".local" / "share" / "gemini-auto"
    res = process_spool_inbox(default_root, max_items=64)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
