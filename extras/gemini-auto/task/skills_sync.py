"""Lossless multi-account Gemini user-skills mirror, pack, and sync orchestration."""

import hashlib
import json
import pathlib
import shutil
import tarfile
from typing import Callable, Optional

import time

from swarm.lease_client import UnixLeaseClient
from task.router import list_account_snapshots
from task.service import cmd_new, cmd_read, cmd_rm, cmd_wait
from task.store import TaskError, TaskStore, _FileLock, parse_iso_ts, utc_now_iso, write_json_atomic
from task.vnc_ux import is_account_challenged

DEFAULT_SYNC_MODEL = "helium"
DEFAULT_SYNC_TIMEOUT = "10m"
DEFAULT_SYNC_IDLE = "10m"
MIRROR_SUBDIR = "skills-mirror"
MANIFEST_NAME = "manifest.json"
DEFAULT_BUNDLE_NAME = "skills-bundle.tar.gz"
SKILLS_SYNC_STATE_FILE = "skills_sync_state.json"
AUTO_SYNC_RETRY_COOLDOWN_SEC = 1800
_VALID_ACTIONS = ("status", "pack", "push")
_SKIP_NAMES = frozenset({".DS_Store", "__pycache__", ".git"})


def resolve_mirror_dir(store: TaskStore, override: str = "") -> pathlib.Path:
    raw = str(override or "").strip()
    if raw:
        return pathlib.Path(raw).expanduser().resolve()
    return store.root / MIRROR_SUBDIR


def _default_repo_root() -> pathlib.Path:
    here = pathlib.Path(__file__).resolve().parent.parent
    if here.name == "gemini-auto" and here.parent.name == "extras":
        return here.parent.parent
    return here


def _parse_csv_names(raw: str) -> list:
    out = []
    for part in str(raw or "").split(","):
        name = part.strip()
        if name and name not in out:
            out.append(name)
    return out


def _sanitize_relpath(rel_posix: str) -> tuple:
    """Strip .tmpl suffix so Gemini skill upload MIME checks never reject text templates."""
    if rel_posix.endswith(".tmpl") and len(rel_posix) > 5:
        return rel_posix[:-5], True
    return rel_posix, False


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _should_skip_rel(rel_parts: tuple) -> bool:
    return any(part in _SKIP_NAMES or part.startswith(".") for part in rel_parts)


def _iter_skill_files(skill_dir: pathlib.Path) -> list:
    files = []
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(skill_dir)
        if _should_skip_rel(rel.parts):
            continue
        files.append(path)
    return files


def scan_mirror(mirror_dir: pathlib.Path) -> dict:
    skills = {}
    total_files = 0
    if not mirror_dir.is_dir():
        return {"count": 0, "total_files": 0, "skills": {}}
    for entry in sorted(mirror_dir.iterdir()):
        if not entry.is_dir() or not (entry / "SKILL.md").is_file():
            continue
        entries = {}
        for fpath in _iter_skill_files(entry):
            rel = fpath.relative_to(entry).as_posix()
            entries[rel] = {"bytes": fpath.stat().st_size, "sha256": _sha256_file(fpath)}
            total_files += 1
        skills[entry.name] = entries
    return {"count": len(skills), "total_files": total_files, "skills": skills}


def _copy_skill_dir(src: pathlib.Path, dst: pathlib.Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for fpath in _iter_skill_files(src):
        rel = fpath.relative_to(src)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fpath, target)


def _sync_local_git_skills(mirror_dir: pathlib.Path, repo_root: pathlib.Path) -> list:
    synced = []
    mirror_dir.mkdir(parents=True, exist_ok=True)
    devctl_src = repo_root / "skill"
    if (devctl_src / "SKILL.md").is_file():
        _copy_skill_dir(devctl_src, mirror_dir / "devctl")
        synced.append("devctl")
    gswarm_src = repo_root / "extras" / "gemini-auto" / "skill" / "SKILL.md"
    if gswarm_src.is_file():
        dst = mirror_dir / "gswarm"
        if dst.exists():
            shutil.rmtree(dst)
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gswarm_src, dst / "SKILL.md")
        synced.append("gswarm")
    for skill_name in ("norn", "gtask"):
        src_dir = repo_root / "extras" / "gemini-auto" / "skill" / skill_name
        if (src_dir / "SKILL.md").is_file():
            _copy_skill_dir(src_dir, mirror_dir / skill_name)
            synced.append(skill_name)
    return synced


