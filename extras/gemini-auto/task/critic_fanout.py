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
from task.meta_audit import (
    CRITIC_ROLE,
    META_STATE_FILE,
    _critic_dedup_hit,
    should_trigger_critic,
    trigger_critic,
)
from task.router import build_budget_policy
from task.store import TaskStore

DEFAULT_CRITIC_MODEL = "helium"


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
    if not mission_worktree_path(mission):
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
    mid = str(mission.get("id") or "").strip()
    attempt = int(mission.get("attempts") or mission.get("attempt") or 1)
    return f"{mid}:{attempt}:verify_pending"


def plan_critic_fanout(
    missions: Sequence[Mapping],
    accounts: Sequence[AccountBudget],
    policy: Optional[BudgetPolicy] = None,
    dedup_checker: Optional[Callable[[Mapping], Optional[dict]]] = None,
    default_model: str = "",
) -> list:
    pol = policy or BudgetPolicy()
    candidates = [m for m in missions if is_isolated_verify_pending(m)]
    candidates.sort(key=lambda m: (int(m.get("priority", 50)), str(m.get("id") or "")))
    sim_accounts = list(accounts)
    used_accounts: set = set()
    planned: list = []
    for mission in candidates:
        mid = str(mission.get("id") or "").strip()
        prior = dedup_checker(mission) if dedup_checker is not None else None
        if prior is not None:
            planned.append({"mission": mission, "mission_id": mid, "skipped": True, "reason": "critic_already_dispatched", "task_id": prior.get("task_id", "")})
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
    dedup = lambda m: _critic_dedup_hit(spath, _critic_dedup_key(m), bool(cfg.force))
    planned = plan_critic_fanout(missions, accounts, policy=policy, dedup_checker=dedup)
    results: list = []
    for item in planned:
        if item.get("skipped"):
            row = {"mission_id": item["mission_id"], "skipped": True, "reason": item["reason"]}
            if item.get("task_id"):
                row["task_id"] = item["task_id"]
            if item.get("model"):
                row["model"] = item["model"]
            results.append(row)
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
        opts = {"account": item["account"], "model": item["model"], "force": bool(cfg.force)}
        results.append(trigger_critic(store, dict(item["mission"]), opts=opts, client_factory=client_factory))
    return results


def _handled_critic_ids(critics_out: Sequence[Mapping], missions: Sequence[Mapping]) -> set:
    handled: set = set()
    for c in critics_out or ():
        if isinstance(c, Mapping) and (not c.get("skipped") or c.get("reason") == "critic_already_dispatched"):
            handled.add(str(c.get("mission_id") or ""))
    for m in missions or ():
        if isinstance(m, Mapping) and m.get("critic_skip"):
            handled.add(str(m.get("id") or "").strip())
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
