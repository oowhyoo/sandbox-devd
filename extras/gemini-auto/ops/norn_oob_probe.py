#!/usr/bin/env python3
"""Out-of-band watchdog probe with File-Spool L3 wake for Norn (Track B / E6)."""
import argparse, datetime as dt, fcntl, hashlib, json, os, pathlib, subprocess, sys, time

MAX_LOG_LINES = 2000
WAKE_ANOMALIES = frozenset({"mission_stall", "verify_pending_stall", "patrol_stale", "container_drift"})
TRANS_KEYS = ("completed_at", "last_run_at", "verified_at", "updated_at", "last_completed_at", "created_at")

def _iso_to_ts(raw) -> float:
    text = str(raw or "").strip()
    try:
        return dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text).timestamp() if text else 0.0
    except ValueError:
        return 0.0
def _read_json(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}
def _write_json_atomic(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
def _run_cmd(cmd: list, cwd: pathlib.Path, timeout: float = 10.0) -> tuple:
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return -1, ""
def _is_runnable(m: dict, statuses: dict, now: float) -> bool:
    st = str(m.get("status") or "")
    if st in ("IN_PROGRESS", "VERIFY_PENDING"):
        return True
    if st != "PENDING" or (_iso_to_ts(m.get("run_at")) > now):
        return False
    return all(statuses.get(str(d), "DONE") == "DONE" for d in (m.get("depends_on") or []))
def _last_transition_ts(missions: list) -> float:
    best = 0.0
    for m in missions:
        for k in TRANS_KEYS:
            best = max(best, _iso_to_ts(m.get(k)))
        qs = m.get("quota_start")
        if isinstance(qs, dict):
            best = max(best, _iso_to_ts(qs.get("started_at")))
    return best
def _status_ages(missions: list, status: str, now: float, limit_min: float) -> tuple:
    ages, stalled = [], []
    for m in missions:
        if str(m.get("status") or "") != status:
            continue
        qstart = m.get("quota_start").get("started_at") if isinstance(m.get("quota_start"), dict) else ""
        anchor = (m.get("completed_at") or m.get("last_run_at") or m.get("created_at")) if status == "VERIFY_PENDING" else (m.get("last_run_at") or qstart or m.get("created_at"))
        ts = _iso_to_ts(anchor)
        age = round(max(0.0, (now - ts) / 60.0), 1) if ts else 0.0
        ages.append(age)
        if age >= limit_min:
            stalled.append(str(m.get("id") or ""))
    return len(ages), max(ages, default=0.0), sorted(stalled)
def _mission_metrics(missions: list, now: float, cfg: dict) -> dict:
    statuses = {str(m.get("id") or ""): str(m.get("status") or "") for m in missions if m.get("id")}
    runnable, last_trans = sum(1 for m in missions if _is_runnable(m, statuses, now)), _last_transition_ts(missions)
    vp_cnt, vp_max, vp_stalled = _status_ages(missions, "VERIFY_PENDING", now, float(cfg.get("vp_stall_min", 30.0)))
    ip_cnt, ip_max, ip_stalled = _status_ages(missions, "IN_PROGRESS", now, float(cfg.get("ip_stall_min", 60.0)))
    return {"runnable_demand": runnable, "last_transition_age_min": round(max(0.0, (now - last_trans) / 60.0), 1) if last_trans else None,
            "mission_stall": runnable > 0 and (last_trans == 0.0 or (now - last_trans) >= float(cfg.get("stall_min", 30.0)) * 60.0),
            "verify_pending_count": vp_cnt, "max_verify_pending_age_min": vp_max, "stalled_verify_pending": vp_stalled,
            "in_progress_count": ip_cnt, "max_in_progress_age_min": ip_max, "stalled_in_progress": ip_stalled}
def sample_patrol(state_dir: pathlib.Path, now: float, stale_min: float) -> dict:
    pfile = state_dir / "patrol_status.json"
    if not pfile.is_file():
        return {"present": False, "age_min": None, "stale": True, "running_accounts": []}
    doc = _read_json(pfile)
    ts = _iso_to_ts(doc.get("ts")) or pfile.stat().st_mtime
    age = round(max(0.0, (now - ts) / 60.0), 1)
    running = sorted(str(a["name"]) for a in (doc.get("accounts") or []) if isinstance(a, dict) and a.get("running") and a.get("name"))
    return {"present": bool(doc), "age_min": age, "stale": (not doc) or age > stale_min, "running_accounts": running}
def _state_fingerprint(reasons: list, missions: list, raw_accts: list, patrol_accts: list) -> str:
    ms = sorted([str(m.get(k) or "") for k in ("id", "status", "completed_at", "last_run_at", "updated_at", "verified_at")] for m in missions)
    blob = json.dumps({"r": sorted(reasons), "m": ms, "c": raw_accts, "p": patrol_accts}, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
def _maybe_emit_wake(repo_root: pathlib.Path, state_dir: pathlib.Path, ctx: dict) -> dict:
    if ctx["shadow"]:
        return {"action": "shadow", "wake_emitted": False, "wake_suppressed": False, "wake_id": ""}
    state_path = state_dir / "oob_watchdog_state.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "oob_watchdog_state.lock", "a", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        prev = _read_json(state_path)
        if not ctx["reasons"]:
            if prev.get("last_wake_fingerprint"):
                _write_json_atomic(state_path, {**prev, "last_wake_fingerprint": "", "cleared_ts": ctx["ts"]})
            return {"action": "noop", "wake_emitted": False, "wake_suppressed": False, "wake_id": ""}
        if prev.get("last_wake_fingerprint") == ctx["fingerprint"]:
            return {"action": "wake_suppressed", "wake_emitted": False, "wake_suppressed": True, "wake_id": str(prev.get("last_wake_id") or "")}
        req_id = f"oob-wake-{ctx['fingerprint'][:12]}-{int(ctx['now'])}"
        _write_json_atomic(state_dir / "spool" / "inbox" / f"{req_id}.json", {"id": req_id, "cwd": str(repo_root), "argv": ["gtask", "meta-audit", "--force"], "timeout_sec": 120})
        _write_json_atomic(state_path, {"last_wake_fingerprint": ctx["fingerprint"], "last_wake_id": req_id, "last_wake_ts": ctx["ts"], "last_wake_reasons": ctx["reasons"]})
        return {"action": "wake_emitted", "wake_emitted": True, "wake_suppressed": False, "wake_id": req_id}
def _collect_host_raw(repo_root: pathlib.Path) -> dict:
    git_rc, git_out = _run_cmd(["git", "status", "--porcelain"], repo_root, 5.0)
    dirty = [ln for ln in git_out.splitlines() if ln.strip()]
    hc_dir = repo_root / "extras" / "gemini-auto"
    hc_rc, _ = _run_cmd([sys.executable, str(hc_dir / "ops" / "harnesscheck.py")], hc_dir, 15.0)
    dk_rc, dk_out = _run_cmd(["docker", "ps", "--filter", "name=gemini-auto-", "--format", "{{.Names}}"], repo_root, 5.0)
    accts = sorted(ln.strip()[12:] for ln in dk_out.splitlines() if ln.strip().startswith("gemini-auto-"))
    return {"git_clean": git_rc == 0 and not dirty, "git_dirty_count": len(dirty), "harness_rc": hc_rc, "docker_ok": dk_rc == 0, "running_containers": accts}
def run_probe(repo_root: pathlib.Path, state_dir: pathlib.Path, cfg: dict) -> dict:
    t0, now = time.monotonic(), float(cfg.get("now") or time.time())
    ts_iso, host = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), _collect_host_raw(repo_root)
    missions = [m for m in (_read_json(state_dir / "missions.json").get("missions") or []) if isinstance(m, dict)]
    mm, patrol = _mission_metrics(missions, now, cfg), sample_patrol(state_dir, now, float(cfg.get("stale_patrol_min", 15.0)))
    anomalies = [k for k, hit in (("patrol_stale", patrol["stale"]), ("container_drift", host["docker_ok"] and host["running_containers"] != patrol["running_accounts"]),
        ("mission_stall", mm["mission_stall"]), ("verify_pending_stall", bool(mm["stalled_verify_pending"])),
        ("harness_red", host["harness_rc"] != 0), ("primary_repo_dirty", not host["git_clean"])) if hit]
    wake_reasons = [a for a in anomalies if a in WAKE_ANOMALIES]
    fp = _state_fingerprint(wake_reasons, missions, host["running_containers"], patrol["running_accounts"]) if wake_reasons else ""
    wake = _maybe_emit_wake(repo_root, state_dir, {"reasons": wake_reasons, "fingerprint": fp, "now": now, "ts": ts_iso, "shadow": bool(cfg.get("shadow"))})
    return {"ts": ts_iso, "mode": "shadow" if cfg.get("shadow") else "active", "ok": True, **wake, "wake_reasons": wake_reasons,
            "state_fingerprint": fp, "duration_ms": int((time.monotonic() - t0) * 1000), "parity_ok": not anomalies, "anomalies": anomalies,
            "raw": {**host, **{k: v for k, v in mm.items() if k != "mission_stall"}}, "patrol": patrol}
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
    ap = argparse.ArgumentParser(description="Norn OOB watchdog probe with File-Spool L3 wake")
    ap.add_argument("--repo-root", default=str(pathlib.Path.home() / "projects" / "sandbox-devd"))
    ap.add_argument("--state-dir", default=str(pathlib.Path.home() / ".local" / "share" / "gemini-auto"))
    ap.add_argument("--output", default="")
    for flg in ("--json", "--no-write", "--shadow"):
        ap.add_argument(flg, action="store_true")
    args = ap.parse_args(argv)
    state_dir = pathlib.Path(args.state_dir).expanduser()
    rec = run_probe(pathlib.Path(args.repo_root).expanduser(), state_dir, {"shadow": args.shadow})
    if not args.no_write:
        append_jsonl_bounded(pathlib.Path(args.output).expanduser() if args.output else state_dir / "oob_watchdog.jsonl", rec)
    if args.json:
        print(json.dumps(rec, ensure_ascii=False))
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