def _write_manifest(mirror_dir: pathlib.Path, scan: dict) -> pathlib.Path:
    manifest_path = mirror_dir / MANIFEST_NAME
    doc = {"count": scan["count"], "skills": scan["skills"]}
    tmp = mirror_dir / f".{MANIFEST_NAME}.tmp"
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest_path)
    return manifest_path


def _select_skill_names(scan: dict, requested: list) -> list:
    available = sorted(scan["skills"].keys())
    if not requested:
        if not available:
            raise TaskError("ERR_EMPTY_MIRROR", "No mirrored skills found to pack", 1)
        return available
    missing = [name for name in requested if name not in scan["skills"]]
    if missing:
        raise TaskError(
            "ERR_SKILL_NOT_FOUND",
            f"Skill(s) not found in mirror: {', '.join(missing)}",
            2,
            extra={"missing": missing},
        )
    return requested


def _write_sanitized_tarball(mirror_dir: pathlib.Path, skill_names: list, out_path: pathlib.Path) -> tuple:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    file_count = 0
    sanitized = []
    with tarfile.open(out_path, "w:gz") as tar:
        for name in skill_names:
            skill_dir = mirror_dir / name
            for fpath in _iter_skill_files(skill_dir):
                rel = fpath.relative_to(skill_dir).as_posix()
                clean_rel, changed = _sanitize_relpath(rel)
                if changed:
                    sanitized.append({"from": f"{name}/{rel}", "to": f"{name}/{clean_rel}"})
                tar.add(fpath, arcname=f"{name}/{clean_rel}")
                file_count += 1
    return file_count, sanitized


def pack_skills_bundle(mirror_dir: pathlib.Path, opts: Optional[dict] = None) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    synced_local = []
    if cfg.get("sync_local"):
        repo_root = pathlib.Path(cfg["repo_root"]).expanduser().resolve() if cfg.get("repo_root") else _default_repo_root()
        synced_local = _sync_local_git_skills(mirror_dir, repo_root)
    if not mirror_dir.is_dir():
        raise TaskError("ERR_MIRROR_NOT_FOUND", f"Skills mirror directory not found: {mirror_dir}", 1)
    scan = scan_mirror(mirror_dir)
    manifest_path = _write_manifest(mirror_dir, scan)
    requested = _parse_csv_names(cfg.get("skills") or "")
    selected = _select_skill_names(scan, requested)
    out_raw = str(cfg.get("out") or "").strip()
    bundle_path = pathlib.Path(out_raw).expanduser().resolve() if out_raw else (mirror_dir / DEFAULT_BUNDLE_NAME)
    file_count, sanitized = _write_sanitized_tarball(mirror_dir, selected, bundle_path)
    return {
        "ok": True,
        "action": "pack",
        "mirror_dir": str(mirror_dir),
        "manifest_path": str(manifest_path),
        "bundle_path": str(bundle_path),
        "bundle_bytes": bundle_path.stat().st_size,
        "bundle_sha256": _sha256_file(bundle_path),
        "skill_count": len(selected),
        "skills": selected,
        "file_count": file_count,
        "sanitized_files": sanitized,
        "synced_local": synced_local,
    }


def _is_online_ok(snap: dict) -> bool:
    return bool(snap.get("running")) and snap.get("auth_state") == "OK"


