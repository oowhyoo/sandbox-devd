"""Safe host-side File-Spool executor for in-session POLICY_DECISION_DENY recovery.

Protocol (under <root>/spool/):
  1. Caller atomically writes <root>/spool/inbox/<id>.json with {id, cwd, argv, timeout_sec?}.
  2. Host dispatcher/patrol atomically claims inbox/<id>.json -> running/<id>.json.
  3. Host validates argv/cwd strictly (shell=False, no sudo/destructive/shell wrappers),
     executes directly, writes result to outbox/<id>.json, and removes running/<id>.json.
"""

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
DEFAULT_OUTBOX_TTL_SEC = 86400
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ALLOWED_COMMANDS = frozenset({
    "gtask",
    "gauto",
    "gswarm",
    "make",
    "git",
    "python3",
    "pytest",
    "go",
    "rg",
    "jq",
    "ls",
    "wc",
    "diff",
    "head",
    "tail",
    "find",
    "systemctl",
})

_BLOCKED_GIT_SUBFLAGS = frozenset({"--no-verify", "--force", "-f", "--hard"})
_BLOCKED_GIT_SUBCMDS = frozenset({"clean", "gc"})
_ALLOWED_SYSTEMCTL_VERBS = frozenset({"status", "is-active", "list-units", "list-timers", "show"})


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


def _validate_git_argv(argv: Sequence[str]) -> Optional[str]:
    args = list(argv[1:])
    if any(tok in _BLOCKED_GIT_SUBFLAGS for tok in args):
        return "blocked_git_flag"
    if any(tok in _BLOCKED_GIT_SUBCMDS for tok in args):
        return "blocked_git_subcommand"
    return None


def _validate_systemctl_argv(argv: Sequence[str]) -> Optional[str]:
    args = [a for a in argv[1:] if a != "--user" and not a.startswith("--no-")]
    if "--user" not in argv[1:]:
        return "systemctl_requires_user_scope"
    if not args or args[0] not in _ALLOWED_SYSTEMCTL_VERBS:
        return "systemctl_readonly_only"
    return None


def _validate_cwd(raw_cwd: str, allowed_roots: Sequence[pathlib.Path]) -> tuple:
    text = str(raw_cwd or "").strip()
    target = pathlib.Path(text).expanduser().resolve() if text else pathlib.Path.home().resolve()
    roots = [pathlib.Path(r).expanduser().resolve() for r in allowed_roots]
    if not any(target == r or r in target.parents for r in roots):
        return None, "cwd_outside_allowed_roots"
    if not target.is_dir():
        return None, "cwd_not_found"
    return target, None


def _validate_argv(argv: object) -> Optional[str]:
    if not isinstance(argv, list) or not argv:
        return "invalid_argv"
    if not all(isinstance(a, str) and a for a in argv):
        return "invalid_argv"
    head = argv[0]
    cmd_name = pathlib.Path(head).name
    if cmd_name not in ALLOWED_COMMANDS or "/" in head or "\\" in head:
        return f"command_not_allowed:{cmd_name}"
    if cmd_name == "git":
        return _validate_git_argv(argv)
    if cmd_name == "systemctl":
        return _validate_systemctl_argv(argv)
    return None


def _parse_timeout(raw_value: object) -> int:
    try:
        raw_t = int(raw_value or DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        raw_t = DEFAULT_TIMEOUT_SEC
    return max(1, min(MAX_TIMEOUT_SEC, raw_t))


def validate_spool_request(
    req: dict,
    fallback_id: str,
    allowed_roots: Optional[Sequence[pathlib.Path]] = None,
) -> tuple:
    if not isinstance(req, dict):
        return None, "invalid_json_object"
    req_id = str(req.get("id") or fallback_id).strip()
    if not _SAFE_ID_RE.match(req_id):
        return None, "invalid_request_id"
    argv_err = _validate_argv(req.get("argv"))
    if argv_err:
        return None, argv_err
    roots = list(allowed_roots) if allowed_roots is not None else [pathlib.Path.home()]
    cwd, cwd_err = _validate_cwd(req.get("cwd") or "", roots)
    if cwd_err:
        return None, cwd_err
    timeout_sec = _parse_timeout(req.get("timeout_sec"))
    return {"id": req_id, "cwd": cwd, "argv": list(req["argv"]), "timeout_sec": timeout_sec}, None


def _truncate_text(raw: bytes) -> tuple:
    truncated = len(raw) > MAX_OUTPUT_BYTES
    clipped = raw[:MAX_OUTPUT_BYTES] if truncated else raw
    return clipped.decode("utf-8", errors="replace"), truncated


def _run_validated_request(spec: dict) -> dict:
    started_at = utc_now_iso()
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            spec["argv"],
            cwd=str(spec["cwd"]),
            shell=False,
            capture_output=True,
            timeout=spec["timeout_sec"],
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
        "id": spec["id"],
        "status": status,
        "exit_code": exit_code,
        "cwd": str(spec["cwd"]),
        "argv": spec["argv"],
        "stdout": stdout,
        "stderr": stderr,
        "stdout_truncated": out_trunc,
        "stderr_truncated": err_trunc,
        "dur_ms": dur_ms,
        "started_at": started_at,
        "finished_at": utc_now_iso(),
    }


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
    allowed_roots: Optional[Sequence[pathlib.Path]] = None,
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
    spec, err = validate_spool_request(raw_doc, fallback_id, allowed_roots=allowed_roots)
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


def prune_spool_outbox(root: pathlib.Path, max_age_sec: int = DEFAULT_OUTBOX_TTL_SEC, now_ts: Optional[float] = None) -> int:
    dirs = ensure_spool_dirs(root)
    cutoff = (time.time() if now_ts is None else float(now_ts)) - max(60, int(max_age_sec))
    removed = 0
    for fpath in dirs["outbox"].glob("*.json"):
        try:
            if fpath.stat().st_mtime < cutoff:
                fpath.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def process_spool_inbox(
    root: pathlib.Path,
    allowed_roots: Optional[Sequence[pathlib.Path]] = None,
    max_items: int = 16,
) -> dict:
    dirs = ensure_spool_dirs(root)
    processed = []
    for inbox_path in sorted(dirs["inbox"].glob("*.json"))[: max(1, int(max_items))]:
        if inbox_path.name.startswith("."):
            continue
        running_path = _claim_request_file(inbox_path, dirs["running"])
        if running_path is None:
            continue
        try:
            res = _process_single_file(running_path, dirs["outbox"], allowed_roots=allowed_roots)
            processed.append({"id": res["id"], "status": res["status"], "exit_code": res["exit_code"]})
        finally:
            try:
                running_path.unlink(missing_ok=True)
            except OSError:
                pass
    pruned = prune_spool_outbox(root)
    return {"processed": processed, "count": len(processed), "pruned": pruned}


def _cli_main() -> int:
    default_root = pathlib.Path.home() / ".local" / "share" / "gemini-auto"
    res = process_spool_inbox(default_root)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
