#!/usr/bin/env python3
"""Out-of-band watchdog probe with flock Tier-1 state lock-breaker (Track B / E8)."""
import argparse, contextlib, datetime as dt, errno, fcntl, hashlib, json, os, pathlib, subprocess, sys, time
MAX_LOG_LINES, MAX_RETRIES, LOCK_TIMEOUT_SEC = 2000, 3, 5.0
WAKE_ANOMALIES = frozenset({"mission_stall", "verify_pending_stall", "patrol_stale", "container_drift"})
TRANS_KEYS = ("completed_at", "last_run_at", "verified_at", "updated_at", "last_completed_at", "created_at")
CRITIC_KEYS = ("critic_already_dispatched", "critic_task_id", "critic_dispatched_at")
def _iso_to_ts(raw) -> float:
    try: t = str(raw or "").strip(); return dt.datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith(("Z", "z")) else t).timestamp() if t else 0.0
    except ValueError: return 0.0
def _as_float(v):
    try: return None if isinstance(v, bool) or v is None else float(v)
    except (TypeError, ValueError): return None
def _read_json(p: pathlib.Path, strict: bool = False):
    try: d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}; return d if isinstance(d, dict) else (None if strict else {})
    except (OSError, json.JSONDecodeError): return None if strict else {}
def _write_text_atomic(p: pathlib.Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True); tmp = p.parent / f".{p.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh: fh.write(text); fh.flush(); os.fsync(fh.fileno())
    os.replace(tmp, p)
def _write_json_atomic(p: pathlib.Path, data: dict) -> None: _write_text_atomic(p, json.dumps(data, separators=(",", ":"), ensure_ascii=False) + "\n")
@contextlib.contextmanager
def _flock(p: pathlib.Path, timeout: float = LOCK_TIMEOUT_SEC):
    p.parent.mkdir(parents=True, exist_ok=True); fd, deadline, got = os.open(str(p), os.O_CREAT | os.O_RDWR, 0o600), time.monotonic() + min(float(timeout), LOCK_TIMEOUT_SEC), False
    try:
        while True:
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); got = True; break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= deadline: break
                time.sleep(0.02)
        yield got
    finally: (fcntl.flock(fd, fcntl.LOCK_UN) if got else None); os.close(fd)
def _locked_mutate(lpath: pathlib.Path, jpath: pathlib.Path, to: float, fn) -> tuple:
    with _flock(lpath, to) as ok:
        if not ok: return "lock_timeout", None
        doc = _read_json(jpath, True)
        if doc is None: return "read_error", None
        res, dirty = fn(doc); (_write_json_atomic(jpath, doc) if dirty else None); return "ok", res
def _run_cmd(cmd: list, cwd: pathlib.Path, timeout: float = 10.0) -> tuple:
    try: p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout); return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError): return -1, ""
def _is_runnable(m: dict, st_map: dict, now: float) -> bool: st = str(m.get("status") or ""); return st in ("IN_PROGRESS", "VERIFY_PENDING") or (st == "PENDING" and _iso_to_ts(m.get("run_at")) <= now and all(st_map.get(str(d), "DONE") == "DONE" for d in (m.get("depends_on") or [])))
def _last_trans_ts(ms: list) -> float: return max([0.0] + [max([_iso_to_ts(m.get(k)) for k in TRANS_KEYS] + [_iso_to_ts(m["quota_start"].get("started_at")) if isinstance(m.get("quota_start"), dict) else 0.0]) for m in ms])
def _status_ages(ms: list, st: str, now: float, lim: float) -> tuple:
    ages, stalled = [], []
    for m in [x for x in ms if str(x.get("status") or "") == st]:
        qs = m["quota_start"].get("started_at") if isinstance(m.get("quota_start"), dict) else ""; ts = _iso_to_ts((m.get("completed_at") or m.get("last_run_at") or m.get("created_at")) if st == "VERIFY_PENDING" else (m.get("last_run_at") or qs or m.get("created_at")))
        age = round(max(0.0, (now - ts) / 60.0), 1) if ts else 0.0; ages.append(age); (stalled.append(str(m.get("id") or "")) if age >= lim else None)
    return len(ages), max(ages, default=0.0), sorted(stalled)