def _validate_explicit_targets(explicit: list, excluded: set, by_name: dict, dry_run: bool) -> list:
    targets = []
    for name in explicit:
        if name in excluded:
            continue
        snap = by_name.get(name)
        if not snap:
            raise TaskError("ERR_UNKNOWN_ACCOUNT", f"Unknown account sandbox: {name}", 2)
        if not dry_run and not _is_online_ok(snap):
            raise TaskError("ERR_SANDBOX_OFFLINE", f"Account {name!r} is not running with auth=OK", 1)
        targets.append(name)
    return targets


def _resolve_target_accounts(store: TaskStore, cfg: dict, client_factory: Callable) -> list:
    snapshots = list_account_snapshots(root=store.root, client_factory=client_factory)
    explicit = _parse_csv_names(cfg.get("to") or "")
    excluded = set(_parse_csv_names(cfg.get("exclude") or ""))
    all_online = bool(cfg.get("all_online"))
    if bool(explicit) == all_online:
        msg = "Use either --to or --all-online, not both" if explicit else "Specify --to <acct,...> or --all-online"
        raise TaskError("ERR_INVALID_ARGS", msg, 2)
    if all_online:
        targets = [s["name"] for s in snapshots if _is_online_ok(s) and s["name"] not in excluded]
        if not targets:
            raise TaskError("ERR_NO_ELIGIBLE_SANDBOX", "No online auth=OK sandboxes matched --all-online", 1)
        return targets
    by_name = {s["name"]: s for s in snapshots}
    return _validate_explicit_targets(explicit, excluded, by_name, bool(cfg.get("dry_run")))


def build_sync_prompt(skills: list, bundle_name: str, update_existing: bool = True) -> str:
    mode_rule = (
        "If `skills:save_skill` returns `already_exists`, call `skills:update_skill(name=<skill>, skill_dir=...)`."
        if update_existing
        else "If `skills:save_skill` returns `already_exists`, leave it untouched and record `skipped`."
    )
    skill_list = ", ".join(skills)
    return (
        f"Sync these {len(skills)} user skill(s) from the attached archive `{bundle_name}`: {skill_list}.\n\n"
        "Follow these steps strictly:\n"
        "1. First call `lookup_skills` with `skill_names=['system:skill-creator', 'system:skill-updater']` "
        "before invoking any skill write tool.\n"
        f"2. Extract `{bundle_name}` into `/tmp/skills_sync_stage` and verify each listed skill directory contains `SKILL.md`.\n"
        "3. For every listed skill, call `skills:save_skill(skill_dir='/tmp/skills_sync_stage/<skill>')` "
        "(ALWAYS use `skill_dir`, never `content=`, so bundled `references/`, `facets/`, and scripts stay intact). "
        f"{mode_rule}\n"
        "4. Reply with a compact per-skill summary table (`skill | status | files`) and total counts."
    )


def _cmd_status(store: TaskStore, cfg: dict, client_factory: Callable) -> dict:
    mirror_dir = resolve_mirror_dir(store, cfg.get("mirror_dir") or "")
    scan = scan_mirror(mirror_dir)
    manifest_path = mirror_dir / MANIFEST_NAME
    manifest_synced = False
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_synced = existing.get("skills") == scan["skills"]
        except (OSError, ValueError):
            manifest_synced = False
    accounts = list_account_snapshots(root=store.root, client_factory=client_factory)
    online = [a["name"] for a in accounts if _is_online_ok(a)]
    return {
        "ok": True,
        "action": "status",
        "mirror_dir": str(mirror_dir),
        "mirror_exists": mirror_dir.is_dir(),
        "manifest_exists": manifest_path.is_file(),
        "manifest_synced": manifest_synced,
        "skill_count": scan["count"],
        "file_count": scan["total_files"],
        "skills": sorted(scan["skills"].keys()),
        "online_accounts": online,
        "accounts": accounts,
    }


