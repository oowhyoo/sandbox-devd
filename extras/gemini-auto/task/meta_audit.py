import json
import pathlib
import time
from typing import Callable

from swarm.lease_client import UnixLeaseClient
from task.service import cmd_new
from task.store import TaskError, TaskStore, utc_now_iso, write_json_atomic

META_STATE_FILE = "meta_audit_state.json"
META_REPORT_REL = "~/projects/sandbox-devd/extras/gemini-auto/docs/meta-system-audit.md"
META_TITLE = "GTask Meta-System Observer"


def _read_state(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {"enabled": True, "max_runs": 6, "runs_completed": 0, "min_interval_sec": 5400, "last_run_ts": 0}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"enabled": True, "max_runs": 6, "runs_completed": 0, "min_interval_sec": 5400, "last_run_ts": 0}
    return doc if isinstance(doc, dict) else {"enabled": True, "max_runs": 6, "runs_completed": 0, "min_interval_sec": 5400, "last_run_ts": 0}


def _build_meta_prompt(root: pathlib.Path, run_no: int) -> str:
    return " ".join([
        f"You are an independent Meta-System Observer (Run #{run_no}, fresh blank session) auditing the ENTIRE autonomous self-iteration chain end-to-end, NOT just one layer.",
        f"Inspect EVERY link via devctl: (1) Control plane: {root / 'patrol_log.jsonl'} (tail), {root / 'patrol_status.json'}, {root / 'quota_state.json'}, {root / 'missions.json'}, {root / 'observer_handoff.md'}, and systemd user timers;",
        f"(2) Gemini-auto runtime: {root / 'accounts'}/{{pro,pro01}}/state/{{status.json,events.jsonl,diagnostics.jsonl}} (tallies & tails) plus app/bridge.py and extension/{{bg_pool,bg_lease,content_lease,content_main}}.js;",
        "(3) Orchestration & docs: ~/projects/sandbox-devd/extras/gemini-auto/task/{patrol,mission,quota,router,service}.py and docs/gtask-bootstrap-report.md.",
        "Audit critically for STRUCTURAL flaws (NEVER settle for minimal band-aid patches): cross-layer races, reload/stall storms, orphan tabs, WS drops, log bloat, reactive scheduling gaps, 5h/weekly quota ROI, POLICY_DECISION_DENY friction, and whether Macro Observer actually enforces structural fixes instead of surface patches.",
        f"Immediate derivative action: append a concise timestamped audit to {META_REPORT_REL}, AND immediately inject/reprioritize 1-3 concrete P5-P20 META-* structural refactoring cards in {root / 'missions.json'} (no duplicates) with verifiable root-cause objectives and done_criteria, plus note urgent watchpoints in {root / 'observer_handoff.md'}.",
        "Guardrails: read-only on business repos; never touch live devd; never restart containers; never delete user data.",
    ])


def cmd_meta_audit(
    store: TaskStore,
    force: bool = False,
    model: str = "helium",
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    spath = store.root / META_STATE_FILE
    state = _read_state(spath)
    now_ts = time.time()
    runs = int(state.get("runs_completed") or 0)
    max_runs = int(state.get("max_runs") or 6)
    min_gap = int(state.get("min_interval_sec") or 5400)
    if not force and (not state.get("enabled") or runs >= max_runs or (now_ts - float(state.get("last_run_ts") or 0)) < min_gap):
        return {"ok": True, "skipped": True, "runs_completed": runs, "max_runs": max_runs}
    opts = {
        "auto": True,
        "model": str(model or "helium"),
        "fallback": True,
        "reuse": False,
        "title": f"{META_TITLE} #{runs + 1}",
        "idle": "45m",
        "max_steers": 12,
        "prompt": _build_meta_prompt(store.root, runs + 1),
    }
    try:
        res = cmd_new(store, opts, client_factory=client_factory)
    except TaskError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}
    state["runs_completed"] = runs + 1
    state["last_run_ts"] = int(now_ts)
    state["last_run_at"] = utc_now_iso()
    state["last_task_id"] = res.get("task_id")
    if state["runs_completed"] >= max_runs:
        state["enabled"] = False
    write_json_atomic(spath, state)
    return {"ok": True, "run": runs + 1, "task_id": res.get("task_id"), "account": res.get("account"), "model": res.get("model")}