def _mission_metrics(ms: list, now: float, cfg: dict) -> dict:
    smap = {str(m.get("id") or ""): str(m.get("status") or "") for m in ms if m.get("id")}; run, lt = sum(1 for m in ms if _is_runnable(m, smap, now)), _last_trans_ts(ms)
    vc, vm, vs = _status_ages(ms, "VERIFY_PENDING", now, float(cfg.get("vp_stall_min", 30.0))); ic, im, ist = _status_ages(ms, "IN_PROGRESS", now, float(cfg.get("ip_stall_min", 60.0)))
    return {"runnable_demand": run, "last_transition_age_min": round(max(0.0, (now - lt) / 60.0), 1) if lt else None, "mission_stall": run > 0 and (lt == 0.0 or (now - lt) >= float(cfg.get("stall_min", 30.0)) * 60.0), "verify_pending_count": vc, "max_verify_pending_age_min": vm, "stalled_verify_pending": vs, "in_progress_count": ic, "max_in_progress_age_min": im, "stalled_in_progress": ist}
def sample_patrol(state_dir: pathlib.Path, now: float, stale_min: float) -> dict:
    pf = state_dir / "patrol_status.json"; doc = _read_json(pf) if pf.is_file() else None
    return {"present": False, "age_min": None, "stale": True, "running_accounts": []} if doc is None else {"present": bool(doc), "age_min": (age := round(max(0.0, (now - (_iso_to_ts(doc.get("ts")) or pf.stat().st_mtime)) / 60.0), 1)), "stale": (not doc) or age > stale_min, "running_accounts": sorted(str(a["name"]) for a in (doc.get("accounts") or []) if isinstance(a, dict) and a.get("running") and a.get("name"))}
def _claim_retry(rems: dict, key: str, ep: str, ts_iso: str) -> tuple:
    cur = rems.get(key) if isinstance(rems.get(key), dict) else {}; cnt = int(_as_float(cur.get("attempts")) or 0) if cur.get("episode") == ep else 0
    if cnt >= MAX_RETRIES: return False, cnt
    rems[key] = {"episode": ep, "attempts": cnt + 1, "last_ts": ts_iso}; return True, cnt + 1
def _active_tids(sdir: pathlib.Path, to: float):
    tp = sdir / "tasks.json"; st, doc = _locked_mutate(sdir / ".tasks.lock", tp, to, lambda d: (d, False)) if tp.is_file() else ("ok", {})
    return st if st != "ok" else ({str(k) for k, r in doc["tasks"].items() if isinstance(r, dict) and r.get("status") == "ACTIVE"} if isinstance(doc.get("tasks"), dict) else (set() if doc.get("tasks") is None else "read_error"))
def _orphan_groups(tasks: dict, running: set) -> tuple:
    by_acct, aids = {}, set()
    for tid, rec in [(str(k), v) for k, v in tasks.items() if isinstance(v, dict) and v.get("status") == "ACTIVE"]: acct = str(rec.get("account") or "").strip(); (by_acct.setdefault(acct, []).append((tid, rec)) if (acct and acct not in running) else aids.add(tid))
    return by_acct, aids
def _reclaim_doc(doc: dict, running: set, rems: dict, ts_iso: str) -> tuple:
    if not isinstance(doc.get("tasks"), dict): return ([], set() if doc.get("tasks") is None else "read_error"), False
    by_acct, aids = _orphan_groups(doc["tasks"], running); acts, dirty = [], False
    for acct, items in sorted(by_acct.items()):
        ok, att, tids = *_claim_retry(rems, f"orphan:{acct}", "stopped", ts_iso), [t for t, _ in items]
        if not ok: acts.append({"kind": "orphan_lease", "account": acct, "task_ids": tids, "status": "retry_capped", "attempts": att}); aids.update(tids); continue
        [rec.update({"status": "RELEASED", "updated_at": ts_iso, "released_reason": "oob_orphan_stopped_container"}) for _, rec in items]; dirty = True; acts.append({"kind": "orphan_lease", "account": acct, "task_ids": tids, "status": "applied", "attempts": att})
    return (acts, aids), dirty
def _reclaim_orphans(sdir: pathlib.Path, running: set, rems: dict, ctx: dict) -> tuple:
    if not (ctx["docker_ok"] and (tp := sdir / "tasks.json").is_file()): return [], _active_tids(sdir, ctx["lock_timeout"])
    st, res = _locked_mutate(sdir / ".tasks.lock", tp, ctx["lock_timeout"], lambda d: _reclaim_doc(d, running, rems, ctx["ts"])); return ([{"kind": "orphan_lease", "status": st}], st) if st != "ok" else res