def _collect_push_results(store: TaskStore, spawned: list, cfg: dict, client_factory: Callable) -> tuple:
    task_ids = [item["task_id"] for item in spawned]
    timeout = str(cfg.get("timeout") or DEFAULT_SYNC_TIMEOUT)
    wait_res = cmd_wait(store, task_ids, timeout_spec=timeout, wait_opts={"partial": True}, client_factory=client_factory)
    keep_lease = bool(cfg.get("keep_lease"))
    results = []
    all_ok = True
    for item in spawned:
        tid = item["task_id"]
        read_res = cmd_read(store, tid, full=True, client_factory=client_factory)
        status = str(read_res.get("lease_status") or read_res.get("status") or "")
        released = False
        if not keep_lease and status != "HALTED":
            cmd_rm(store, tid, keep_record=True, client_factory=client_factory)
            released = True
        if status != "TURN_COMPLETED":
            all_ok = False
        results.append({
            "account": item["account"],
            "task_id": tid,
            "chat_url": str(read_res.get("chat_url") or item.get("chat_url") or ""),
            "status": status,
            "released": released,
            "latest_response": str(read_res.get("latest_response") or ""),
        })
    return all_ok, wait_res.get("outcome") or "", results


def _cmd_push(store: TaskStore, cfg: dict, client_factory: Callable) -> dict:
    mirror_dir = resolve_mirror_dir(store, cfg.get("mirror_dir") or "")
    targets = _resolve_target_accounts(store, cfg, client_factory)
    packed = pack_skills_bundle(mirror_dir, cfg)
    model = str(cfg.get("model") or DEFAULT_SYNC_MODEL).strip().lower()
    update_existing = not bool(cfg.get("no_update"))
    bundle_path = pathlib.Path(packed["bundle_path"])
    prompt = build_sync_prompt(packed["skills"], bundle_path.name, update_existing=update_existing)
    if cfg.get("dry_run"):
        return {
            "ok": True,
            "action": "push",
            "dry_run": True,
            "model": model,
            "targets": targets,
            "skill_count": packed["skill_count"],
            "skills": packed["skills"],
            "bundle_path": packed["bundle_path"],
            "sanitized_files": packed["sanitized_files"],
            "prompt": prompt,
        }
    spawned = []
    for acct in targets:
        rec = cmd_new(
            store,
            {
                "account": acct,
                "model": model,
                "title": f"sync-skills ({packed['skill_count']})",
                "role": "sync_skills",
                "prompt": prompt,
                "files": [packed["bundle_path"]],
                "idle": DEFAULT_SYNC_IDLE,
                "fallback": False,
            },
            client_factory=client_factory,
        )
        spawned.append({"account": acct, "task_id": rec["task_id"], "chat_url": rec.get("chat_url") or ""})
    bundle_sha = str(packed.get("bundle_sha256") or "")
    if cfg.get("async_mode"):
        _record_sync_pending(store.root, bundle_sha, spawned)
        return {
            "ok": True,
            "action": "push",
            "async": True,
            "model": model,
            "targets": targets,
            "skill_count": packed["skill_count"],
            "bundle_path": packed["bundle_path"],
            "bundle_sha256": bundle_sha,
            "tasks": spawned,
        }
    all_ok, outcome, results = _collect_push_results(store, spawned, cfg, client_factory)
    _record_sync_completed(store.root, bundle_sha, results)
    return {
        "ok": all_ok,
        "action": "push",
        "async": False,
        "outcome": outcome,
        "model": model,
        "targets": targets,
        "skill_count": packed["skill_count"],
        "bundle_path": packed["bundle_path"],
        "bundle_sha256": bundle_sha,
        "results": results,
    }


def _read_sync_state(root: pathlib.Path) -> dict:
    path = root / SKILLS_SYNC_STATE_FILE
    if not path.is_file():
        return {"bundle_sha256": "", "accounts": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"bundle_sha256": "", "accounts": {}}
    if not isinstance(doc, dict):
        return {"bundle_sha256": "", "accounts": {}}
    accts = doc.get("accounts")
    return {"bundle_sha256": str(doc.get("bundle_sha256") or ""), "accounts": dict(accts) if isinstance(accts, dict) else {}}


