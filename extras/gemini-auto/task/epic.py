"""Long-horizon Epic harness: state machine, epics.json store, Initializer planner, and DAG materializer.

See docs/specs/norn-epic-harness.md for the full design contract.
"""

import json
import pathlib
import re
from typing import Callable, Optional, Sequence

from swarm.git_ops import SwarmGitError
from swarm.lease_client import UnixLeaseClient
from task.cli_ux import nested_action_hint
from task.dag_kernel import mission_from_dict, topological_order, validate_dag
from task.epic_progress import (
    append_progress_entry,
    build_epic_progress_tail,
    progress_log_path,
    read_progress_entries,
    record_epic_child_progress,
    render_progress_log_section,
)
from task.mission import (
    DEFAULT_MISSIONS_FILE,
    VALID_MISSION_MODELS,
    read_done_ids,
    read_missions,
    read_missions_with_archive,
    write_missions_compacted,
)
from task.repo_guard import ensure_epic_branch
from task.service import cmd_new
from task.store import (
    TaskError,
    TaskStore,
    _FileLock,
    utc_now_iso,
    write_json_atomic,
    write_text_atomic,
)

DEFAULT_EPICS_FILE = "epics.json"
DEFAULT_EPICS_LOCK = ".epics.lock"
DEFAULT_EPICS_DIR = "epics"
EPICS_SCHEMA_VERSION = 1

EPIC_STATE_PLANNING = "PLANNING"
EPIC_STATE_RUNNING = "RUNNING"
EPIC_STATE_FINAL_VERIFY = "FINAL_VERIFY"
EPIC_STATE_DONE = "DONE"
EPIC_STATE_PARKED = "PARKED"

EPIC_STATES = (
    EPIC_STATE_PLANNING,
    EPIC_STATE_RUNNING,
    EPIC_STATE_FINAL_VERIFY,
    EPIC_STATE_DONE,
    EPIC_STATE_PARKED,
)

VALID_EPIC_TRANSITIONS = {
    EPIC_STATE_PLANNING: frozenset({EPIC_STATE_RUNNING, EPIC_STATE_PARKED}),
    EPIC_STATE_RUNNING: frozenset({EPIC_STATE_FINAL_VERIFY, EPIC_STATE_PARKED, EPIC_STATE_PLANNING}),
    EPIC_STATE_FINAL_VERIFY: frozenset({EPIC_STATE_DONE, EPIC_STATE_RUNNING, EPIC_STATE_PARKED}),
    EPIC_STATE_DONE: frozenset(),
    EPIC_STATE_PARKED: frozenset({EPIC_STATE_PLANNING, EPIC_STATE_RUNNING}),
}

_BLOCKED_CHILD_STATES = frozenset({
    "FAILED",
    "BLOCKED",
    "HALTED",
    "DEADLOCKED",
    "PARKED_NEEDS_DECISION",
    "NEEDS_MERGE",
})
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def epic_slug(epic_id: str) -> str:
    cleaned = _SLUG_RE.sub("-", str(epic_id or "").strip()).strip("-.").lower()
    return cleaned or "epic"


def default_integration_branch(epic_id: str) -> str:
    return f"epic/{epic_slug(epic_id)}"


def default_spec_path(epic_id: str) -> str:
    return f"docs/specs/epic-{epic_slug(epic_id)}.md"


def default_tickets_dir(epic_id: str) -> str:
    return f"docs/exec-plans/{epic_slug(epic_id)}/tickets"


def default_progress_path(root: pathlib.Path, epic_id: str) -> pathlib.Path:
    return pathlib.Path(root) / DEFAULT_EPICS_DIR / epic_slug(epic_id) / "progress.md"


def validate_epic_transition(current: str, target: str) -> bool:
    cur = str(current or "").strip().upper()
    tgt = str(target or "").strip().upper()
    if cur not in VALID_EPIC_TRANSITIONS or tgt not in VALID_EPIC_TRANSITIONS:
        return False
    return tgt in VALID_EPIC_TRANSITIONS[cur]