def _critic_key(m: dict) -> str: mid, att, comp = str(m.get("id") or "").strip(), int(_as_float(m.get("attempts") or m.get("attempt")) or 1), str(m.get("completed_at") or "").strip(); return f"{mid}:{att}:verify_pending:{comp}" if comp else f"{mid}:{att}:verify_pending"
def _hist_lock(raw) -> tuple: tid, ts = (str(raw.get("task_id") or "").strip(), raw.get("ts")) if isinstance(raw, dict) else ("", None); return (isinstance(raw, dict) and bool(tid or ts) and int(_as_float(raw.get("dispatches")) or 1) < MAX_RETRIES), tid, ts
def _is_dead_critic(m, svp: set, aids: set, hist: dict) -> tuple:
    if not (isinstance(m, dict) and str(m.get("id") or "") in svp and m.get("status") == "VERIFY_PENDING" and not m.get("verified")): return False, None
    key = _critic_key(m); has_h, h_tid, h_ts = _hist_lock(hist.get(key) if isinstance(hist, dict) else None)
    if not (any(m.get(k) for k in CRITIC_KEYS) or has_h): return False, None
    return (not (({str(m.get("critic_task_id") or "").strip(), h_tid} - {""}) & aids)), ((key, h_tid, h_ts) if has_h else None)
def _reset_critics_doc(doc: dict, args: tuple, rems: dict, ts_iso: str) -> tuple:
    svp, aids, hist = args; acts, ckeys, dirty = [], [], False
    for m, dkey in [(x, dk) for x in (doc.get("missions") or []) for dead, dk in (_is_dead_critic(x, svp, aids, hist),) if dead]:
        mid = str(m["id"]); ok, att = _claim_retry(rems, f"critic:{mid}", str(m.get("completed_at") or m.get("last_run_at") or mid), ts_iso)
        if not ok: acts.append({"kind": "critic_reset", "mission_id": mid, "status": "retry_capped", "attempts": att}); continue
        [m.pop(k, None) for k in CRITIC_KEYS]; m["critic_lock_cleared_at"], dirty = ts_iso, True; acts.append({"kind": "critic_reset", "mission_id": mid, "status": "applied", "attempts": att}); (ckeys.append(dkey) if dkey else None)
    return (acts, ckeys), dirty
def _clear_meta_doc(doc: dict, keys: list, aids: set) -> tuple:
    h = doc.get("critic_history"); hits = [k for k, t, ts in keys if isinstance(h, dict) and isinstance(h.get(k), dict) and str(h[k].get("task_id") or "").strip() == t and h[k].get("ts") == ts and (not t or t not in aids)]; return None, bool([h.__setitem__(k, {**h[k], "task_id": "", "ts": 0}) for k in hits])
def _reset_critics(sdir: pathlib.Path, svp: set, aids, rems: dict, ctx: dict) -> list:
    mp, meta = sdir / "missions.json", sdir / "meta_audit_state.json"
    if not (svp and mp.is_file()): return []
    if not isinstance(aids, set): return [{"kind": "critic_reset", "status": str(aids or "read_error")}]
    mst, mdoc = _locked_mutate(sdir / ".meta_audit.lock", meta, ctx["lock_timeout"], lambda d: (d, False)) if meta.is_file() else ("ok", {})
    if mst != "ok" or (mdoc.get("critic_history") is not None and not isinstance(mdoc.get("critic_history"), dict)): return [{"kind": "critic_reset_meta", "status": mst if mst != "ok" else "read_error"}]
    st, res = _locked_mutate(sdir / ".missions.lock", mp, ctx["lock_timeout"], lambda d: _reset_critics_doc(d, (svp, aids, mdoc.get("critic_history") or {}), rems, ctx["ts"]))
    if st != "ok": return [{"kind": "critic_reset", "status": st}]
    acts, ckeys = res; mst2 = _locked_mutate(sdir / ".meta_audit.lock", meta, ctx["lock_timeout"], lambda d: _clear_meta_doc(d, ckeys, aids))[0] if (ckeys and meta.is_file()) else "ok"; return acts + ([{"kind": "critic_reset_meta", "status": mst2}] if mst2 != "ok" else [])
def _quota_reset_due(a: dict, name: str, ctx: dict) -> bool: mins, qe = _as_float(a.get("mins_to_5h_reset")), ctx["qlast"].get(name); rts = _as_float(qe.get("current_reset_ts")) if isinstance(qe, dict) else None; return (mins is not None and mins - ctx["elapsed"] <= 0.0) or (rts is not None and 0.0 < rts <= ctx["now"])
def _is_dormant_ready(a, running: set, sdir: pathlib.Path, ctx: dict) -> bool:
    name = str(a.get("name") or "").strip() if isinstance(a, dict) else ""; acc = _read_json(sdir / "accounts" / name / "account.json", True) if name else None
    return bool(name) and acc is not None and not acc.get("disabled") and name not in running and not a.get("running") and bool(a.get("dormant") or a.get("readiness_reason") == "dormant") and str(a.get("auth_state") or "").upper() == "OK" and not a.get("needs_human_action") and _quota_reset_due(a, name, ctx)