def _update_sync_state(root: pathlib.Path, updater: Callable[[dict], None]) -> dict:
    path = root / SKILLS_SYNC_STATE_FILE
    with _FileLock(root / ".skills_sync.lock"):
        state = _read_sync_state(root)
        updater(state)
        write_json_atomic(path, state)
        return state


def _record_sync_pending(root: pathlib.Path, bundle_sha: str, spawned: list) -> None:
    if not bundle_sha or not spawned:
        return
    now_iso = utc_now_iso()

    def _upd(st: dict) -> None:
        st["bundle_sha256"] = bundle_sha
        accts = st.setdefault("accounts", {})
        for item in spawned:
            name = str(item.get("account") or "")
            if not name:
                continue
            rec = dict(accts.get(name) or {})
            rec.update({"pending_sha256": bundle_sha, "pending_task_id": str(item.get("task_id") or ""), "pending_at": now_iso})
            accts[name] = rec

    _update_sync_state(root, _upd)


def _record_sync_completed(root: pathlib.Path, bundle_sha: str, results: list) -> None:
    if not bundle_sha or not results:
        return
    now_iso = utc_now_iso()

    def _upd(st: dict) -> None:
        st["bundle_sha256"] = bundle_sha
        accts = st.setdefault("accounts", {})
        for item in results:
            name = str(item.get("account") or "")
            if not name:
                continue
            rec = dict(accts.get(name) or {})
            status = str(item.get("status") or "")
            rec["last_status"] = status
            rec["pending_sha256"] = ""
            rec["pending_task_id"] = ""
            if status == "TURN_COMPLETED":
                rec["synced_sha256"] = bundle_sha
                rec["synced_at"] = now_iso
            accts[name] = rec

    _update_sync_state(root, _upd)


def _bundle_skill_names(mirror_dir: pathlib.Path, bundle_path: pathlib.Path) -> list:
    scan = scan_mirror(mirror_dir)
    if scan["skills"]:
        return sorted(scan["skills"].keys())
    try:
        with tarfile.open(bundle_path, "r:gz") as tar:
            names = {m.name.split("/", 1)[0] for m in tar.getmembers() if m.name and "/" in m.name}
    except (OSError, tarfile.TarError):
        return []
    return sorted(n for n in names if n and not n.startswith("."))


def _is_completed_sync_record(rec: Optional[dict]) -> bool:
    if not isinstance(rec, dict):
        return False
    lease_status = str(rec.get("lease_status") or "").upper()
    has_halt_or_error = bool(
        str(rec.get("halt_reason") or "").strip() or str(rec.get("error") or "").strip()
    )
    if lease_status in ("HALTED", "FAILED", "ERROR") or has_halt_or_error:
        return False
    return lease_status == "TURN_COMPLETED" or bool(str(rec.get("turn_completed_at") or "").strip())


def _resolve_pending_sync_status(store: TaskStore, tid: str, client_factory: Callable) -> str:
    try:
        snap = cmd_read(store, tid, full=False, client_factory=client_factory)
        status = str(snap.get("lease_status") or snap.get("status") or "").upper()
    except TaskError:
        status = "RELEASED"
    if status == "RELEASED" and _is_completed_sync_record(store.get_task(tid)):
        return "TURN_COMPLETED"
    return status


def _reconcile_pending_sync_tasks(store: TaskStore, state: dict, client_factory: Callable, now_iso: str) -> list:
    completed = []
    accts = state.setdefault("accounts", {})
    for name, raw in list(accts.items()):
        rec = dict(raw) if isinstance(raw, dict) else {}
        tid = str(rec.get("pending_task_id") or "").strip()
        if not tid:
            continue
        status = _resolve_pending_sync_status(store, tid, client_factory)
        if status == "TURN_COMPLETED":
            rec["synced_sha256"] = str(rec.get("pending_sha256") or "")
            rec["synced_at"] = now_iso
            rec["pending_sha256"] = ""
            rec["pending_task_id"] = ""
            rec["last_status"] = status
            accts[name] = rec
            completed.append({"account": name, "task_id": tid, "synced_sha256": rec["synced_sha256"]})
        elif status in ("HALTED", "FAILED", "RELEASED", "ERROR"):
            rec["last_failed_sha256"] = str(rec.get("pending_sha256") or "")
            rec["last_failed_at"] = now_iso
            rec["pending_sha256"] = ""
            rec["pending_task_id"] = ""
            rec["last_status"] = status
            accts[name] = rec
    return completed


