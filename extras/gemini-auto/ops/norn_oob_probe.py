#!/usr/bin/env python3
"""Out-of-band watchdog probe with flock Tier-1 state lock-breaker (Track B / E8)."""
import argparse, contextlib, datetime as dt, errno, fcntl, hashlib, json, os, pathlib, subprocess, sys, time
MAX_LOG_LINES, MAX_RETRIES, LOCK_TIMEOUT_SEC = 2000, 3, 5.0
WAKE_ANOMALIES = frozenset({"mission_stall", "verify_pending_stall", "patrol_stale", "container_drift"})
TRANS_KEYS = ("completed_at", "last_run_at", "verified_at", "updated_at", "last_completed_at", "created_at")
CRITIC_KEYS = ("critic_already_dispatched", "critic_task_id", "critic_dispatched_at")
def _iso_to_ts(raw) -> float:
    t = str(raw or "").strip()
    try: return dt.datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith(("Z", "z")) else t).timestamp() if t else 0.0
    except ValueError: return 0.0
def _read_json(path: pathlib.Path) -> dict:
    try: d = json.loads(path.read_text(encoding="utf-8")); return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError): return {}
def _write_json_atomic(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True); tmp = path.parent / f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh: fh.write(json.dumps(data, separators=(",", ":"), ensure_ascii=False) + "\n"); fh.flush(); os.fsync(fh.fileno())
    os.replace(tmp, path)
@contextlib.contextmanager
def _flock(path: pathlib.Path, timeout: float = LOCK_TIMEOUT_SEC):
    path.parent.mkdir(parents=True, exist_ok=True); fd, deadline, got = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600), time.monotonic() + min(float(timeout), LOCK_TIMEOUT_SEC), False
    try:
        while True:
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); got = True; break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= deadline: break
                time.sleep(0.02)
        yield got
    finally:
        if got: fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
def _locked_mutate(lock_path: pathlib.Path, json_path: pathlib.Path, timeout: float, fn):
    with _flock(lock_path, timeout) as ok:
        if not ok: return None
        doc = _read_json(json_path); res, dirty = fn(doc)
        if dirty: _write_json_atomic(json_path, doc)
        return res
def _run_cmd(cmd: list, cwd: pathlib.Path, timeout: float = 10.0) -> tuple:
    try: p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout); return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError): return -1, ""
def _is_runnable(m: dict, statuses: dict, now: float) -> bool: st = str(m.get("status") or ""); return st in ("IN_PROGRESS", "VERIFY_PENDING") or (st == "PENDING" and _iso_to_ts(m.get("run_at")) <= now and all(statuses.get(str(d), "DONE") == "DONE" for d in (m.get("depends_on") or [])))
def _last_transition_ts(missions: list) -> float: return max([0.0] + [max([_iso_to_ts(m.get(k)) for k in TRANS_KEYS] + [_iso_to_ts(m["quota_start"].get("started_at")) if isinstance(m.get("quota_start"), dict) else 0.0]) for m in missions])
def _status_ages(missions: list, status: str, now: float, limit_min: float) -> tuple:
    ages, stalled = [], []
    for m in [x for x in missions if str(x.get("status") or "") == status]:
        qs = m["quota_start"].get("started_at") if isinstance(m.get("quota_start"), dict) else ""; ts = _iso_to_ts((m.get("completed_at") or m.get("last_run_at") or m.get("created_at")) if status == "VERIFY_PENDING" else (m.get("last_run_at") or qs or m.get("created_at")))
        age = round(max(0.0, (now - ts) / 60.0), 1) if ts else 0.0; ages.append(age)
        if age >= limit_min: stalled.append(str(m.get("id") or ""))
    return len(ages), max(ages, default=0.0), sorted(stalled)
