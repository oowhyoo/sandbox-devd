"""Default-trust 24x7 Condition Watchers (0-token pre-check) & ambient_patrol.jsonl log.

All subprocess probes run with shell=False and default-trust privilege filtering
matching task/spool.py (blocking sudo/su/doas/pkexec by default).
"""

import datetime
import hashlib
import json
import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from task.schedule import compute_next_run_at, is_time_deferred
from task.spool import _validate_argv
from task.store import TaskError, TaskStore, _FileLock, utc_now_iso, write_json_atomic, write_text_atomic

WATCHER_STATE_FILE = "watcher_state.json"
WATCHER_STATE_LOCK = ".watcher_state.lock"
AMBIENT_PATROL_LOG_REL = pathlib.Path("audits") / "ambient_patrol.jsonl"
AMBIENT_PATROL_LOCK_REL = pathlib.Path("audits") / ".ambient_patrol.lock"
DEFAULT_WATCH_TIMEOUT_SEC = 15
MAX_WATCH_TIMEOUT_SEC = 120
MAX_WATCH_DELTA_CHARS = 4096
MAX_FILE_TAIL_BYTES = 65536
MAX_AMBIENT_LOG_BYTES = 2 * 1024 * 1024
AMBIENT_SUMMARY_LIMIT = 5
VALID_WATCH_KINDS = ("argv", "git_head", "http_digest", "file_cursor")
VALID_ARGV_TRIGGERS = ("stdout_hash_change", "exit_nonzero", "any")
VALID_AMBIENT_OUTCOMES = ("clean", "auto_healed", "needs_decision")
DEFAULT_DRIFT_PATROL_ID = "NORN-DRIFT-PATROL"
DEFAULT_DRIFT_PATROL_REPO = "/home/ffmx_debian/projects/sandbox-devd"
_NON_CODE_TASK_TYPES = frozenset({"", "audit", "research", "review", "docs", "patrol"})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bound_watch_delta(text: str, limit: int = MAX_WATCH_DELTA_CHARS) -> str:
    """Clip raw probe delta output to <= limit chars (default 4096)."""
    clean = str(text or "").strip()
    if len(clean) <= limit:
        return clean
    marker = "\n...[truncated]"
    keep = max(0, limit - len(marker))
    return clean[:keep] + marker


def _parse_timeout(raw: object) -> int:
    try:
        val = int(raw if raw is not None else DEFAULT_WATCH_TIMEOUT_SEC)
    except (TypeError, ValueError) as exc:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid watch timeout_sec: {raw!r}", 2) from exc
    return max(1, min(MAX_WATCH_TIMEOUT_SEC, val))


def _normalize_argv_watch(spec: dict, timeout_sec: int) -> dict:
    argv = spec.get("argv")
    err = _validate_argv(argv)
    if err:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid watch argv ({err})", 2)
    trigger = str(spec.get("trigger") or "stdout_hash_change").strip().lower()
    if trigger not in VALID_ARGV_TRIGGERS:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid watch trigger {trigger!r}", 2)
    out = {"kind": "argv", "argv": list(argv), "trigger": trigger, "timeout_sec": timeout_sec}
    cwd = str(spec.get("cwd") or "").strip()
    if cwd:
        out["cwd"] = cwd
    return out


def _normalize_git_head_watch(spec: dict, timeout_sec: int) -> dict:
    out = {"kind": "git_head", "timeout_sec": timeout_sec}
    cwd = str(spec.get("cwd") or "").strip()
    if cwd:
        out["cwd"] = cwd
    rel_path = str(spec.get("path") or "").strip().lstrip("/")
    if rel_path:
        out["path"] = rel_path
    return out