def _is_eligible_for_idle_sync(snap: dict, acct_state: dict, bundle_sha: str, now_ts: float) -> tuple:
    if not _is_online_ok(snap):
        return False, "offline_or_unauth"
    if is_account_challenged(snap)[0]:
        return False, "challenged"
    if int(snap.get("active_leases") or 0) > 0:
        return False, "busy"
    if str(acct_state.get("synced_sha256") or "") == bundle_sha:
        return False, "up_to_date"
    if str(acct_state.get("pending_task_id") or "").strip():
        return False, "sync_in_flight"
    if str(acct_state.get("last_failed_sha256") or "") == bundle_sha:
        failed_ts = parse_iso_ts(acct_state.get("last_failed_at"))
        if failed_ts is not None and (now_ts - failed_ts) < AUTO_SYNC_RETRY_COOLDOWN_SEC:
            return False, "retry_cooldown"
    return True, "stale_digest"


def _dispatch_idle_sync_account(
    store: TaskStore,
    snap: dict,
    accts: dict,
    ctx: dict,
    client_factory: Callable,
) -> tuple:
    name = str(snap.get("name") or "").strip()
    if not name:
        return None, None
    ok, reason = _is_eligible_for_idle_sync(snap, accts.get(name) or {}, ctx["bundle_sha"], ctx["now_ts"])
    if not ok:
        return None, {"account": name, "reason": reason}
    if ctx["dry_run"]:
        return {"account": name, "dry_run": True, "bundle_sha256": ctx["bundle_sha"]}, None
    try:
        rec = cmd_new(
            store,
            {
                "account": name,
                "model": ctx["model"],
                "title": f"sync-skills ({ctx['skill_count']})",
                "role": "sync_skills",
                "prompt": ctx["prompt"],
                "files": [ctx["bundle_path"]],
                "idle": DEFAULT_SYNC_IDLE,
                "fallback": False,
            },
            client_factory=client_factory,
        )
    except TaskError as exc:
        return None, {"account": name, "reason": exc.code}
    entry = dict(accts.get(name) or {})
    entry.update({"pending_sha256": ctx["bundle_sha"], "pending_task_id": str(rec.get("task_id") or ""), "pending_at": ctx["now_iso"]})
    accts[name] = entry
    return {"account": name, "task_id": str(rec.get("task_id") or ""), "bundle_sha256": ctx["bundle_sha"]}, None


def _resolve_idle_sync_bundle(store: TaskStore, cfg: dict) -> tuple:
    if cfg.get("enabled") is False:
        return None, None, "disabled"
    mirror_dir = resolve_mirror_dir(store, cfg.get("mirror_dir") or "")
    raw_bundle = cfg.get("bundle_path")
    bundle_path = pathlib.Path(raw_bundle).expanduser().resolve() if raw_bundle else (mirror_dir / DEFAULT_BUNDLE_NAME)
    if not bundle_path.is_file():
        return None, None, "no_bundle"
    skills = _bundle_skill_names(mirror_dir, bundle_path)
    if not skills:
        return None, None, "empty_bundle"
    return bundle_path, skills, ""