def _mission_metrics(missions: list, now: float, cfg: dict) -> dict:
    statuses = {str(m.get("id") or ""): str(m.get("status") or "") for m in missions if m.get("id")}; runnable, last_trans = sum(1 for m in missions if _is_runnable(m, statuses, now)), _last_transition_ts(missions)
    vp_cnt, vp_max, vp_st = _status_ages(missions, "VERIFY_PENDING", now, float(cfg.get("vp_stall_min", 30.0))); ip_cnt, ip_max, ip_st = _status_ages(missions, "IN_PROGRESS", now, float(cfg.get("ip_stall_min", 60.0)))
    return {"runnable_demand": runnable, "last_transition_age_min": round(max(0.0, (now - last_trans) / 60.0), 1) if last_trans else None, "mission_stall": runnable > 0 and (last_trans == 0.0 or (now - last_trans) >= float(cfg.get("stall_min", 30.0)) * 60.0), "verify_pending_count": vp_cnt, "max_verify_pending_age_min": vp_max, "stalled_verify_pending": vp_st, "in_progress_count": ip_cnt, "max_in_progress_age_min": ip_max, "stalled_in_progress": ip_st}
def sample_patrol(state_dir: pathlib.Path, now: float, stale_min: float) -> dict:
    pfile = state_dir / "patrol_status.json"
    if not pfile.is_file(): return {"present": False, "age_min": None, "stale": True, "running_accounts": []}
    doc = _read_json(pfile); age = round(max(0.0, (now - (_iso_to_ts(doc.get("ts")) or pfile.stat().st_mtime)) / 60.0), 1); return {"present": bool(doc), "age_min": age, "stale": (not doc) or age > stale_min, "running_accounts": sorted(str(a["name"]) for a in (doc.get("accounts") or []) if isinstance(a, dict) and a.get("running") and a.get("name"))}
def _claim_retry(rems: dict, key: str, ep: str, ts_iso: str) -> tuple:
    cur = rems.get(key) if isinstance(rems.get(key), dict) else {}; cnt = int(cur.get("attempts") or 0) if cur.get("episode") == ep else 0
    if cnt >= MAX_RETRIES: return False, cnt
    rems[key] = {"episode": ep, "attempts": cnt + 1, "last_ts": ts_iso}; return True, cnt + 1
def _active_task_ids(state_dir: pathlib.Path) -> set: t = _read_json(state_dir / "tasks.json").get("tasks"); return {str(k) for k, r in t.items() if isinstance(r, dict) and r.get("status") == "ACTIVE"} if isinstance(t, dict) else set()
def _orphan_groups(tasks: dict, running: set) -> tuple:
    by_acct, active_ids = {}, set()
    for tid, rec in [(str(k), v) for k, v in tasks.items() if isinstance(v, dict) and v.get("status") == "ACTIVE"]:
        acct = str(rec.get("account") or "").strip(); (by_acct.setdefault(acct, []).append((tid, rec)) if (acct and acct not in running) else active_ids.add(tid))
    return by_acct, active_ids
def _reclaim_doc(doc: dict, running: set, rems: dict, ts_iso: str) -> tuple:
    if not isinstance(doc.get("tasks"), dict): return ([], set()), False
    by_acct, active_ids = _orphan_groups(doc["tasks"], running); acts, dirty = [], False
    for acct, items in sorted(by_acct.items()):
        ok, att, tids = *_claim_retry(rems, f"orphan:{acct}", "stopped", ts_iso), [t for t, _ in items]
        if not ok: acts.append({"kind": "orphan_lease", "account": acct, "task_ids": tids, "status": "retry_capped", "attempts": att}); active_ids.update(tids); continue
        for _, rec in items: rec.update({"status": "RELEASED", "updated_at": ts_iso, "released_reason": "oob_orphan_stopped_container"})
        dirty = True; acts.append({"kind": "orphan_lease", "account": acct, "task_ids": tids, "status": "applied", "attempts": att})
    return (acts, active_ids), dirty
def _reclaim_orphans(state_dir: pathlib.Path, running: set, rems: dict, ctx: dict) -> tuple:
    tpath = state_dir / "tasks.json"
    if not (ctx["docker_ok"] and tpath.is_file()): return [], _active_task_ids(state_dir)
    res = _locked_mutate(state_dir / ".tasks.lock", tpath, ctx["lock_timeout"], lambda d: _reclaim_doc(d, running, rems, ctx["ts"])); return ([{"kind": "orphan_lease", "status": "lock_timeout"}], _active_task_ids(state_dir)) if res is None else res