def read_epics(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {"version": EPICS_SCHEMA_VERSION, "epics": []}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": EPICS_SCHEMA_VERSION, "epics": []}
    if not isinstance(doc, dict):
        return {"version": EPICS_SCHEMA_VERSION, "epics": []}
    epics = doc.get("epics")
    if not isinstance(epics, list):
        epics = []
    return {"version": int(doc.get("version") or EPICS_SCHEMA_VERSION), "epics": epics}


def find_epic(doc: dict, epic_id: str) -> Optional[dict]:
    want = str(epic_id or "").strip()
    if not want or not isinstance(doc, dict):
        return None
    for item in doc.get("epics") or []:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == want:
            return item
    return None


def _escape_md_cell(raw: object) -> str:
    text = " ".join(str(raw or "").split())
    return text.replace("|", "\\|") if text else "-"


def _render_child_dag_lines(missions: Sequence[dict]) -> list:
    if not missions:
        return ["_No child missions materialized yet (awaiting Initializer planning pass)._"]
    rows = ["| ID | Status | Depends On | Done Criteria | Notes |", "| :--- | :--- | :--- | :--- | :--- |"]
    for m in missions:
        deps = ", ".join(str(d) for d in (m.get("depends_on") or []) if str(d).strip()) or "-"
        rows.append(
            f"| {_escape_md_cell(m.get('id'))} "
            f"| {_escape_md_cell(m.get('status', 'PENDING'))} "
            f"| {_escape_md_cell(deps)} "
            f"| {_escape_md_cell(m.get('done_criteria'))} "
            f"| {_escape_md_cell(m.get('notes'))} |"
        )
    return rows


def render_progress_ledger(
    epic: dict,
    missions: Sequence[dict],
    entries: Optional[Sequence[dict]] = None,
) -> str:
    eid = _s(epic, "id", "EPIC")
    title = _s(epic, "title")
    header = f"# Epic Progress: {eid}" + (f" — {title}" if title else "")
    goal = _s(epic, "goal", title) or "(no goal specified)"
    notes = _s(epic, "notes") or "_None yet._"
    lines = [
        header,
        "",
        f"- **Status:** {epic.get('status', EPIC_STATE_PLANNING)}",
        f"- **Repo:** `{epic.get('repo', '')}`",
        f"- **Integration Branch:** `{epic.get('integration_branch', '')}`",
        f"- **Spec:** `{epic.get('spec_file', '')}`",
        f"- **Updated:** `{_s(epic, 'updated_at', utc_now_iso())}`",
        "",
        "## Goal",
        goal,
        "",
        "## Child Mission DAG",
        *_render_child_dag_lines(missions),
        "",
        "## Handoff Notes",
        notes,
    ]
    if entries:
        lines.extend(render_progress_log_section(entries))
    lines.append("")
    return "\n".join(lines)


def write_progress_ledger(
    epic: dict,
    missions: Sequence[dict],
    entries: Optional[Sequence[dict]] = None,
) -> pathlib.Path:
    pfile = pathlib.Path(str(epic.get("progress_file") or "")).expanduser()
    log_entries = read_progress_entries(pfile) if entries is None else list(entries)
    write_text_atomic(pfile, render_progress_ledger(epic, missions, entries=log_entries))
    return pfile


def build_initializer_prompt(epic: dict, root: pathlib.Path) -> str:
    eid = str(epic.get("id") or "")
    repo = str(epic.get("repo") or "")
    branch = str(epic.get("integration_branch") or default_integration_branch(eid))
    spec_file = str(epic.get("spec_file") or default_spec_path(eid))
    tickets_dir = str(epic.get("tickets_dir") or default_tickets_dir(eid))
    progress_file = str(epic.get("progress_file") or default_progress_path(root, eid))
    goal = str(epic.get("goal") or epic.get("title") or "").strip()
    files = [str(f).strip() for f in (epic.get("discovered_files") or []) if str(f).strip()]
    files_note = f"Discovered file inventory: {', '.join(files)}." if files else ""
    parts = [
        f"Execute Read-Only Initializer Planning Pass for Epic {eid}: {epic.get('title', '')} (repo: {repo}).",
        f"Goal: {goal}",
        files_note,
        f"Integration Branch: {branch} (do NOT edit repo source files, do NOT commit to main/user branch during PLANNING).",
        f"Skills & Outputs: Load `to-spec` and `to-tickets`; write EARS spec `{spec_file}` (mark unresolved product rules with `[NEEDS CLARIFICATION]`) and vertical tracer-bullet tickets `{tickets_dir}/01..NN.md` (each with `Blocked by` and `## Acceptance Criteria`) on `{branch}`; progress ledger: `{progress_file}`.",
        f"Materialize atomically via `devctl -- gtask epic materialize {eid} --tickets-dir {tickets_dir}` (never edit missions.json directly) and end immediately without writing implementation code.",
        "Rules: Inspect repo AGENTS.md/GLOSSARY.md/ADRs read-only; keep child tickets small, vertical, and independently testable; zero cycles or missing deps.",
    ]
    return " ".join(p for p in parts if p)


def _s(mapping: dict, key: str, default: str = "") -> str:
    val = mapping.get(key)
    text = "" if val is None else str(val).strip()
    return text if text else default


def _normalize_child_deps(raw: object) -> list:
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw or "").strip()
    return [part.strip() for part in text.split(",") if part.strip()] if text else []


