#!/usr/bin/env python3
"""Read-only out-of-band shadow health probe for Norn (Track B / E4)."""
import argparse, datetime as dt, fcntl, json, os, pathlib, subprocess, sys, time

MAX_LOG_LINES = 2000


def _iso_to_ts(raw) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    try:
        return dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text).timestamp()
    except ValueError:
        return 0.0

def _age_min(raw, now: float) -> float:
    ts = _iso_to_ts(raw)
    return round(max(0.0, (now - ts) / 60.0), 1) if ts else 0.0


def _read_json(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _run_cmd(cmd: list, cwd: pathlib.Path, timeout: float = 10.0) -> tuple:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _status_ages(missions: list, status: str, now: float, limit_min: float) -> tuple:
    ages, stalled = [], []
    for m in missions:
        if not isinstance(m, dict) or str(m.get("status") or "") != status:
            continue
        qstart = m.get("quota_start").get("started_at") if isinstance(m.get("quota_start"), dict) else ""
        anchor = (m.get("completed_at") or m.get("last_run_at") or m.get("created_at")) if status == "VERIFY_PENDING" else (m.get("last_run_at") or qstart or m.get("created_at"))
        age = _age_min(anchor, now)
        ages.append(age)
        if age > limit_min:
            stalled.append(str(m.get("id") or ""))
    return len(ages), max(ages, default=0.0), sorted(stalled)


def sample_patrol(state_dir: pathlib.Path, now: float, stale_min: float) -> dict:
    pfile = state_dir / "patrol_status.json"
    if not pfile.is_file():
        return {"present": False, "age_min": None, "stale": True, "running_accounts": []}
    doc = _read_json(pfile)
    ts = _iso_to_ts(doc.get("ts")) or pfile.stat().st_mtime
    age = round(max(0.0, (now - ts) / 60.0), 1)
    running = sorted(str(a["name"]) for a in (doc.get("accounts") or []) if isinstance(a, dict) and a.get("running") and a.get("name"))
    return {"present": bool(doc), "age_min": age, "stale": (not doc) or age > stale_min, "running_accounts": running}


def run_probe(repo_root: pathlib.Path, state_dir: pathlib.Path, cfg: dict) -> dict:
    t0, now = time.monotonic(), float(cfg.get("now") or time.time())
    git_rc, git_out = _run_cmd(["git", "status", "--porcelain"], repo_root, 5.0)
    dirty = [ln for ln in git_out.splitlines() if ln.strip()]
    hc_dir = repo_root / "extras" / "gemini-auto"
    hc_rc, _ = _run_cmd([sys.executable, str(hc_dir / "ops" / "harnesscheck.py")], hc_dir, 15.0)
    dk_rc, dk_out = _run_cmd(["docker", "ps", "--filter", "name=gemini-auto-", "--format", "{{.Names}}"], repo_root, 5.0)
    raw_accts = sorted(ln.strip()[len("gemini-auto-"):] for ln in dk_out.splitlines() if ln.strip().startswith("gemini-auto-"))
    missions = _read_json(state_dir / "missions.json").get("missions") or []
    vp_cnt, vp_max, vp_stalled = _status_ages(missions, "VERIFY_PENDING", now, float(cfg.get("vp_stall_min", 30.0)))
    ip_cnt, ip_max, ip_stalled = _status_ages(missions, "IN_PROGRESS", now, float(cfg.get("ip_stall_min", 60.0)))
    patrol = sample_patrol(state_dir, now, float(cfg.get("stale_patrol_min", 15.0)))
    anomalies = [k for k, hit in (
        ("patrol_stale", patrol["stale"]), ("container_drift", dk_rc == 0 and raw_accts != patrol["running_accounts"]),
        ("verify_pending_stall", bool(vp_stalled)), ("harness_red", hc_rc != 0), ("primary_repo_dirty", git_rc != 0 or bool(dirty)),
    ) if hit]
    return {
        "ts": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "shadow", "ok": True, "action": "shadow", "wake_emitted": False,
        "duration_ms": int((time.monotonic() - t0) * 1000), "parity_ok": not anomalies, "anomalies": anomalies,
        "raw": {"git_clean": git_rc == 0 and not dirty, "git_dirty_count": len(dirty), "harness_rc": hc_rc,
                "verify_pending_count": vp_cnt, "max_verify_pending_age_min": vp_max, "stalled_verify_pending": vp_stalled,
                "in_progress_count": ip_cnt, "max_in_progress_age_min": ip_max, "stalled_in_progress": ip_stalled,
                "docker_ok": dk_rc == 0, "running_containers": raw_accts},
        "patrol": patrol,
    }


def append_jsonl_bounded(path: pathlib.Path, record: dict, max_lines: int = MAX_LOG_LINES) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
        lines.append(json.dumps(record, separators=(",", ":"), ensure_ascii=False))
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def main(argv: list = None) -> int:
    ap = argparse.ArgumentParser(description="Norn read-only OOB shadow probe")
    ap.add_argument("--repo-root", default=str(pathlib.Path.home() / "projects" / "sandbox-devd"))
    ap.add_argument("--state-dir", default=str(pathlib.Path.home() / ".local" / "share" / "gemini-auto"))
    ap.add_argument("--output", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    args, state_dir = ap.parse_args(argv), None
    state_dir = pathlib.Path(args.state_dir).expanduser()
    rec = run_probe(pathlib.Path(args.repo_root).expanduser(), state_dir, {})
    if not args.no_write:
        append_jsonl_bounded(pathlib.Path(args.output).expanduser() if args.output else state_dir / "oob_watchdog.jsonl", rec)
    if args.json:
        print(json.dumps(rec, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