def _is_dead_critic(m: object, stalled_vp: set, active_ids: set) -> bool: return isinstance(m, dict) and str(m.get("id") or "") in stalled_vp and m.get("status") == "VERIFY_PENDING" and not m.get("verified") and any(m.get(k) for k in CRITIC_KEYS) and str(m.get("critic_task_id") or "").strip() not in active_ids
def _reset_critics_doc(doc: dict, stalled_vp: set, active_ids: set, rems: dict, ts_iso: str) -> tuple:
    acts, dirty = [], False
    for m in [x for x in (doc.get("missions") or []) if _is_dead_critic(x, stalled_vp, active_ids)]:
        mid = str(m["id"]); ok, att = _claim_retry(rems, f"critic:{mid}", str(m.get("completed_at") or m.get("last_run_at") or mid), ts_iso)
        if not ok: acts.append({"kind": "critic_reset", "mission_id": mid, "status": "retry_capped", "attempts": att}); continue
        for k in CRITIC_KEYS: m.pop(k, None)
        m["critic_lock_cleared_at"], dirty = ts_iso, True; acts.append({"kind": "critic_reset", "mission_id": mid, "status": "applied", "attempts": att})
    return acts, dirty
def _reset_critics(state_dir: pathlib.Path, stalled_vp: set, active_ids: set, rems: dict, ctx: dict) -> list:
    mpath = state_dir / "missions.json"
    if not (stalled_vp and mpath.is_file()): return []
    res = _locked_mutate(state_dir / ".missions.lock", mpath, ctx["lock_timeout"], lambda d: _reset_critics_doc(d, stalled_vp, active_ids, rems, ctx["ts"])); return [{"kind": "critic_reset", "status": "lock_timeout"}] if res is None else res
def _is_dormant_ready(a: object, running: set, state_dir: pathlib.Path, ctx: dict) -> bool:
    name = str(a.get("name") or "").strip() if isinstance(a, dict) else ""
    if not name or name in running or a.get("running") or not (a.get("dormant") or a.get("readiness_reason") == "dormant"): return False
    if str(a.get("auth_state") or "").upper() != "OK" or a.get("needs_human_action") or _read_json(state_dir / "accounts" / name / "account.json").get("disabled"): return False
    mins, qent = a.get("mins_to_5h_reset"), ctx["qlast"].get(name); return (mins is not None and float(mins) - ctx["elapsed"] <= 0.0) or (isinstance(qent, dict) and 0.0 < _iso_to_ts(qent.get("reset_at")) <= ctx["now"])
def _wake_dormant(repo_root: pathlib.Path, state_dir: pathlib.Path, running: set, rems: dict, ctx: dict) -> list:
    if not ctx["docker_ok"]: return []
    pdoc, hc_dir, acts, ql = _read_json(state_dir / "patrol_status.json"), repo_root / "extras" / "gemini-auto", [], _read_json(state_dir / "quota_state.json").get("last_usage")
    dctx = {**ctx, "elapsed": max(0.0, (ctx["now"] - _iso_to_ts(pdoc.get("ts"))) / 60.0) if pdoc.get("ts") else 0.0, "qlast": ql if isinstance(ql, dict) else {}}
    for acct in sorted(str(a["name"]).strip() for a in (pdoc.get("accounts") or []) if _is_dormant_ready(a, running, state_dir, dctx)):
        ok, att = _claim_retry(rems, f"dormant:{acct}", "dormant_reset", ctx["ts"])
        if not ok: acts.append({"kind": "dormant_start", "account": acct, "status": "retry_capped", "attempts": att}); continue
        rc, _ = _run_cmd([str(hc_dir / "gauto"), "start", "-a", acct], hc_dir, 60.0); acts.append({"kind": "dormant_start", "account": acct, "status": "applied" if rc == 0 else "failed", "rc": rc, "attempts": att})
    return acts
