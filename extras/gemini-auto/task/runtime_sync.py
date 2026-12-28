"""Deterministic 0-token, strictly whitelisted Post-Merge Runtime Syncer."""

import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request
from typing import Optional

from task.store import utc_now_iso

MINDMIRROR_NVM_BIN = "/home/ffmx_debian/.nvm/versions/node/v24.22.1/bin"
DISABLE_ENV_VAR = "NORN_DISABLE_RUNTIME_SYNC"
_IS_ACTIVE_TIMEOUT_S = 10
_DEFAULT_PROBE_INTERVAL_S = 0.5
_DEFAULT_PROBE_REQ_TIMEOUT_S = 3.0

RUNTIME_SYNC_WHITELIST = {
    "/home/ffmx_debian/projects/mindmirror-platform": {
        "unit": "mindmirror-dev.service",
        "build_cmd": ("pnpm", "--dir", "frontend", "build"),
        "build_prefixes": ("frontend/",),
        "build_path_prefix": MINDMIRROR_NVM_BIN,
        "build_timeout_s": 180,
        "restart_prefixes": ("frontend/", "src/"),
        "restart_timeout_s": 20,
        "probe_url": "http://127.0.0.1:8000/admin/preview",
        "probe_accept": (200, 302),
        "probe_timeout_s": 10.0,
    },
    "/home/ffmx_debian/projects/home-hub": {
        "unit": "home-hub.service",
        "build_cmd": None,
        "build_prefixes": (),
        "build_path_prefix": "",
        "build_timeout_s": 0,
        "restart_prefixes": ("src/", "home_hub/", "static/", "templates/"),
        "restart_timeout_s": 20,
        "probe_url": "http://127.0.0.1:8090/api/snapshot",
        "probe_accept": (200,),
        "probe_timeout_s": 10.0,
    },
    "/home/ffmx_debian/projects/img-sorter": {
        "unit": "img-sorter-web.service",
        "build_cmd": None,
        "build_prefixes": (),
        "build_path_prefix": "",
        "build_timeout_s": 0,
        "restart_prefixes": ("src/", "img_sorter/", "web/", "static/"),
        "restart_timeout_s": 20,
        "probe_url": "http://127.0.0.1:8095/",
        "probe_accept": (200, 302),
        "probe_timeout_s": 10.0,
    },
}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _default_runner(cmd: list, cwd: pathlib.Path, env: dict, timeout: int):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _default_prober(url: str, timeout: float) -> int:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _norm_path_key(raw: str) -> str:
    if not raw:
        return ""
    try:
        return str(pathlib.Path(raw).expanduser().resolve())
    except OSError:
        return str(raw).rstrip("/")


def _lookup_whitelist(git_root: pathlib.Path, repo_raw: str, whitelist: dict) -> tuple:
    candidates = []
    for item in (str(git_root or ""), str(repo_raw or "")):
        raw_clean = item.strip().rstrip("/")
        if raw_clean:
            candidates.append(raw_clean)
            norm = _norm_path_key(raw_clean)
            if norm and norm not in candidates:
                candidates.append(norm)
    for key, spec in whitelist.items():
        key_clean = str(key).rstrip("/")
        key_norm = _norm_path_key(key_clean)
        if key_clean in candidates or key_norm in candidates:
            return key_clean, spec
    return "", None


def _normalize_changed_files(changed_files: list) -> list:
    out = []
    for raw in changed_files or ():
        rel = str(raw or "").strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if rel:
            out.append(rel)
    return out


def _matching_files(files: list, prefixes: tuple) -> list:
    if not prefixes:
        return []
    hits = []
    for rel in files:
        for pref in prefixes:
            if rel.startswith(pref):
                hits.append(rel)
                break
    return hits


def _build_env(base_env: dict, path_prefix: str) -> dict:
    env = dict(base_env)
    if not path_prefix:
        return env
    cur_path = env.get("PATH", "")
    parts = [p for p in cur_path.split(os.pathsep) if p]
    if path_prefix not in parts:
        env["PATH"] = f"{path_prefix}{os.pathsep}{cur_path}" if cur_path else path_prefix
    return env


def _run_step(runner, cmd: list, cwd: pathlib.Path, env: dict, timeout: int) -> tuple:
    try:
        proc = runner(cmd, cwd, env, timeout)
    except Exception as exc:
        return False, str(exc)[:400]
    rc = int(getattr(proc, "returncode", 1))
    if rc == 0:
        return True, (getattr(proc, "stdout", "") or "").strip()
    err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or f"exit {rc}").strip()
    return False, err[-400:]


def _service_is_active(runner, unit: str, cwd: pathlib.Path, env: dict) -> bool:
    ok, stdout = _run_step(runner, ["systemctl", "--user", "is-active", unit], cwd, env, _IS_ACTIVE_TIMEOUT_S)
    return ok and stdout.strip() == "active"