def _wake_dormant(rroot: pathlib.Path, sdir: pathlib.Path, running: set, rems: dict, ctx: dict) -> list:
    if not ctx["docker_ok"]: return []
    pdoc, hc, acts, ql = _read_json(sdir / "patrol_status.json"), rroot / "extras" / "gemini-auto", [], _read_json(sdir / "quota_state.json").get("last_usage")
    qlast = ql if isinstance(ql, dict) else {}; eps = {k: f"reset:{int(r)}" for k, v in qlast.items() if isinstance(v, dict) and (r := _as_float(v.get("current_reset_ts"))) and r > 0}; dctx = {**ctx, "elapsed": max(0.0, (ctx["now"] - _iso_to_ts(pdoc.get("ts"))) / 60.0) if pdoc.get("ts") else 0.0, "qlast": qlast}
    for acct in sorted(str(a["name"]).strip() for a in (pdoc.get("accounts") or []) if _is_dormant_ready(a, running, sdir, dctx)):
        ok, att = _claim_retry(rems, f"dormant:{acct}", eps.get(acct, "dormant_reset"), ctx["ts"])
        if not ok: acts.append({"kind": "dormant_start", "account": acct, "status": "retry_capped", "attempts": att}); continue
        rc, _ = _run_cmd([str(hc / "gauto"), "start", "-a", acct], hc, 60.0); acts.append({"kind": "dormant_start", "account": acct, "status": "applied" if rc == 0 else "failed", "rc": rc, "attempts": att})
    return acts