def _run_tier1(repo_root: pathlib.Path, state_dir: pathlib.Path, running: set, stalled_vp: set, ctx: dict) -> tuple:
    rems = dict(_read_json(state_dir / "oob_watchdog_state.json").get("remediations") or {})
    if ctx["shadow"]: return [], rems
    for k in [k for k in rems if (k.startswith(("orphan:", "dormant:")) and k.split(":", 1)[1] in running) or (k.startswith("critic:") and k.split(":", 1)[1] not in stalled_vp)]: rems.pop(k, None)
    o_acts, active_ids = _reclaim_orphans(state_dir, running, rems, ctx); return o_acts + _reset_critics(state_dir, stalled_vp, active_ids, rems, ctx) + _wake_dormant(repo_root, state_dir, running, rems, ctx), rems
def _state_fingerprint(reasons: list, missions: list, raw_accts: list, patrol_accts: list) -> str: ms = sorted([str(m.get(k) or "") for k in ("id", "status", "completed_at", "last_run_at", "updated_at", "verified_at")] for m in missions); return hashlib.sha256(json.dumps({"r": sorted(reasons), "m": ms, "c": raw_accts, "p": patrol_accts}, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()
def _resolve_wake(repo_root: pathlib.Path, state_dir: pathlib.Path, prev: dict, base: dict, ctx: dict) -> dict:
    sp, fp, prev_fp = state_dir / "oob_watchdog_state.json", ctx["fingerprint"], prev.get("last_wake_fingerprint")
    if not ctx["reasons"]:
        nxt = {**base, "last_wake_fingerprint": "", "cleared_ts": ctx["ts"]} if prev_fp else base
        if nxt != prev: _write_json_atomic(sp, nxt)
        return {"action": "noop", "wake_emitted": False, "wake_suppressed": False, "wake_id": ""}
    if prev_fp == fp:
        if base != prev: _write_json_atomic(sp, base)
        return {"action": "wake_suppressed", "wake_emitted": False, "wake_suppressed": True, "wake_id": str(prev.get("last_wake_id") or "")}
    req_id = f"oob-wake-{fp[:12]}-{int(ctx['now'])}"; _write_json_atomic(state_dir / "spool" / "inbox" / f"{req_id}.json", {"id": req_id, "cwd": str(repo_root), "argv": ["gtask", "meta-audit", "--force"], "timeout_sec": 120}); _write_json_atomic(sp, {**base, "last_wake_fingerprint": fp, "last_wake_id": req_id, "last_wake_ts": ctx["ts"], "last_wake_reasons": ctx["reasons"]}); return {"action": "wake_emitted", "wake_emitted": True, "wake_suppressed": False, "wake_id": req_id}
def _maybe_emit_wake(repo_root: pathlib.Path, state_dir: pathlib.Path, ctx: dict, rems: dict) -> dict:
    if ctx["shadow"]: return {"action": "shadow", "wake_emitted": False, "wake_suppressed": False, "wake_id": ""}
    with _flock(state_dir / "oob_watchdog_state.lock", ctx["lock_timeout"]) as ok:
        if not ok: return {"action": "lock_timeout", "wake_emitted": False, "wake_suppressed": False, "wake_id": ""}
        prev = _read_json(state_dir / "oob_watchdog_state.json"); return _resolve_wake(repo_root, state_dir, prev, {**prev, "remediations": rems} if (rems or prev.get("remediations")) else dict(prev), ctx)
def _collect_host_raw(repo_root: pathlib.Path) -> dict:
    git_rc, git_out = _run_cmd(["git", "status", "--porcelain"], repo_root, 5.0); hc_dir = repo_root / "extras" / "gemini-auto"; dirty, (hc_rc, _), (dk_rc, dk_out) = [ln for ln in git_out.splitlines() if ln.strip()], _run_cmd([sys.executable, str(hc_dir / "ops" / "harnesscheck.py")], hc_dir, 15.0), _run_cmd(["docker", "ps", "--filter", "name=gemini-auto-", "--format", "{{.Names}}"], repo_root, 5.0); return {"git_clean": git_rc == 0 and not dirty, "git_dirty_count": len(dirty), "harness_rc": hc_rc, "docker_ok": dk_rc == 0, "running_containers": sorted(ln.strip()[12:] for ln in dk_out.splitlines() if ln.strip().startswith("gemini-auto-"))}
def run_probe(repo_root: pathlib.Path, state_dir: pathlib.Path, cfg: dict) -> dict:
    t0, now, shadow = time.monotonic(), float(cfg.get("now") or time.time()), bool(cfg.get("shadow")); ts_iso, host = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), _collect_host_raw(repo_root)
    missions = [m for m in (_read_json(state_dir / "missions.json").get("missions") or []) if isinstance(m, dict)]; mm, patrol = _mission_metrics(missions, now, cfg), sample_patrol(state_dir, now, float(cfg.get("stale_patrol_min", 15.0)))
    running, stalled_vp = set(host["running_containers"]), set(mm["stalled_verify_pending"]); ctx = {"docker_ok": host["docker_ok"], "now": now, "ts": ts_iso, "shadow": shadow, "lock_timeout": float(cfg.get("lock_timeout", LOCK_TIMEOUT_SEC))}
    rem_acts, rems = _run_tier1(repo_root, state_dir, running, stalled_vp, ctx); anomalies = [k for k, hit in (("patrol_stale", patrol["stale"]), ("container_drift", host["docker_ok"] and host["running_containers"] != patrol["running_accounts"]), ("mission_stall", mm["mission_stall"]), ("verify_pending_stall", bool(stalled_vp)), ("harness_red", host["harness_rc"] != 0), ("primary_repo_dirty", not host["git_clean"])) if hit]
    wake_reasons = [a for a in anomalies if a in WAKE_ANOMALIES]; fp = _state_fingerprint(wake_reasons, missions, host["running_containers"], patrol["running_accounts"]) if wake_reasons else ""; wake = _maybe_emit_wake(repo_root, state_dir, {**ctx, "reasons": wake_reasons, "fingerprint": fp}, rems)
    return {"ts": ts_iso, "mode": "shadow" if shadow else "active", "ok": True, **wake, "wake_reasons": wake_reasons, "remediations": rem_acts, "state_fingerprint": fp, "duration_ms": int((time.monotonic() - t0) * 1000), "parity_ok": not anomalies, "anomalies": anomalies, "raw": {**host, **{k: v for k, v in mm.items() if k != "mission_stall"}}, "patrol": patrol}
def append_jsonl_bounded(path: pathlib.Path, record: dict, max_lines: int = MAX_LOG_LINES) -> None:
    with _flock(path.with_suffix(".lock")) as ok:
        if not ok: return
        lines = (path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []) + [json.dumps(record, separators=(",", ":"), ensure_ascii=False)]; tmp = path.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.tmp"); tmp.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8"); os.replace(tmp, path)
def main(argv: list = None) -> int:
    ap = argparse.ArgumentParser(description="Norn OOB watchdog probe with flock state lock-breaker"); ap.add_argument("--repo-root", default=str(pathlib.Path.home() / "projects" / "sandbox-devd")); ap.add_argument("--state-dir", default=str(pathlib.Path.home() / ".local" / "share" / "gemini-auto")); ap.add_argument("--output", default="")
    for flg in ("--json", "--no-write", "--shadow"): ap.add_argument(flg, action="store_true")
    args = ap.parse_args(argv); state_dir = pathlib.Path(args.state_dir).expanduser(); rec = run_probe(pathlib.Path(args.repo_root).expanduser(), state_dir, {"shadow": args.shadow})
    if not args.no_write: append_jsonl_bounded(pathlib.Path(args.output).expanduser() if args.output else state_dir / "oob_watchdog.jsonl", rec)
    if args.json: print(json.dumps(rec, ensure_ascii=False))
    return 0
if __name__ == "__main__": raise SystemExit(main())