def _normalize_http_digest_watch(spec: dict, timeout_sec: int) -> dict:
    url = str(spec.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise TaskError("ERR_INVALID_ARGS", f"http_digest watch requires http(s) url, got {url!r}", 2)
    out = {"kind": "http_digest", "url": url, "timeout_sec": timeout_sec}
    json_path = str(spec.get("json_path") or "").strip()
    if json_path:
        out["json_path"] = json_path
    headers = spec.get("headers")
    if isinstance(headers, dict) and headers:
        out["headers"] = {str(k): str(v) for k, v in headers.items()}
    return out


def _normalize_file_cursor_watch(spec: dict, timeout_sec: int) -> dict:
    fpath = str(spec.get("path") or "").strip()
    if not fpath:
        raise TaskError("ERR_INVALID_ARGS", "file_cursor watch requires path", 2)
    return {"kind": "file_cursor", "path": fpath, "timeout_sec": timeout_sec}


def normalize_watch_spec(raw: object) -> Optional[dict]:
    """Validate and canonicalize an optional watch dict or JSON string."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TaskError("ERR_INVALID_ARGS", f"Invalid watch JSON: {exc}", 2) from exc
    if not isinstance(raw, dict):
        raise TaskError("ERR_INVALID_ARGS", "watch must be a JSON object", 2)
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in VALID_WATCH_KINDS:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid watch kind {kind!r} (expected {', '.join(VALID_WATCH_KINDS)})", 2)
    timeout_sec = _parse_timeout(raw.get("timeout_sec"))
    normalizers = {
        "argv": _normalize_argv_watch,
        "git_head": _normalize_git_head_watch,
        "http_digest": _normalize_http_digest_watch,
        "file_cursor": _normalize_file_cursor_watch,
    }
    return normalizers[kind](raw, timeout_sec)


def _resolve_cwd(spec: dict, default_cwd: str = "") -> str:
    raw = str(spec.get("cwd") or default_cwd or "").strip()
    target = pathlib.Path(raw).expanduser().resolve() if raw else pathlib.Path.home().resolve()
    return str(target)


def _probe_argv(spec: dict, prev_state: dict, default_cwd: str = "") -> dict:
    cwd = _resolve_cwd(spec, default_cwd)
    if not pathlib.Path(cwd).is_dir():
        return {"status": "DELTA", "fingerprint": "cwd_missing", "delta": bound_watch_delta(f"watch cwd missing: {cwd}"), "meta": {}}
    try:
        proc = subprocess.run(
            list(spec["argv"]),
            cwd=cwd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=int(spec.get("timeout_sec") or DEFAULT_WATCH_TIMEOUT_SEC),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "DELTA", "fingerprint": _sha256_text(str(exc)), "delta": bound_watch_delta(f"argv probe error: {exc}"), "meta": {}}
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    fp = _sha256_text(stdout)
    prev_fp = str(prev_state.get("last_fingerprint") or "")
    trigger = spec.get("trigger") or "stdout_hash_change"
    if trigger == "exit_nonzero":
        triggered = proc.returncode != 0
    elif trigger == "any":
        triggered = proc.returncode != 0 or fp != prev_fp
    else:
        triggered = fp != prev_fp
    if not triggered:
        return {"status": "NO_DELTA", "fingerprint": fp, "delta": "", "meta": {"returncode": proc.returncode}}
    parts = [f"argv rc={proc.returncode}"]
    if stdout.strip():
        parts.append(stdout.strip())
    if stderr.strip():
        parts.append(f"stderr:\n{stderr.strip()}")
    return {"status": "DELTA", "fingerprint": fp, "delta": bound_watch_delta("\n".join(parts)), "meta": {"returncode": proc.returncode}}


def _git_log_summary(cwd: str, prev_fp: str, cur_fp: str, rel_path: str, timeout_sec: int) -> str:
    if not prev_fp or rel_path:
        return f"git_head ({rel_path or 'HEAD'}): {prev_fp[:12] or 'initial'} -> {cur_fp[:12]}"
    args = ["git", "log", "--oneline", "-n", "10", f"{prev_fp}..{cur_fp}"]
    proc = subprocess.run(args, cwd=cwd, shell=False, capture_output=True, text=True, timeout=timeout_sec, check=False)
    lines = proc.stdout.strip() if proc.returncode == 0 else ""
    header = f"git_head changed: {prev_fp[:12]} -> {cur_fp[:12]}"
    return f"{header}\n{lines}" if lines else header


def _probe_git_head(spec: dict, prev_state: dict, default_cwd: str = "") -> dict:
    cwd = _resolve_cwd(spec, default_cwd)
    rel_path = str(spec.get("path") or "").strip()
    rev = f"HEAD:{rel_path}" if rel_path else "HEAD"
    timeout_sec = int(spec.get("timeout_sec") or DEFAULT_WATCH_TIMEOUT_SEC)
    try:
        proc = subprocess.run(
            ["git", "rev-parse", rev], cwd=cwd, shell=False, capture_output=True, text=True, timeout=timeout_sec, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "DELTA", "fingerprint": _sha256_text(str(exc)), "delta": bound_watch_delta(f"git_head error: {exc}"), "meta": {}}
    if proc.returncode != 0:
        err_txt = (proc.stderr or proc.stdout or "git rev-parse failed").strip()
        return {"status": "DELTA", "fingerprint": _sha256_text(err_txt), "delta": bound_watch_delta(f"git_head failed: {err_txt}"), "meta": {}}
    cur_fp = proc.stdout.strip()
    prev_fp = str(prev_state.get("last_fingerprint") or "")
    if prev_fp and cur_fp == prev_fp:
        return {"status": "NO_DELTA", "fingerprint": cur_fp, "delta": "", "meta": {"rev": rev}}
    delta = _git_log_summary(cwd, prev_fp, cur_fp, rel_path, timeout_sec)
    return {"status": "DELTA", "fingerprint": cur_fp, "delta": bound_watch_delta(delta), "meta": {"rev": rev}}


def _default_http_fetch(url: str, timeout_sec: int, headers: dict) -> str:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read(256 * 1024).decode("utf-8", errors="replace")


def _extract_json_path(obj: object, json_path: str) -> object:
    cur = obj
    for seg in json_path.split("."):
        key = seg.strip()
        if not key:
            continue
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        elif isinstance(cur, list) and key.isdigit() and int(key) < len(cur):
            cur = cur[int(key)]
        else:
            return None
    return cur


def _normalize_http_payload(body: str, json_path: str) -> str:
    if json_path:
        parsed = json.loads(body)
        subset = _extract_json_path(parsed, json_path)
        return json.dumps(subset, sort_keys=True, ensure_ascii=False)
    try:
        return json.dumps(json.loads(body), sort_keys=True, ensure_ascii=False)
    except json.JSONDecodeError:
        return "\n".join(line.strip() for line in body.splitlines() if line.strip())


def _probe_http_digest(spec: dict, prev_state: dict, fetcher: Optional[Callable] = None) -> dict:
    fetch_fn = fetcher or _default_http_fetch
    timeout_sec = int(spec.get("timeout_sec") or DEFAULT_WATCH_TIMEOUT_SEC)
    try:
        body = fetch_fn(spec["url"], timeout_sec, dict(spec.get("headers") or {}))
        normalized = _normalize_http_payload(body, str(spec.get("json_path") or ""))
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
        return {"status": "DELTA", "fingerprint": _sha256_text(str(exc)), "delta": bound_watch_delta(f"http_digest error: {exc}"), "meta": {}}
    fp = _sha256_text(normalized)
    prev_fp = str(prev_state.get("last_fingerprint") or "")
    if prev_fp and fp == prev_fp:
        return {"status": "NO_DELTA", "fingerprint": fp, "delta": "", "meta": {}}
    delta = f"http_digest changed ({spec['url']}):\n{normalized}"
    return {"status": "DELTA", "fingerprint": fp, "delta": bound_watch_delta(delta), "meta": {}}


def _read_file_tail(fpath: pathlib.Path, size: int, prev_size: int) -> tuple:
    with open(fpath, "rb") as fh:
        tail_start = max(0, size - MAX_FILE_TAIL_BYTES)
        fh.seek(tail_start)
        tail_bytes = fh.read(MAX_FILE_TAIL_BYTES)
        if 0 < prev_size < size and (size - prev_size) <= MAX_FILE_TAIL_BYTES:
            fh.seek(prev_size)
            diff_bytes = fh.read(size - prev_size)
        else:
            diff_bytes = tail_bytes[-MAX_WATCH_DELTA_CHARS:]
    return tail_bytes, diff_bytes


def _probe_file_cursor(spec: dict, prev_state: dict) -> dict:
    fpath = pathlib.Path(spec["path"]).expanduser()
    if not fpath.is_file():
        fp = "missing"
        prev_fp = str(prev_state.get("last_fingerprint") or "")
        if prev_fp == fp:
            return {"status": "NO_DELTA", "fingerprint": fp, "delta": "", "meta": {"size": 0}}
        return {"status": "DELTA", "fingerprint": fp, "delta": bound_watch_delta(f"file_cursor missing: {fpath}"), "meta": {"size": 0}}
    st = fpath.stat()
    prev_size = int(prev_state.get("last_size") or 0)
    tail_bytes, diff_bytes = _read_file_tail(fpath, st.st_size, prev_size)
    tail_sha = _sha256_bytes(tail_bytes)
    fp = _sha256_text(f"{st.st_size}:{st.st_mtime_ns}:{tail_sha}")
    prev_fp = str(prev_state.get("last_fingerprint") or "")
    meta = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "tail_sha256": tail_sha}
    if prev_fp and fp == prev_fp:
        return {"status": "NO_DELTA", "fingerprint": fp, "delta": "", "meta": meta}
    snippet = diff_bytes.decode("utf-8", errors="replace").strip()
    delta = f"file_cursor changed ({fpath}, size={st.st_size}):\n{snippet}"
    return {"status": "DELTA", "fingerprint": fp, "delta": bound_watch_delta(delta), "meta": meta}


def run_watch_probe(
    spec: dict,
    prev_state: Optional[dict] = None,
    default_cwd: str = "",
    fetcher: Optional[Callable] = None,
) -> dict:
    """Execute one condition watch probe and return {status, fingerprint, delta, meta}."""
    norm = normalize_watch_spec(spec)
    prev = prev_state if isinstance(prev_state, dict) else {}
    kind = norm["kind"]
    if kind == "argv":
        return _probe_argv(norm, prev, default_cwd=default_cwd)
    if kind == "git_head":
        return _probe_git_head(norm, prev, default_cwd=default_cwd)
    if kind == "http_digest":
        return _probe_http_digest(norm, prev, fetcher=fetcher)
    return _probe_file_cursor(norm, prev)


def _empty_watcher_state() -> dict:
    return {"version": 1, "watchers": {}, "total_zero_token_skips": 0}


def read_watcher_state(root: pathlib.Path) -> dict:
    path = pathlib.Path(root) / WATCHER_STATE_FILE
    if not path.is_file():
        return _empty_watcher_state()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_watcher_state()
    if not isinstance(doc, dict):
        return _empty_watcher_state()
    watchers = doc.get("watchers") if isinstance(doc.get("watchers"), dict) else {}
    total = int(doc.get("total_zero_token_skips") or 0)
    return {"version": 1, "watchers": watchers, "total_zero_token_skips": total}


def _update_watcher_state(root: pathlib.Path, updates: dict) -> dict:
    root_path = pathlib.Path(root)
    with _FileLock(root_path / WATCHER_STATE_LOCK):
        state = read_watcher_state(root_path)
        watchers = state["watchers"]
        for mid, entry in updates.items():
            prev = dict(watchers.get(mid) or {})
            skips = int(prev.get("zero_token_skips") or 0) + int(entry.get("skip_inc") or 0)
            deltas = int(prev.get("deltas_triggered") or 0) + int(entry.get("delta_inc") or 0)
            merged = {
                **prev,
                "kind": entry["kind"],
                "last_probe_at": entry["last_probe_at"],
                "last_fingerprint": entry["last_fingerprint"],
                "last_status": entry["last_status"],
                "zero_token_skips": skips,
                "deltas_triggered": deltas,
            }
            if "last_size" in entry:
                merged["last_size"] = entry["last_size"]
            watchers[mid] = merged
        state["total_zero_token_skips"] = sum(
            int(v.get("zero_token_skips") or 0) for v in watchers.values() if isinstance(v, dict)
        )
        write_json_atomic(root_path / WATCHER_STATE_FILE, state)
        return state


def _done_id_set(doc: dict) -> set:
    done = {str(x).strip() for x in (doc.get("done_ids") or ()) if str(x).strip()}
    for item in doc.get("missions") or ():
        if isinstance(item, dict) and str(item.get("status") or "").upper() == "DONE":
            mid = str(item.get("id") or "").strip()
            if mid:
                done.add(mid)
    return done


def _is_watch_mission_due(mission: dict, done_ids: set, now_ts: float) -> bool:
    if not isinstance(mission, dict) or str(mission.get("status") or "").upper() != "PENDING":
        return False
    if not isinstance(mission.get("watch"), dict):
        return False
    if str(mission.get("watch_delta") or "").strip():
        return False
    if is_time_deferred(mission.get("run_at"), now_ts=now_ts):
        return False
    deps = mission.get("depends_on") or ()
    return all(str(d).strip() in done_ids for d in deps if str(d).strip())


def _default_watch_worktree(mission: dict) -> None:
    raw_wt = mission.get("worktree")
    if raw_wt not in (None, ""):
        return
    if str(mission.get("integration_branch") or "").strip():
        return
    task_type = str(mission.get("task_type") or "").strip().lower()
    if mission.get("read_only") or task_type in _NON_CODE_TASK_TYPES:
        mission["worktree"] = False


def _advance_mission_run_at(mission: dict, now_dt: datetime.datetime) -> str:
    recur = str(mission.get("recur") or "").strip()
    if recur:
        try:
            nxt = compute_next_run_at(recur, now_dt=now_dt, prev_run_at=mission.get("run_at"))
            mission["run_at"] = nxt
            return nxt
        except ValueError:
            pass
    nxt = (now_dt + datetime.timedelta(minutes=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    mission["run_at"] = nxt
    return nxt


def _probe_single_mission(mission: dict, prev_state: dict, fetcher: Optional[Callable]) -> tuple:
    try:
        spec = normalize_watch_spec(mission["watch"])
    except TaskError as exc:
        kind = str((mission.get("watch") or {}).get("kind") or "unknown")
        probe = {"status": "DELTA", "fingerprint": "invalid_spec", "delta": bound_watch_delta(str(exc)), "meta": {}}
        return kind, probe
    probe = run_watch_probe(spec, prev_state=prev_state, default_cwd=str(mission.get("repo") or ""), fetcher=fetcher)
    return spec["kind"], probe


def _build_watcher_state_entry(kind: str, probe: dict, now_iso: str) -> dict:
    is_delta = probe["status"] == "DELTA"
    entry = {
        "kind": kind,
        "last_probe_at": now_iso,
        "last_fingerprint": probe["fingerprint"],
        "last_status": probe["status"],
        "skip_inc": 0 if is_delta else 1,
        "delta_inc": 1 if is_delta else 0,
    }
    meta = probe.get("meta") or {}
    if "size" in meta:
        entry["last_size"] = int(meta["size"])
    return entry


def _apply_probe_to_mission(mission: dict, probe: dict, now_dt: datetime.datetime, dry_run: bool) -> bool:
    if dry_run:
        return False
    if probe["status"] == "DELTA":
        mission["watch_delta"] = bound_watch_delta(probe.get("delta") or "")
        _default_watch_worktree(mission)
    else:
        _advance_mission_run_at(mission, now_dt)
    return True


def evaluate_due_watchers(
    root: pathlib.Path,
    doc: dict,
    now_ts: float,
    dry_run: bool = False,
    fetcher: Optional[Callable] = None,
) -> dict:
    """Run 0-token pre-dispatch condition probes on due PENDING watch missions."""
    root_path = pathlib.Path(root)
    done_ids = _done_id_set(doc)
    wstate = read_watcher_state(root_path)
    now_dt = datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc)
    now_iso = utc_now_iso()
    skipped, triggered, updates, changed = [], [], {}, False
    for mission in doc.get("missions") or ():
        if not _is_watch_mission_due(mission, done_ids, now_ts):
            continue
        mid = str(mission.get("id") or "").strip()
        if not mid:
            continue
        kind, probe = _probe_single_mission(mission, wstate["watchers"].get(mid) or {}, fetcher)
        updates[mid] = _build_watcher_state_entry(kind, probe, now_iso)
        (triggered if probe["status"] == "DELTA" else skipped).append(mid)
        changed = _apply_probe_to_mission(mission, probe, now_dt, dry_run) or changed
    if updates and not dry_run:
        _update_watcher_state(root_path, updates)
    return {"skipped": skipped, "triggered": triggered, "changed": changed}


def attach_watch_field(card: dict, cfg_opts: dict) -> None:
    """Validate and attach optional watch spec from cfg_opts ('watch' or 'watch_json')."""
    raw = cfg_opts.get("watch")
    if raw in (None, ""):
        raw = cfg_opts.get("watch_json")
    spec = normalize_watch_spec(raw)
    if spec is None:
        return
    card["watch"] = spec
    _default_watch_worktree(card)


def _read_jsonl_rows(path: pathlib.Path) -> list:
    if not path.is_file():
        return []
    rows = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                rec = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                rows.append(rec)
    except OSError:
        return []
    return rows


def _trim_jsonl_lines_to_cap(lines: list, max_bytes: int = MAX_AMBIENT_LOG_BYTES) -> str:
    encoded = [ln.encode("utf-8") for ln in lines]
    total = sum(len(b) + 1 for b in encoded)
    idx = 0
    while total > max_bytes and idx < len(encoded) - 1:
        total -= len(encoded[idx]) + 1
        idx += 1
    kept = lines[idx:]
    return ("\n".join(kept) + "\n") if kept else ""


def append_ambient_patrol_log(
    root: pathlib.Path,
    mission_id: str,
    outcome: str,
    summary: str,
    evidence: str = "",
) -> dict:
    """Append a deduped structured ambient patrol outcome to audits/ambient_patrol.jsonl."""
    mid = str(mission_id or "").strip()
    out_val = str(outcome or "").strip().lower()
    if not mid:
        raise TaskError("ERR_INVALID_ARGS", "ambient patrol log requires mission_id", 2)
    if out_val not in VALID_AMBIENT_OUTCOMES:
        raise TaskError(
            "ERR_INVALID_ARGS",
            f"Invalid ambient patrol outcome {out_val!r} (expected {', '.join(VALID_AMBIENT_OUTCOMES)})",
            2,
        )
    clean_summary = str(summary or "").strip()[:300]
    clean_evidence = str(evidence or "").strip()[:400]
    fp = _sha256_text(f"{mid}|{out_val}|{clean_summary}|{clean_evidence}")
    root_path = pathlib.Path(root)
    log_path = root_path / AMBIENT_PATROL_LOG_REL
    lock_path = root_path / AMBIENT_PATROL_LOCK_REL
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _FileLock(lock_path):
        existing = _read_jsonl_rows(log_path)
        for prev in reversed(existing[-50:]):
            if str(prev.get("fingerprint") or "") == fp:
                return {"ok": True, "deduped": True, "fingerprint": fp, "record": prev}
        record = {
            "ts": utc_now_iso(),
            "mission_id": mid,
            "outcome": out_val,
            "summary": clean_summary,
            "evidence": clean_evidence,
            "fingerprint": fp,
        }
        existing.append(record)
        lines = [json.dumps(r, ensure_ascii=False) for r in existing]
        write_text_atomic(log_path, _trim_jsonl_lines_to_cap(lines))
    return {"ok": True, "deduped": False, "fingerprint": fp, "record": record}


def read_ambient_patrol_log(root: pathlib.Path, limit: int = 20, mission_id: str = "") -> list:
    rows = _read_jsonl_rows(pathlib.Path(root) / AMBIENT_PATROL_LOG_REL)
    mid_filter = str(mission_id or "").strip()
    if mid_filter:
        rows = [r for r in rows if str(r.get("mission_id") or "") == mid_filter]
    cap = max(1, int(limit or 20))
    return rows[-cap:]


def _infer_ambient_outcome(mission: dict, notes: str) -> str:
    status = str(mission.get("status") or "").upper()
    lower = str(notes or "").lower()
    if status == "PARKED_NEEDS_DECISION" or "needs_decision" in lower or "needs human" in lower or "escalat" in lower:
        return "needs_decision"
    heal_tokens = ("auto_healed", "healed", "fixed", "repaired", "enqueued", "restarted", "committed")
    if any(tok in lower for tok in heal_tokens):
        return "auto_healed"
    return "clean"


def record_watch_mission_completion(root: pathlib.Path, mission: dict, notes: str = "") -> Optional[dict]:
    """Automatically record a structured ambient_patrol.jsonl entry when a watch mission completes."""
    if not isinstance(mission, dict) or not isinstance(mission.get("watch"), dict):
        return None
    if str(mission.get("status") or "").upper() != "DONE":
        return None
    mid = str(mission.get("id") or "").strip()
    if not mid:
        return None
    outcome = _infer_ambient_outcome(mission, notes)
    summary = str(notes or "").strip()[:240] or f"Watch mission {mid} completed"
    evidence = str(mission.get("watch_delta") or "").strip()[:240]
    return append_ambient_patrol_log(root, mid, outcome, summary, evidence=evidence)


def build_watchers_summary(root: pathlib.Path, recent_limit: int = AMBIENT_SUMMARY_LIMIT) -> dict:
    """Build concise watchers_summary for patrol_status.json."""
    root_path = pathlib.Path(root)
    state = read_watcher_state(root_path)
    recent = read_ambient_patrol_log(root_path, limit=recent_limit)
    return {
        "total_zero_token_skips": int(state.get("total_zero_token_skips") or 0),
        "watcher_count": len(state.get("watchers") or {}),
        "recent_ambient_patrol": recent,
    }


def _load_missions_doc_for_migration(target_path: pathlib.Path) -> tuple:
    if not target_path.is_file():
        return None, "missions_json_missing"
    try:
        doc = json.loads(target_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "missions_json_invalid"
    if not isinstance(doc, dict) or not isinstance(doc.get("missions"), list):
        return None, "missions_list_missing"
    return doc, ""


def attach_drift_patrol_watcher(mpath: pathlib.Path, cwd: str = DEFAULT_DRIFT_PATROL_REPO) -> dict:
    """Idempotently attach git_head watcher to NORN-DRIFT-PATROL in missions.json under .missions.lock."""
    target_path = pathlib.Path(mpath)
    watch_spec = normalize_watch_spec({"kind": "git_head", "cwd": cwd})
    with _FileLock(target_path.with_name(".missions.lock")):
        doc, err = _load_missions_doc_for_migration(target_path)
        if err:
            return {"ok": False, "updated": False, "reason": err}
        target = next((m for m in doc["missions"] if isinstance(m, dict) and m.get("id") == DEFAULT_DRIFT_PATROL_ID), None)
        if target is None:
            return {"ok": False, "updated": False, "reason": "mission_not_found"}
        updated = target.get("watch") != watch_spec or target.get("worktree") is not False
        target["watch"] = watch_spec
        target["worktree"] = False
        if updated:
            write_json_atomic(target_path, doc)
    return {"ok": True, "updated": updated, "mission_id": DEFAULT_DRIFT_PATROL_ID, "watch": watch_spec}


def add_watch_parser(sub) -> None:
    p_watch = sub.add_parser("watch", help="Inspect condition watchers and ambient_patrol.jsonl log")
    p_watch.add_argument("action", nargs="?", default="log", help="log | status | migrate-drift")
    p_watch.add_argument("--limit", type=int, default=20, help="Max ambient patrol entries to display")
    p_watch.add_argument("--mission", default="", help="Mission ID filter or target for --add")
    p_watch.add_argument("--add", action="store_true", help="Append a structured ambient_patrol.jsonl entry")
    p_watch.add_argument("--outcome", default="clean", help="clean | auto_healed | needs_decision")
    p_watch.add_argument("--summary", default="", help="Concise patrol outcome summary for --add")
    p_watch.add_argument("--evidence", default="", help="Optional evidence string for --add")
    p_watch.add_argument("--repo", default=DEFAULT_DRIFT_PATROL_REPO, help="Repo cwd for migrate-drift")
    p_watch.add_argument("--json", action="store_true", help="Emit machine-readable JSON")


def handle_watch_cli(args, store: Optional[TaskStore] = None) -> tuple:
    st = store or TaskStore()
    act = str(getattr(args, "action", "log") or "log").strip().lower()
    if act == "migrate-drift":
        res = attach_drift_patrol_watcher(st.root / "missions.json", cwd=args.repo)
        msg = f"[gtask] Drift patrol watcher: ok={res['ok']} updated={res['updated']} cwd={args.repo}"
        return res, msg, 0 if res["ok"] else 1
    if act == "status":
        summary = build_watchers_summary(st.root)
        msg = f"[gtask] Watchers: count={summary['watcher_count']} zero_token_skips={summary['total_zero_token_skips']} recent_logs={len(summary['recent_ambient_patrol'])}"
        return {"ok": True, **summary}, msg, 0
    if act != "log":
        raise TaskError("ERR_INVALID_ARGS", f"Unknown watch action {act!r} (use log | status | migrate-drift)", 2)
    if getattr(args, "add", False):
        res = append_ambient_patrol_log(st.root, args.mission, args.outcome, args.summary, evidence=args.evidence)
        msg = f"[gtask] Ambient patrol log ({args.mission}): outcome={args.outcome} deduped={res['deduped']}"
        return res, msg, 0
    entries = read_ambient_patrol_log(st.root, limit=args.limit, mission_id=args.mission)
    summary = build_watchers_summary(st.root)
    res = {"ok": True, "total_zero_token_skips": summary["total_zero_token_skips"], "entries": entries}
    lines = [f"[gtask] Ambient patrol log ({len(entries)} entries, zero_token_skips={summary['total_zero_token_skips']}):"]
    for row in entries:
        lines.append(f"  {row.get('ts', '')} [{row.get('outcome', '')}] {row.get('mission_id', '')}: {row.get('summary', '')}")
    return res, "\n".join(lines), 0