def _wake_res(act: str, em: bool = False, sup: bool = False, wid: str = "") -> dict: return {"action": act, "wake_emitted": em, "wake_suppressed": sup, "wake_id": wid}
def _state_fp(reasons: list, ms: list, raw_a: list, pat_a: list) -> str: mlist = sorted([str(m.get(k) or "") for k in ("id", "status", "completed_at", "last_run_at", "updated_at", "verified_at")] for m in ms); return hashlib.sha256(json.dumps({"r": sorted(reasons), "m": mlist, "c": raw_a, "p": pat_a}, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()
def _resolve_wake(rroot: pathlib.Path, sdir: pathlib.Path, prev: dict, base: dict, ctx: dict) -> dict:
    sp, fp, pfp = sdir / "oob_watchdog_state.json", ctx["fingerprint"], prev.get("last_wake_fingerprint")
    if not ctx["reasons"]: nxt = {**base, "last_wake_fingerprint": "", "cleared_ts": ctx["ts"]} if pfp else base; (_write_json_atomic(sp, nxt) if nxt != prev else None); return _wake_res("noop")
    if pfp == fp: (_write_json_atomic(sp, base) if base != prev else None); return _wake_res("wake_suppressed", sup=True, wid=str(prev.get("last_wake_id") or ""))
    rid = f"oob-wake-{fp[:12]}-{int(ctx['now'])}"; _write_json_atomic(sdir / "spool" / "inbox" / f"{rid}.json", {"id": rid, "cwd": str(rroot), "argv": ["gtask", "meta-audit", "--force"], "timeout_sec": 120}); _write_json_atomic(sp, {**base, "last_wake_fingerprint": fp, "last_wake_id": rid, "last_wake_ts": ctx["ts"], "last_wake_reasons": ctx["reasons"]}); return _wake_res("wake_emitted", em=True, wid=rid)
def _prune_rems(rems: dict, running: set, svp: set) -> None: [rems.pop(k, None) for k in list(rems) if (k.startswith(("orphan:", "dormant:")) and k.split(":", 1)[1] in running) or (k.startswith("critic:") and k.split(":", 1)[1] not in svp)]
def _run_active_phase(rroot: pathlib.Path, sdir: pathlib.Path, running: set, svp: set, ctx: dict) -> tuple:
    if ctx["shadow"]: return [], _wake_res("shadow")
    with _flock(sdir / "oob_watchdog_state.lock", ctx["lock_timeout"]) as ok:
        if not ok: return [{"kind": "watchdog_state", "status": "lock_timeout"}], _wake_res("lock_timeout")
        prev = _read_json(sdir / "oob_watchdog_state.json", True)
        if prev is None: return [{"kind": "watchdog_state", "status": "state_read_error"}], _wake_res("state_read_error")
        rems = dict(prev.get("remediations") or {}); _prune_rems(rems, running, svp); oa, aids = _reclaim_orphans(sdir, running, rems, ctx); acts = oa + _reset_critics(sdir, svp, aids, rems, ctx) + _wake_dormant(rroot, sdir, running, rems, ctx)
        return acts, _resolve_wake(rroot, sdir, prev, {**prev, "remediations": rems} if (rems or prev.get("remediations")) else dict(prev), ctx)
def _collect_host_raw(rroot: pathlib.Path) -> dict:
    grc, gout = _run_cmd(["git", "status", "--porcelain"], rroot, 5.0); hc = rroot / "extras" / "gemini-auto"; dirty, (hrc, _), (drc, dout) = [ln for ln in gout.splitlines() if ln.strip()], _run_cmd([sys.executable, str(hc / "ops" / "harnesscheck.py")], hc, 15.0), _run_cmd(["docker", "ps", "--filter", "name=gemini-auto-", "--format", "{{.Names}}"], rroot, 5.0); return {"git_clean": grc == 0 and not dirty, "git_dirty_count": len(dirty), "harness_rc": hrc, "docker_ok": drc == 0, "running_containers": sorted(ln.strip()[12:] for ln in dout.splitlines() if ln.strip().startswith("gemini-auto-"))}
def run_probe(repo_root: pathlib.Path, state_dir: pathlib.Path, cfg: dict) -> dict:
    t0, now, shadow = time.monotonic(), float(cfg.get("now") or time.time()), bool(cfg.get("shadow")); ts_iso, host = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), _collect_host_raw(repo_root)
    ms = [m for m in (_read_json(state_dir / "missions.json").get("missions") or []) if isinstance(m, dict)]; mm, pat = _mission_metrics(ms, now, cfg), sample_patrol(state_dir, now, float(cfg.get("stale_patrol_min", 15.0)))
    running, svp = set(host["running_containers"]), set(mm["stalled_verify_pending"]); anom = [k for k, hit in (("patrol_stale", pat["stale"]), ("container_drift", host["docker_ok"] and host["running_containers"] != pat["running_accounts"]), ("mission_stall", mm["mission_stall"]), ("verify_pending_stall", bool(svp)), ("harness_red", host["harness_rc"] != 0), ("primary_repo_dirty", not host["git_clean"])) if hit]
    w_r = [a for a in anom if a in WAKE_ANOMALIES]; fp = _state_fp(w_r, ms, host["running_containers"], pat["running_accounts"]) if w_r else ""
    rem_acts, wake = _run_active_phase(repo_root, state_dir, running, svp, {"docker_ok": host["docker_ok"], "now": now, "ts": ts_iso, "shadow": shadow, "lock_timeout": float(cfg.get("lock_timeout", LOCK_TIMEOUT_SEC)), "reasons": w_r, "fingerprint": fp})
    return {"ts": ts_iso, "mode": "shadow" if shadow else "active", "ok": True, **wake, "wake_reasons": w_r, "remediations": rem_acts, "state_fingerprint": fp, "duration_ms": int((time.monotonic() - t0) * 1000), "parity_ok": not anom, "anomalies": anom, "raw": {**host, **{k: v for k, v in mm.items() if k != "mission_stall"}}, "patrol": pat}
def append_jsonl_bounded(path: pathlib.Path, record: dict, max_lines: int = MAX_LOG_LINES, timeout: float = LOCK_TIMEOUT_SEC) -> bool:
    with _flock(path.with_suffix(".lock"), timeout) as ok:
        if not ok: sys.stderr.write(f"[oob_watchdog] log lock timeout: {path}\n"); return False
        lines = (path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []) + [json.dumps(record, separators=(",", ":"), ensure_ascii=False)]; _write_text_atomic(path, "\n".join(lines[-max_lines:]) + "\n"); return True
def main(argv: list = None) -> int:
    ap = argparse.ArgumentParser(description="Norn OOB watchdog probe"); ap.add_argument("--repo-root", default=str(pathlib.Path.home() / "projects" / "sandbox-devd")); ap.add_argument("--state-dir", default=str(pathlib.Path.home() / ".local" / "share" / "gemini-auto")); ap.add_argument("--output", default="")
    for flg in ("--json", "--no-write", "--shadow"): ap.add_argument(flg, action="store_true")
    args = ap.parse_args(argv); sdir = pathlib.Path(args.state_dir).expanduser(); rec = run_probe(pathlib.Path(args.repo_root).expanduser(), sdir, {"shadow": args.shadow}); log_ok = True if args.no_write else append_jsonl_bounded(pathlib.Path(args.output).expanduser() if args.output else sdir / "oob_watchdog.jsonl", rec); (print(json.dumps(rec, ensure_ascii=False)) if args.json else None); return 0 if log_ok else 1
if __name__ == "__main__": raise SystemExit(main())