def auto_sync_idle_sandboxes(
    store: TaskStore,
    snaps: list,
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    """Auto-push skills-bundle.tar.gz to healthy idle sandboxes when bundle digest is newer."""
    cfg = opts if isinstance(opts, dict) else {}
    bundle_path, skills, skip_reason = _resolve_idle_sync_bundle(store, cfg)
    if skip_reason:
        return {"ok": True, "skipped": True, "reason": skip_reason, "triggered": [], "completed": []}
    bundle_sha = _sha256_file(bundle_path)
    now_ts = time.time() if cfg.get("now_ts") is None else float(cfg["now_ts"])
    now_iso = utc_now_iso()
    state = _read_sync_state(store.root)
    completed = _reconcile_pending_sync_tasks(store, state, client_factory, now_iso)
    ctx = {
        "bundle_sha": bundle_sha,
        "bundle_path": str(bundle_path),
        "skill_count": len(skills),
        "prompt": build_sync_prompt(skills, bundle_path.name, update_existing=True),
        "model": str(cfg.get("model") or DEFAULT_SYNC_MODEL).strip().lower(),
        "now_ts": now_ts,
        "now_iso": now_iso,
        "dry_run": bool(cfg.get("dry_run")),
    }
    triggered, skipped = [], []
    accts = state.setdefault("accounts", {})
    for snap in snaps or []:
        trig, skip = _dispatch_idle_sync_account(store, snap, accts, ctx, client_factory)
        if trig:
            triggered.append(trig)
        elif skip:
            skipped.append(skip)
    if not ctx["dry_run"] and (completed or triggered or state.get("bundle_sha256") != bundle_sha):
        state["bundle_sha256"] = bundle_sha
        _update_sync_state(store.root, lambda st: st.update(state))
    return {"ok": True, "bundle_sha256": bundle_sha, "triggered": triggered, "completed": completed, "skipped_accounts": skipped}


def cmd_sync_skills(store: TaskStore, opts: Optional[dict] = None, client_factory: Callable = UnixLeaseClient) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    action = str(cfg.get("action") or "status").strip().lower()
    if action not in _VALID_ACTIONS:
        raise TaskError("ERR_INVALID_ARGS", f"Unknown sync-skills action {action!r} (expected: status | pack | push)", 2)
    if action == "status":
        return _cmd_status(store, cfg, client_factory)
    if action == "pack":
        return pack_skills_bundle(resolve_mirror_dir(store, cfg.get("mirror_dir") or ""), cfg)
    return _cmd_push(store, cfg, client_factory)


def _format_push_text(res: dict) -> str:
    if res.get("dry_run"):
        return (
            f"[gtask] DRY-RUN push ({res['model']}) -> {', '.join(res['targets'])} | "
            f"{res['skill_count']} skill(s) via {res['bundle_path']}"
        )
    if res.get("async"):
        lines = [f"[gtask] spawned {len(res['tasks'])} sync task(s) ({res['model']}):"]
        for t in res["tasks"]:
            lines.append(f"  - {t['account']}: {t['task_id']} {t.get('chat_url') or ''}".rstrip())
        return "\n".join(lines)
    lines = [f"[gtask] sync-skills push ({res.get('outcome') or 'DONE'}):"]
    for item in res.get("results") or []:
        rel_txt = "released" if item.get("released") else "kept"
        lines.append(f"  - {item['account']}: {item['task_id']} | {item['status']} ({rel_txt}) {item.get('chat_url') or ''}".rstrip())
    return "\n".join(lines)


def format_skills_sync_text(res: dict) -> str:
    action = res.get("action") or ""
    if action == "status":
        online = ", ".join(res.get("online_accounts") or []) or "none"
        sync_flag = "synced" if res.get("manifest_synced") else "stale/missing"
        return (
            f"[gtask] skills-mirror: {res['mirror_dir']} | "
            f"{res['skill_count']} skill(s), {res['file_count']} file(s) (manifest={sync_flag})\n"
            f"  online targets: {online}"
        )
    if action == "pack":
        san = len(res.get("sanitized_files") or [])
        return (
            f"[gtask] packed {res['skill_count']} skill(s) ({res['file_count']} files, "
            f"{res['bundle_bytes']} bytes, sanitized={san}) -> {res['bundle_path']}"
        )
    return _format_push_text(res)