def _probe_with_retry(prober, spec: dict, cfg: dict) -> tuple:
    url = str(spec["probe_url"])
    accept = tuple(spec["probe_accept"])
    clock = cfg.get("clock", time.monotonic)
    sleep_fn = cfg.get("sleep", time.sleep)
    total_timeout = float(cfg.get("probe_timeout_s", spec.get("probe_timeout_s", 10.0)))
    interval = float(cfg.get("probe_interval_s", _DEFAULT_PROBE_INTERVAL_S))
    req_timeout = float(cfg.get("probe_req_timeout_s", _DEFAULT_PROBE_REQ_TIMEOUT_S))
    deadline = clock() + max(0.0, total_timeout)
    last_err = "probe failed"
    while True:
        try:
            code = int(prober(url, req_timeout))
            if code in accept:
                return True, code, ""
            last_err = f"unexpected HTTP {code} from {url} (accepted: {list(accept)})"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"[:400]
        if clock() >= deadline:
            return False, 0, last_err
        sleep_fn(interval)


def _fail(step: str, error: str, meta: dict) -> dict:
    return {
        "status": "FAILED",
        "step": step,
        "error": str(error)[:400],
        "checked_at": utc_now_iso(),
        **meta,
    }


def _skip(reason: str, meta: Optional[dict] = None) -> dict:
    out = {"status": "SKIPPED", "reason": reason, "checked_at": utc_now_iso()}
    if meta:
        out.update(meta)
    return out


def _execute_sync(git_path: pathlib.Path, spec: dict, need_build: bool, cfg: dict, meta: dict) -> dict:
    base_env = cfg["env"] if isinstance(cfg.get("env"), dict) else dict(os.environ)
    runner = cfg.get("runner", _default_runner)
    prober = cfg.get("prober", _default_prober)
    unit = str(spec["unit"])
    if not _service_is_active(runner, unit, git_path, base_env):
        return _skip("service_not_active", meta)
    built = False
    if need_build and spec.get("build_cmd"):
        b_env = _build_env(base_env, str(spec.get("build_path_prefix") or ""))
        ok, err = _run_step(runner, list(spec["build_cmd"]), git_path, b_env, int(spec["build_timeout_s"]))
        if not ok:
            return _fail("build", err, {**meta, "built": False, "restarted": False})
        built = True
    ok, err = _run_step(runner, ["systemctl", "--user", "restart", unit], git_path, base_env, int(spec["restart_timeout_s"]))
    if not ok:
        return _fail("restart", err, {**meta, "built": built, "restarted": False})
    probe_ok, status_code, probe_err = _probe_with_retry(prober, spec, cfg)
    if not probe_ok:
        return _fail("probe", probe_err, {**meta, "built": built, "restarted": True, "probe_url": spec["probe_url"]})
    return {
        "status": "SYNCED",
        "built": built,
        "restarted": True,
        "probe_url": spec["probe_url"],
        "probe_status": status_code,
        "synced_at": utc_now_iso(),
        **meta,
    }


def maybe_sync_local_runtime(
    git_root: pathlib.Path,
    repo_raw: str,
    mission: dict,
    changed_files: list,
    opts: Optional[dict] = None,
) -> dict:
    """Sync a whitelisted local preview service after primary-branch merge; never raises."""
    cfg = opts if isinstance(opts, dict) else {}
    env = cfg["env"] if isinstance(cfg.get("env"), dict) else os.environ
    if str(env.get(DISABLE_ENV_VAR, "")).strip() == "1":
        return _skip("disabled_by_env")
    whitelist = cfg["whitelist"] if isinstance(cfg.get("whitelist"), dict) else RUNTIME_SYNC_WHITELIST
    repo_key, spec = _lookup_whitelist(git_root, repo_raw, whitelist)
    if spec is None:
        return _skip("not_whitelisted")
    norm_files = _normalize_changed_files(changed_files)
    build_hits = _matching_files(norm_files, tuple(spec.get("build_prefixes") or ()))
    restart_hits = _matching_files(norm_files, tuple(spec.get("restart_prefixes") or ()))
    matched = sorted(set(build_hits + restart_hits))
    meta = {
        "repo": repo_key,
        "unit": str(spec["unit"]),
        "mission_id": str((mission or {}).get("id") or "").strip(),
        "matched_files": matched[:20],
    }
    if not matched:
        return _skip("no_trigger_paths", meta)
    git_path = pathlib.Path(git_root) if git_root else pathlib.Path(repo_key)
    try:
        return _execute_sync(git_path, spec, bool(build_hits), cfg, meta)
    except Exception as exc:
        return _fail("unexpected", str(exc), meta)