def _build_child_card(epic: dict, raw: dict, now: str) -> dict:
    mid = _s(raw, "id")
    title = _s(raw, "title")
    criteria = _s(raw, "done_criteria")
    if not mid or not title:
        raise TaskError("ERR_INVALID_PLAN", "Every child mission requires non-empty 'id' and 'title'", 2)
    if not criteria:
        raise TaskError("ERR_INVALID_PLAN", f"Child mission {mid!r} requires machine-verifiable 'done_criteria'", 2)
    model = _s(raw, "model", _s(epic, "model", "helium")).lower()
    if model not in VALID_MISSION_MODELS:
        raise TaskError("ERR_INVALID_PLAN", f"Child mission {mid!r} has invalid model {model!r}", 2)
    priority = int(raw["priority"]) if raw.get("priority") is not None else int(epic.get("priority", 50))
    card = {
        "id": mid,
        "priority": priority,
        "status": "PENDING",
        "repo": _s(raw, "repo", _s(epic, "repo")),
        "model": model,
        "lock_scope": _s(raw, "lock_scope"),
        "title": title,
        "objective": _s(raw, "objective"),
        "done_criteria": criteria,
        "depends_on": _normalize_child_deps(raw.get("depends_on")),
        "epic_id": _s(epic, "id"),
        "integration_branch": _s(epic, "integration_branch"),
        "progress_file": _s(epic, "progress_file"),
        "worktree": raw.get("worktree", True),
        "created_at": now,
    }
    if raw.get("read_only"):
        card["read_only"] = True
    for opt_key in ("spec_file", "ticket_file", "execution_tier", "per_ticket_gate"):
        if _s(raw, opt_key):
            card[opt_key] = _s(raw, opt_key)
    for bool_key in ("critic_skip", "single_session_allowed"):
        if raw.get(bool_key):
            card[bool_key] = True
    return card


def validate_and_normalize_plan(epic: dict, plan: dict, existing_ids: set) -> list:
    if not isinstance(plan, dict):
        raise TaskError("ERR_INVALID_PLAN", "Epic plan must be a JSON object", 2)
    raw_missions = plan.get("missions")
    if not isinstance(raw_missions, list) or not raw_missions:
        raise TaskError("ERR_INVALID_PLAN", "Epic plan must include a non-empty 'missions' list", 2)
    now = utc_now_iso()
    cards, plan_ids = [], set()
    for item in raw_missions:
        if not isinstance(item, dict):
            raise TaskError("ERR_INVALID_PLAN", "Each entry in 'missions' must be a JSON object", 2)
        card = _build_child_card(epic, item, now)
        mid = card["id"]
        if mid in plan_ids or mid in existing_ids:
            raise TaskError("ERR_DUPLICATE_MISSION", f"Mission {mid!r} already exists in plan or backlog", 2)
        plan_ids.add(mid)
        cards.append(card)
    nodes = [mission_from_dict(c) for c in cards]
    stub_nodes = [mission_from_dict({"id": eid, "status": "DONE"}) for eid in sorted(existing_ids)]
    cycles, missing = validate_dag(nodes + stub_nodes)
    if cycles:
        raise TaskError("ERR_DAG_CYCLE", f"Epic plan contains dependency cycle(s): {cycles}", 2)
    if missing:
        raise TaskError("ERR_DAG_MISSING_DEP", f"Epic plan has missing dependencies: {missing}", 2)
    order = topological_order(nodes + stub_nodes)
    rank = {mid: idx for idx, mid in enumerate(order)}
    cards.sort(key=lambda c: rank.get(c["id"], 0))
    return cards


def _ordered_epic_child_ids(epic: dict, missions: Sequence[dict]) -> list:
    eid = _s(epic, "id")
    ordered, seen = [], set()
    for raw in epic.get("child_mission_ids") or ():
        cid = str(raw).strip()
        if cid and cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    for m in missions:
        if not isinstance(m, dict) or _s(m, "epic_id") != eid:
            continue
        mid = _s(m, "id")
        if mid and mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    return ordered


