"""Concurrent cross-account read-only L2 Critic fan-out for isolated VERIFY_PENDING worktrees."""

import time
from typing import Callable, Mapping, Optional, Sequence

from swarm.lease_client import UnixLeaseClient
from dataclasses import replace

from task.dag_kernel import (
    AccountBudget,
    BudgetPolicy,
    MissionNode,
    WakeEvent,
    WakeTrigger,
    _consume_account_slot,
    select_account_and_model,
    select_critic_model,
)
from task.critic import critic_dedup_key
from task.lease_gc import release_task_lease_quietly
from task.meta_audit import (
    CRITIC_ROLE,
    META_STATE_FILE,
    _critic_dedup_hit,
    _read_state,
    should_trigger_critic,
    trigger_critic,
)
from task.mission import DEFAULT_MISSIONS_FILE, read_missions, write_missions_compacted
from task.router import build_budget_policy
from task.sentinel import _APP_SID_RE, _is_active_critic_task
from task.store import TaskStore, _FileLock, utc_now_iso


DEAD_CRITIC_RETRY_COOLDOWN_SEC = 120


def _is_tab_stranded_idle(tab: object, lease_id: str) -> bool:
    if not isinstance(tab, dict):
        return False
    if str(tab.get("role") or "").strip().upper() != "LEASED":
        return False
    if str(tab.get("lease_id") or "").strip() != lease_id:
        return False
    if str(tab.get("dom_state") or "").strip().upper() != "IDLE":
        return False
    has_live_sid = bool(_APP_SID_RE.search(str(tab.get("url") or "")))
    has_intended_sid = bool(_APP_SID_RE.search(str(tab.get("intended_url") or "")))
    return (not has_live_sid) and has_intended_sid


def is_critic_tab_stranded(root, rec: Mapping) -> bool:
    acct = str(rec.get("account") or "").strip()
    lid = str(rec.get("lease_id") or "").strip()
    if not acct or not lid:
        return False
    from account_ctx import AccountError, load_account, read_account_status
    try:
        st_doc = read_account_status(load_account(acct, root=root))
    except (AccountError, OSError, ValueError):
        return False
    tabs = st_doc.get("tabs") if isinstance(st_doc, dict) else None
    if not isinstance(tabs, list):
        return False
    return any(_is_tab_stranded_idle(t, lid) for t in tabs)


def is_critic_record_retryable(root, rec: Optional[Mapping], entry: Mapping, now_ts: Optional[float]) -> bool:
    if rec is None:
        return False
    ts_now = time.time() if now_ts is None else float(now_ts)
    if (ts_now - float(entry.get("ts") or 0)) < DEAD_CRITIC_RETRY_COOLDOWN_SEC:
        return False
    if str(rec.get("status") or "").strip().upper() != "ACTIVE":
        return True
    if not _is_active_critic_task(dict(rec), ts_now):
        return True
    return is_critic_tab_stranded(root, rec)

def mission_worktree_path(mission: Mapping) -> str:
    raw = mission.get("worktree_path") or mission.get("worktree")
    if isinstance(raw, bool) or raw is None:
        return ""
    return str(raw).strip()


def is_isolated_verify_pending(mission: Mapping) -> bool:
    if not isinstance(mission, Mapping):
        return False
    if str(mission.get("status") or "").strip().upper() != "VERIFY_PENDING":
        return False
    if not mission_worktree_path(mission) and not bool(mission.get("read_only")):
        return False
    eligible, _ = should_trigger_critic(dict(mission))
    return eligible


def _pick_critic_account(
    node: MissionNode,
    sim_accounts: Sequence[AccountBudget],
    used_accounts: set,
    policy: BudgetPolicy,
) -> Optional[tuple]:
    unused = [a for a in sim_accounts if a.name not in used_accounts]
    if unused:
        choice = select_account_and_model(node, unused, policy)
        if choice is not None:
            return choice
    return select_account_and_model(node, sim_accounts, policy)


def _critic_dedup_key(mission: Mapping) -> str:
    return critic_dedup_key(mission, "verify_pending")


def _exhausted_mission_id(m: object, exhausted_keys: dict) -> str:
    if not isinstance(m, dict):
        return ""
    mid = str(m.get("id") or "").strip()
    if mid not in exhausted_keys or str(m.get("status") or "").strip().upper() != "VERIFY_PENDING":
        return ""
    return mid if _critic_dedup_key(m) == exhausted_keys[mid] else ""