def _collect_epic_children(epic: dict, missions: Sequence[dict], done_ids: Sequence[str]) -> list:
    eid = _s(epic, "id")
    by_id = {_s(m, "id"): m for m in missions if isinstance(m, dict) and m.get("id")}
    done_set = {str(d).strip() for d in done_ids if str(d).strip()}
    rows = []
    for cid in _ordered_epic_child_ids(epic, missions):
        if cid in by_id:
            rows.append(dict(by_id[cid]))
        else:
            rows.append({"id": cid, "status": "DONE" if cid in done_set else "UNKNOWN", "epic_id": eid})
    return rows


def _recommend_epic_state(cur_state: str, counts: dict) -> str:
    if cur_state != EPIC_STATE_RUNNING:
        return cur_state
    if counts["total"] > 0 and counts["done"] == counts["total"]:
        return EPIC_STATE_FINAL_VERIFY
    if counts["blocked"] > 0 and counts["in_progress"] == 0 and counts["pending"] == 0:
        return EPIC_STATE_PARKED
    return cur_state


def compute_epic_status(epic: dict, missions: Sequence[dict], done_ids: Sequence[str]) -> dict:
    children = _collect_epic_children(epic, missions, done_ids)
    counts = {"total": len(children), "done": 0, "in_progress": 0, "verify_pending": 0, "pending": 0, "blocked": 0}
    bucket_map = {"DONE": "done", "IN_PROGRESS": "in_progress", "VERIFY_PENDING": "verify_pending"}
    for c in children:
        st = _s(c, "status", "PENDING").upper()
        key = bucket_map.get(st, "blocked" if st in _BLOCKED_CHILD_STATES else "pending")
        counts[key] += 1
    pct = round((counts["done"] / counts["total"]) * 100.0, 1) if counts["total"] else 0.0
    cur_state = _s(epic, "status", EPIC_STATE_PLANNING).upper()
    return {
        "epic": dict(epic),
        "counts": counts,
        "progress_pct": pct,
        "recommended_state": _recommend_epic_state(cur_state, counts),
        "children": children,
    }


def spawn_initializer_pass(
    store: TaskStore,
    epic_id: str,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    epath = store.root / DEFAULT_EPICS_FILE
    doc = read_epics(epath)
    epic = find_epic(doc, epic_id)
    if epic is None:
        raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {epic_id!r}", 2)
    prompt = build_initializer_prompt(epic, store.root)
    opts = {
        "account": "",
        "auto": True,
        "model": str(epic.get("model") or "neon"),
        "fallback": False,
        "reuse": False,
        "title": f"Epic Initializer {epic['id']}: {epic.get('title', '')}".strip(),
        "role": "epic:initializer",
        "idle": "30m",
        "max_steers": 6,
        "prompt": prompt,
    }
    res = cmd_new(store, opts, client_factory=client_factory)
    task_id = str(res.get("task_id") or "")
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        fresh = read_epics(epath)
        target = find_epic(fresh, epic_id)
        if target is not None:
            target["initializer_task_id"] = task_id
            target["updated_at"] = utc_now_iso()
            write_json_atomic(epath, fresh)
    return {
        "task_id": task_id,
        "account": str(res.get("account") or ""),
        "model": str(res.get("model") or epic.get("model") or ""),
        "chat_url": str(res.get("chat_url") or ""),
    }


def _build_new_epic_record(store: TaskStore, opts: dict) -> dict:
    eid = _s(opts, "id")
    title = _s(opts, "title")
    if not eid or not title:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic add requires --id and --title", 2)
    model = _s(opts, "model", "neon").lower()
    if model not in VALID_MISSION_MODELS:
        raise TaskError("ERR_INVALID_ARGS", f"Invalid model {model!r} (expected {', '.join(VALID_MISSION_MODELS)})", 2)
    now = utc_now_iso()
    record = {
        "id": eid,
        "title": title,
        "goal": _s(opts, "goal", title),
        "repo": _s(opts, "repo"),
        "model": model,
        "priority": int(opts["priority"]) if opts.get("priority") is not None else 30,
        "status": EPIC_STATE_PLANNING,
        "integration_branch": _s(opts, "integration_branch", default_integration_branch(eid)),
        "spec_file": _s(opts, "spec_file", default_spec_path(eid)),
        "tickets_dir": _s(opts, "tickets_dir", default_tickets_dir(eid)),
        "progress_file": _s(opts, "progress_file", str(default_progress_path(store.root, eid))),
        "child_mission_ids": [],
        "initializer_task_id": "",
        "created_at": now,
        "updated_at": now,
        "notes": _s(opts, "notes"),
    }
    if _s(opts, "source_mission_id"):
        record["source_mission_id"] = _s(opts, "source_mission_id")
    if opts.get("discovered_files"):
        record["discovered_files"] = [str(f).strip() for f in opts["discovered_files"] if str(f).strip()]
    if _s(opts, "escalated_from"):
        record["escalated_from"] = _s(opts, "escalated_from")
    return record


def _load_plan_dict(plan_file: str, raw_plan: object) -> Optional[dict]:
    if isinstance(raw_plan, dict):
        return raw_plan
    if not plan_file:
        return None
    p = pathlib.Path(plan_file).expanduser()
    if not p.is_file():
        raise TaskError("ERR_INVALID_ARGS", f"Plan file not found: {plan_file}", 2)
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TaskError("ERR_INVALID_PLAN", f"Invalid JSON in plan file {plan_file}: {exc}", 2) from exc
    if not isinstance(loaded, dict):
        raise TaskError("ERR_INVALID_PLAN", "Plan file must contain a JSON object", 2)
    return loaded


def create_epic(
    store: TaskStore,
    opts: dict,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    record = _build_new_epic_record(store, opts)
    eid = record["id"]
    epath = store.root / DEFAULT_EPICS_FILE
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        doc = read_epics(epath)
        if find_epic(doc, eid) is not None:
            raise TaskError("ERR_DUPLICATE_EPIC", f"Epic {eid!r} already exists", 2)
        doc["epics"].append(record)
        write_json_atomic(epath, doc)
    progress_path = write_progress_ledger(record, [])
    out = {
        "ok": True,
        "action": "add",
        "id": eid,
        "epic": record,
        "progress_file": str(progress_path),
        "initializer_prompt": build_initializer_prompt(record, store.root),
    }
    plan = _load_plan_dict(str(opts.get("plan_file") or ""), opts.get("plan"))
    if plan is not None:
        mat = materialize_epic_plan(store, eid, plan)
        out["materialized"] = mat
        out["epic"] = mat["epic"]
    elif opts.get("spawn"):
        init_res = spawn_initializer_pass(store, eid, client_factory=client_factory)
        out["initializer"] = init_res
        out["epic"]["initializer_task_id"] = init_res["task_id"]
    return out


def _insert_epic_children(mpath: pathlib.Path, epic: dict, plan: dict) -> tuple:
    from task.verify_policy import apply_execution_tier_to_cards, classify_epic_execution_tier

    with _FileLock(mpath.with_name(".missions.lock")):
        fresh = read_missions(mpath)
        if fresh is None:
            fresh = {"config": {"enabled": False, "target_concurrency": 3}, "missions": [], "done_ids": []}
        missions = fresh.setdefault("missions", [])
        existing_ids = {
            str(m.get("id") or "").strip() for m in missions if isinstance(m, dict) and m.get("id")
        } | set(read_done_ids(fresh))
        cards = validate_and_normalize_plan(epic, plan, existing_ids)
        policy = classify_epic_execution_tier(cards)
        apply_execution_tier_to_cards(cards, policy)
        missions.extend(cards)
        write_missions_compacted(mpath, fresh)
    return cards, policy


def _record_materialized_epic(epath: pathlib.Path, eid: str, new_ids: list, notes: str, policy: Optional[dict] = None) -> dict:
    with _FileLock(epath.with_name(DEFAULT_EPICS_LOCK)):
        fresh = read_epics(epath)
        target = find_epic(fresh, eid)
        if target is None:
            raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
        children = list(target.get("child_mission_ids") or [])
        children.extend(cid for cid in new_ids if cid not in children)
        target["child_mission_ids"] = children
        if isinstance(policy, dict) and policy.get("tier"):
            target["execution_tier"] = str(policy["tier"])
            target["verification_policy"] = dict(policy)
        if _s(target, "status").upper() == EPIC_STATE_PLANNING:
            target["status"] = EPIC_STATE_RUNNING
        if notes:
            target["notes"] = notes
        target["updated_at"] = utc_now_iso()
        updated = dict(target)
        write_json_atomic(epath, fresh)
    return updated


_INACTIVE_EPIC_STATUSES = frozenset({"PAUSED", "CANCELLED", "DONE", "HALTED"})


def _assert_epic_active(store: TaskStore, eid: str, epic_snap: dict) -> None:
    st = _s(epic_snap, "status").upper()
    if st in _INACTIVE_EPIC_STATUSES:
        raise TaskError("ERR_EPIC_INACTIVE", f"Epic {eid!r} is inactive (status={st})", 2)
    source_mid = _s(epic_snap, "source_mission_id")
    if not source_mid:
        return
    src = next((m for m in (read_missions_with_archive(store.root) or []) if isinstance(m, dict) and _s(m, "id") == source_mid), None)
    src_st = _s(src, "status").upper() if src else ""
    if src_st in _INACTIVE_EPIC_STATUSES:
        raise TaskError("ERR_EPIC_INACTIVE", f"Epic {eid!r} source mission {source_mid!r} is inactive (status={src_st})", 2)


def materialize_epic_plan(store: TaskStore, epic_id: str, plan: dict) -> dict:
    eid = str(epic_id or "").strip()
    if not eid:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic materialize requires <ID>", 2)
    epath = store.root / DEFAULT_EPICS_FILE
    mpath = store.root / DEFAULT_MISSIONS_FILE
    epic_snap = find_epic(read_epics(epath), eid)
    if epic_snap is None:
        raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
    _assert_epic_active(store, eid, epic_snap)
    cards, policy = _insert_epic_children(mpath, epic_snap, plan)
    new_ids = [c["id"] for c in cards]
    updated_epic = _record_materialized_epic(epath, eid, new_ids, _s(plan, "notes"), policy=policy)
    repo_raw = _s(updated_epic, "repo")
    int_branch = _s(updated_epic, "integration_branch")
    if repo_raw and int_branch:
        try:
            ensure_epic_branch(repo_raw, int_branch)
        except SwarmGitError:
            pass
    all_missions = read_missions_with_archive(store.root)
    done_ids = read_done_ids(read_missions(mpath))
    status = compute_epic_status(updated_epic, all_missions, done_ids)
    progress_path = write_progress_ledger(updated_epic, status["children"])
    return {
        "ok": True,
        "action": "materialize",
        "id": eid,
        "epic": updated_epic,
        "execution_tier": policy["tier"],
        "verification_policy": policy,
        "created_mission_ids": new_ids,
        "created_count": len(new_ids),
        "progress_file": str(progress_path),
    }


def list_epics(store: TaskStore) -> dict:
    doc = read_epics(store.root / DEFAULT_EPICS_FILE)
    all_missions = read_missions_with_archive(store.root)
    done_ids = read_done_ids(read_missions(store.root / DEFAULT_MISSIONS_FILE))
    items = []
    for epic in doc.get("epics") or []:
        if not isinstance(epic, dict) or not epic.get("id"):
            continue
        st = compute_epic_status(epic, all_missions, done_ids)
        items.append({
            "id": epic["id"],
            "title": epic.get("title", ""),
            "status": epic.get("status", EPIC_STATE_PLANNING),
            "recommended_state": st["recommended_state"],
            "integration_branch": epic.get("integration_branch", ""),
            "repo": epic.get("repo", ""),
            "progress_file": epic.get("progress_file", ""),
            "counts": st["counts"],
            "progress_pct": st["progress_pct"],
        })
    return {"ok": True, "action": "ls", "epics": items, "count": len(items)}


def get_epic_status(store: TaskStore, epic_id: str) -> dict:
    eid = str(epic_id or "").strip()
    if not eid:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic status requires <ID>", 2)
    epic = find_epic(read_epics(store.root / DEFAULT_EPICS_FILE), eid)
    if epic is None:
        raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
    all_missions = read_missions_with_archive(store.root)
    done_ids = read_done_ids(read_missions(store.root / DEFAULT_MISSIONS_FILE))
    st = compute_epic_status(epic, all_missions, done_ids)
    return {"ok": True, "action": "status", "id": eid, **st}


def materialize_epic_from_tickets(store: TaskStore, epic_id: str, tickets_dir: str) -> dict:
    from task.ticket_compiler import compile_tickets_dir, park_epic_for_clarification

    eid = str(epic_id or "").strip()
    if not eid:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic materialize requires <ID>", 2)
    epic = find_epic(read_epics(store.root / DEFAULT_EPICS_FILE), eid)
    if epic is None:
        raise TaskError("ERR_UNKNOWN_EPIC", f"Unknown epic {eid!r}", 2)
    tdir = pathlib.Path(tickets_dir)
    if not tdir.is_absolute():
        repo_dir = str(epic.get("repo") or "").strip()
        if repo_dir and (pathlib.Path(repo_dir) / tdir).exists():
            tdir = pathlib.Path(repo_dir) / tdir
    compiled = compile_tickets_dir(epic, tdir)
    if compiled.get("needs_clarification"):
        return park_epic_for_clarification(
            store, eid, compiled["clarification_items"], spec_file=str(compiled.get("spec_file") or "")
        )
    return materialize_epic_plan(store, eid, compiled)


def _cmd_epic_materialize(store: TaskStore, cfg: dict) -> dict:
    tickets_dir = str(cfg.get("tickets_dir") or "").strip()
    if tickets_dir:
        return materialize_epic_from_tickets(store, str(cfg.get("id") or ""), tickets_dir)
    plan = _load_plan_dict(str(cfg.get("plan_file") or ""), cfg.get("plan"))
    if plan is None:
        raise TaskError("ERR_INVALID_ARGS", "gtask epic materialize requires --tickets-dir or --plan-file", 2)
    return materialize_epic_plan(store, str(cfg.get("id") or ""), plan)


def _cmd_epic_gate(store: TaskStore, act: str, cfg: dict, client_factory: Callable) -> dict:
    from task.epic_gate import apply_epic_verdict, run_epic_final_gate

    eid = str(cfg.get("id") or "")
    if act == "verify":
        return run_epic_final_gate(store, eid, opts=cfg, client_factory=client_factory)
    return apply_epic_verdict(store, eid, str(cfg.get("verdict") or ""), notes=str(cfg.get("notes") or ""), fix_opts=cfg)


def cmd_epic(
    store: TaskStore,
    action: str = "ls",
    opts: Optional[dict] = None,
    client_factory: Callable = UnixLeaseClient,
) -> dict:
    cfg = opts if isinstance(opts, dict) else {}
    act = str(action or "ls").strip().lower()
    if act == "add":
        return create_epic(store, cfg, client_factory=client_factory)
    if act in ("ls", "list"):
        return list_epics(store)
    if act == "status":
        return get_epic_status(store, str(cfg.get("id") or ""))
    if act == "materialize":
        return _cmd_epic_materialize(store, cfg)
    if act in ("verify", "verdict"):
        return _cmd_epic_gate(store, act, cfg, client_factory)
    hint = nested_action_hint("gtask", "epic", act)
    msg = f"Unknown epic action: {act!r}" + (f". {hint}" if hint else "")
    raise TaskError("ERR_INVALID_ARGS", msg, 2)


def add_epic_parser(sub) -> None:
    p = sub.add_parser("epic", help="Manage long-horizon Epics (add | ls | status | materialize | verify | verdict)")
    p.add_argument("action", nargs="?", default="ls", help="add | ls | status | materialize | verify | verdict")
    p.add_argument("target_id", nargs="?", default="", help="Epic ID for status, materialize, verify, or verdict")
    p.add_argument("--id", dest="epic_id", default="", help="Epic ID for add")
    p.add_argument("--title", default="", help="Epic title for add")
    p.add_argument("--goal", default="", help="High-level Epic goal for add")
    p.add_argument("--goal-file", default="", help="Read Epic goal text from file")
    p.add_argument("--repo", default="", help="Target repository path")
    p.add_argument("--model", default="neon", help="Default model (helium | neon | carbon)")
    p.add_argument("--priority", type=int, default=30, help="Default priority for child missions")
    p.add_argument("--integration-branch", default="", help="Override integration branch (default epic/<slug>)")
    p.add_argument("--spec-file", default="", help="Override design spec path")
    p.add_argument("--progress-file", default="", help="Override progress.md handoff ledger path")
    p.add_argument("--plan-file", default="", help="JSON DAG plan file to materialize immediately")
    p.add_argument("--tickets-dir", default="", help="Directory of to-tickets Markdown files (01..NN.md) to compile deterministically")
    p.add_argument("--spawn", action="store_true", help="Spawn read-only Initializer planning session on add")
    p.add_argument("--verdict", default="", help="Final E2E Critic verdict (PASS | REJECT | PARK)")
    p.add_argument("--fix-title", default="", help="Targeted fix child title on REJECT verdict")
    p.add_argument("--fix-objective", default="", help="Targeted fix child objective on REJECT verdict")
    p.add_argument("--fix-criteria", default="", help="Targeted fix child done_criteria on REJECT verdict")
    p.add_argument("--notes", default="", help="Optional notes or verdict rationale")
    p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")


def extract_epic_cli_opts(args) -> dict:
    goal = str(getattr(args, "goal", "") or "")
    goal_file = str(getattr(args, "goal_file", "") or "")
    if goal_file:
        p = pathlib.Path(goal_file).expanduser()
        if not p.is_file():
            raise TaskError("ERR_INVALID_ARGS", f"Goal file not found: {goal_file}", 2)
        goal = p.read_text(encoding="utf-8").strip()
    return {
        "id": args.target_id or args.epic_id,
        "title": args.title,
        "goal": goal,
        "repo": args.repo,
        "model": args.model,
        "priority": args.priority,
        "integration_branch": args.integration_branch,
        "spec_file": args.spec_file,
        "progress_file": args.progress_file,
        "plan_file": args.plan_file,
        "tickets_dir": getattr(args, "tickets_dir", ""),
        "spawn": bool(args.spawn),
        "verdict": getattr(args, "verdict", ""),
        "fix_title": getattr(args, "fix_title", ""),
        "fix_objective": getattr(args, "fix_objective", ""),
        "fix_criteria": getattr(args, "fix_criteria", ""),
        "notes": args.notes,
    }


def _format_epic_status_text(res: dict) -> str:
    epic = res.get("epic") or {}
    c = res.get("counts") or {}
    lines = [
        f"[gtask] Epic {epic.get('id')} | {epic.get('status')} (rec={res.get('recommended_state')}) | "
        f"{c.get('done', 0)}/{c.get('total', 0)} ({res.get('progress_pct', 0.0)}%) | "
        f"branch={epic.get('integration_branch', '')}",
        f"  spec={epic.get('spec_file', '')} | progress={epic.get('progress_file', '')}",
    ]
    for child in res.get("children") or []:
        deps = ",".join(child.get("depends_on") or [])
        dep_txt = f" deps={deps}" if deps else ""
        lines.append(f"  - {child.get('id')} | {child.get('status')} | {child.get('title', '')}{dep_txt}")
    return "\n".join(lines)


def _format_epic_add_text(res: dict) -> str:
    epic = res.get("epic") or {}
    extra = ""
    if res.get("materialized"):
        extra = f" | materialized={res['materialized'].get('created_count', 0)}"
    elif res.get("initializer"):
        extra = f" | initializer={res['initializer'].get('task_id', '')}"
    return f"[gtask] Epic {epic.get('id')} added ({epic.get('status')}, branch={epic.get('integration_branch', '')}){extra}."


def _format_epic_verdict_text(res: dict) -> str:
    extra = f" | summary={res.get('delivery_summary_file', '')}" if res.get("delivery_summary_file") else ""
    if res.get("fix_mission_id"):
        extra = f" | fix={res['fix_mission_id']}"
    return f"[gtask] Epic {res.get('id')} verdict={res.get('verdict')} -> {res.get('status')}{extra}."


def _format_epic_list_text(res: dict) -> str:
    epics = res.get("epics") or []
    if not epics:
        return "[gtask] No epics registered."
    lines = [f"[gtask] {len(epics)} epic(s):"]
    for e in epics:
        c = e.get("counts") or {}
        lines.append(
            f"  - {e['id']} | {e['status']} | {c.get('done', 0)}/{c.get('total', 0)} ({e.get('progress_pct', 0.0)}%) | "
            f"{e.get('integration_branch', '')} | {e.get('title', '')}"
        )
    return "\n".join(lines)


def format_epic_text(res: dict) -> str:
    act = res.get("action")
    if act == "add":
        return _format_epic_add_text(res)
    if act == "materialize":
        return f"[gtask] Epic {res.get('id')} materialized {res.get('created_count', 0)} mission(s) -> {res.get('epic', {}).get('status', '')}."
    if act == "status":
        return _format_epic_status_text(res)
    if act == "verify":
        return f"[gtask] Epic {res.get('id')} final E2E gate: {res.get('outcome', '')} (regression={res.get('regression', {}).get('summary', '')})."
    if act == "verdict":
        return _format_epic_verdict_text(res)
    return _format_epic_list_text(res)