def _apply_critic_exhausted_status(m: dict, now_iso: str) -> None:
    from task.blocker_routing import is_routine_auto_mission
    from task.integrator import apply_routine_auto_drop
    from task.meta_efficacy import apply_p0_failure_circuit_breaker

    if is_routine_auto_mission(m):
        apply_routine_auto_drop(m, reason="critic_exhausted", now_iso=now_iso)
        m["critic_exhausted"] = True
        return
    p0_status = apply_p0_failure_circuit_breaker(m, reason="critic_exhausted", now_iso=now_iso)
    if p0_status == "PARKED_NEEDS_DECISION":
        m["critic_exhausted"] = True
        return
    if p0_status == "PENDING":
        return
    m.update({
        "status": "HALTED",
        "halt_reason": "critic_exhausted",
        "last_halt_reason": "critic_exhausted",
        "critic_exhausted": True,
        "halted_at": now_iso,
    })


def _halt_exhausted_verify_pending(root, exhausted_keys: dict) -> set:
    mpath = root / DEFAULT_MISSIONS_FILE
    if not exhausted_keys or not mpath.is_file():
        return set()
    halted: set = set()
    with _FileLock(root / ".missions.lock"):
        doc = read_missions(mpath)
        items = doc.get("missions") if isinstance(doc, dict) else None
        if not isinstance(items, list):
            return set()
        now_iso = utc_now_iso()
        for m in items:
            mid = _exhausted_mission_id(m, exhausted_keys)
            if not mid:
                continue
            _apply_critic_exhausted_status(m, now_iso)
            halted.add(mid)
        if halted:
            write_missions_compacted(mpath, doc)
    return halted


def _dedup_plan_entry(mission: Mapping, mid: str, prior: Mapping) -> dict:
    is_exh = bool(prior.get("exhausted"))
    return {
        "mission": mission,
        "mission_id": mid,
        "skipped": True,
        "reason": "critic_exhausted" if is_exh else "critic_already_dispatched",
        "exhausted": is_exh,
        "task_id": prior.get("task_id", ""),
    }


def plan_critic_fanout(
    missions: Sequence[Mapping],
    accounts: Sequence[AccountBudget],
    policy: Optional[BudgetPolicy] = None,
    dedup_checker: Optional[Callable[[Mapping], Optional[dict]]] = None,
    default_model: str = "",
) -> list:
    pol = policy or BudgetPolicy()
    candidates = [m for m in missions if is_isolated_verify_pending(m)]
    candidates.sort(key=lambda m: (0 if str(m.get("severity") or "").strip().upper() == "P0" else 1, int(m.get("priority", 50)), str(m.get("id") or "")))
    sim_accounts = list(accounts)
    used_accounts: set = set()
    planned: list = []
    for mission in candidates:
        mid = str(mission.get("id") or "").strip()
        prior = dedup_checker(mission) if dedup_checker is not None else None
        if prior is not None:
            planned.append(_dedup_plan_entry(mission, mid, prior))
            continue
        model = str(mission.get("critic_model") or default_model or select_critic_model(mission)).strip().lower()
        node = MissionNode(id=f"critic:{mid}", model=model, read_only=True)
        choice = _pick_critic_account(node, sim_accounts, used_accounts, pol)
        if choice is None:
            planned.append({"mission": mission, "mission_id": mid, "skipped": True, "reason": "quota_unavailable", "model": model})
            continue
        acct_name, eff_model, _ = choice
        used_accounts.add(acct_name)
        sim_accounts = _consume_account_slot(sim_accounts, acct_name, eff_model)
        planned.append({"mission": mission, "mission_id": mid, "skipped": False, "account": acct_name, "model": eff_model, "worktree_path": mission_worktree_path(mission)})
    return planned


def _skipped_critic_row(item: Mapping, halted_ids: set) -> dict:
    row = {"mission_id": item["mission_id"], "skipped": True, "reason": item["reason"]}
    if item.get("exhausted"):
        row["exhausted"] = True
        if item["mission_id"] in halted_ids:
            row["halted"] = True
    if item.get("task_id"):
        row["task_id"] = item["task_id"]
    if item.get("model"):
        row["model"] = item["model"]
    return row


def _reap_wedged_critic_if_needed(
    store: TaskStore,
    prior_entry: Optional[dict],
    now_ts: float,
    client_factory: Callable,
) -> tuple[str, bool]:
    if not isinstance(prior_entry, dict):
        return "", False
    tid = str(prior_entry.get("task_id") or "").strip()
    rec = store.get_task(tid) if tid else None
    if not rec or str(rec.get("status") or "").strip().upper() != "ACTIVE":
        return "", False
    if not is_critic_record_retryable(store.root, rec, prior_entry, now_ts):
        return "", False
    if release_task_lease_quietly(store, tid, client_factory=client_factory):
        return tid, False
    return tid, True


def dispatch_critic_fanout(
    store: TaskStore,
    missions: Sequence[Mapping],
    accounts: Sequence[AccountBudget],
    cfg,
    client_factory: Callable = UnixLeaseClient,
) -> list:
    now_ts = time.time()
    policy = build_budget_policy(
        store.root,
        target_concurrency=cfg.target_concurrency,
        max_concurrency=cfg.max_concurrency,
        now_ts=now_ts,
    )
    spath = store.root / META_STATE_FILE
    hist = _read_state(spath).get("critic_history")
    hist = hist if isinstance(hist, dict) else {}
    dedup = lambda m: _critic_dedup_hit(spath, _critic_dedup_key(m), bool(cfg.force), now_ts=now_ts)
    planned = plan_critic_fanout(missions, accounts, policy=policy, dedup_checker=dedup)
    exhausted_keys = {
        item["mission_id"]: _critic_dedup_key(item["mission"])
        for item in planned
        if item.get("skipped") and item.get("exhausted")
    }
    halted_ids = set() if cfg.dry_run else _halt_exhausted_verify_pending(store.root, exhausted_keys)
    results: list = []
    for item in planned:
        if item.get("skipped"):
            results.append(_skipped_critic_row(item, halted_ids))
            continue
        if cfg.dry_run:
            results.append({
                "ok": True,
                "triggered": True,
                "skipped": False,
                "dry_run": True,
                "mission_id": item["mission_id"],
                "account": item["account"],
                "model": item["model"],
                "worktree_path": item["worktree_path"],
                "role": CRITIC_ROLE,
            })
            continue
        reaped_tid, reap_failed = _reap_wedged_critic_if_needed(
            store, hist.get(_critic_dedup_key(item["mission"])), now_ts, client_factory,
        )
        if reap_failed:
            results.append({
                "ok": False,
                "triggered": False,
                "skipped": True,
                "reason": "critic_reap_failed",
                "mission_id": item["mission_id"],
                "task_id": reaped_tid,
            })
            continue
        opts = {"account": item["account"], "model": item["model"], "force": bool(cfg.force)}
        res = trigger_critic(store, dict(item["mission"]), opts=opts, client_factory=client_factory)
        if reaped_tid:
            res["reaped_task_id"] = reaped_tid
        results.append(res)
    return results


def _is_critic_bypassed_mission(mission: object) -> bool:
    if not isinstance(mission, Mapping):
        return False
    return bool(mission.get("critic_skip")) or should_trigger_critic(dict(mission)) == (False, "critic_fast_path")


def _handled_critic_ids(critics_out: Sequence[Mapping], missions: Sequence[Mapping]) -> set:
    handled: set = set()
    for c in critics_out or ():
        if not isinstance(c, Mapping) or c.get("exhausted") or c.get("reason") == "critic_exhausted":
            continue
        if not c.get("skipped") or c.get("reason") == "critic_already_dispatched":
            handled.add(str(c.get("mission_id") or ""))
    handled.update(str(m.get("id") or "").strip() for m in (missions or ()) if _is_critic_bypassed_mission(m))
    return handled


def filter_wakes_for_critics(
    wake_events: Sequence[WakeEvent],
    critics_out: Sequence[Mapping],
    missions: Sequence[Mapping] = (),
) -> list:
    handled = _handled_critic_ids(critics_out, missions)
    if not handled:
        return list(wake_events)
    filtered: list = []
    for ev in wake_events:
        if ev.trigger != WakeTrigger.ANTI_LAZINESS_VERIFICATION:
            filtered.append(ev)
            continue
        remaining = tuple(mid for mid in ev.mission_ids if mid not in handled)
        if remaining:
            filtered.append(replace(ev, mission_ids=remaining))
    return filtered
