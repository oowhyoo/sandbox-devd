"""Pure deterministic tier-weighted quota math, headroom ranking, and pacing (ADR-010 / VNEXT-14).

Zero I/O, zero network, zero subprocesses, and zero global mutable state.
"""

from dataclasses import dataclass
import datetime
from typing import Optional, Sequence

MAX_WORKER_LEASES = 5
DEFAULT_TARGET_CONCURRENCY = 0
DEFAULT_MAX_CONCURRENCY = 0
DEFAULT_PACING_5H_PCT = 65.0
DEFAULT_SOFT_5H_PCT = 85.0
DEFAULT_HARD_5H_PCT = 95.0
DEFAULT_SOFT_WEEKLY_PCT = 90.0
DEFAULT_HARD_WEEKLY_PCT = 98.0
DEFAULT_DOWNSHIFT_5H_PCT = 60.0
DEFAULT_DOWNSHIFT_WEEKLY_PCT = 75.0
DEFAULT_5H_IMMINENT_MINS = 90.0
DEFAULT_ELASTIC_5H_MAX_PCT = 50.0
DEFAULT_MODEL_5H_COSTS = (("neon", 12.0), ("helium", 6.0), ("carbon", 18.0))
DEFAULT_DEFER_REFRESH_SEC = 900
IN_FLIGHT_REFRESH_SEC = 300
DEFAULT_MAX_TURNS_5H = 40
DEFAULT_TIER_WEIGHT = 1.0
DEFAULT_ULTRA_TIER_WEIGHT = 5.0
DEFAULT_TIER_WEIGHTS = {"ultra": DEFAULT_ULTRA_TIER_WEIGHT, "pro": DEFAULT_TIER_WEIGHT}
DEFAULT_WEIGHTED_MAX_CONCURRENCY = 6

_HALT_STATES = frozenset({"AUTH_REQUIRED", "CAPTCHA_HALT"})
_HEAVY_MODELS = frozenset({"neon", "carbon"})
_LIGHT_MODELS = frozenset({"helium"})


def positive_tier_weight(val: object) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return round(float(val), 4) if float(val) > 0 else None


def default_tier_weight(account_name: str) -> float:
    norm = str(account_name or "").strip().lower()
    return DEFAULT_ULTRA_TIER_WEIGHT if norm.startswith("ultra") else DEFAULT_TIER_WEIGHT


def resolve_tier_weight(
    account: str,
    configured: object = None,
    tier_weights: Optional[dict] = None,
) -> float:
    """Resolve subscription tier weight (default ultra=5.0, pro/pro01=1.0)."""
    direct = positive_tier_weight(configured)
    if direct is not None:
        return direct
    norm = str(account or "").strip().lower()
    if isinstance(tier_weights, dict):
        exact = positive_tier_weight(tier_weights.get(norm))
        if exact is not None:
            return exact
        if norm.startswith("ultra"):
            ultra_w = positive_tier_weight(tier_weights.get("ultra"))
            if ultra_w is not None:
                return ultra_w
    return default_tier_weight(norm)


@dataclass(frozen=True)
class AccountBudget:
    name: str
    running: bool = True
    auth_state: str = "OK"
    active_leases: int = 0
    max_leases: int = MAX_WORKER_LEASES
    turns_5h: int = 0
    current_pct: Optional[float] = None
    weekly_pct: Optional[float] = None
    weekly_reset_imminent: bool = False
    cooldown_models: tuple = ()
    usage_fresh: bool = True
    mins_to_5h_reset: Optional[float] = None
    hours_to_weekly_reset: Optional[float] = None
    in_flight_models: tuple = ()
    ext_lag: int = 0
    next_reset_ts: Optional[float] = None
    cooldown_until: tuple = ()
    active_worker_leases: Optional[int] = None
    active_control_leases: int = 0
    control_in_flight_models: tuple = ()
    recently_challenged: bool = False
    tier_weight: Optional[float] = None

    def __post_init__(self) -> None:
        eff = positive_tier_weight(self.tier_weight)
        object.__setattr__(self, "tier_weight", eff if eff is not None else default_tier_weight(self.name))

    @property
    def free_slots(self) -> int:
        return max(0, self.max_leases - self.active_leases)

    @property
    def worker_leases(self) -> int:
        if self.active_worker_leases is not None:
            return max(0, self.active_worker_leases)
        return max(0, self.active_leases - self.active_control_leases)


@dataclass(frozen=True)
class BudgetPolicy:
    target_concurrency: int = DEFAULT_TARGET_CONCURRENCY
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    pacing_5h_pct: float = DEFAULT_PACING_5H_PCT
    soft_5h_pct: float = DEFAULT_SOFT_5H_PCT
    hard_5h_pct: float = DEFAULT_HARD_5H_PCT
    soft_weekly_pct: float = DEFAULT_SOFT_WEEKLY_PCT
    hard_weekly_pct: float = DEFAULT_HARD_WEEKLY_PCT
    downshift_5h_pct: float = DEFAULT_DOWNSHIFT_5H_PCT
    downshift_weekly_pct: float = DEFAULT_DOWNSHIFT_WEEKLY_PCT
    imminent_5h_mins: float = DEFAULT_5H_IMMINENT_MINS
    model_5h_costs: tuple = DEFAULT_MODEL_5H_COSTS
    max_turns_5h_per_account: int = DEFAULT_MAX_TURNS_5H


@dataclass(frozen=True)
class PacingSummary:
    state: str
    effective_concurrency: int
    target_concurrency: int
    reason: str
    weighted_remaining_units: float = 0.0
    account_limits: tuple = ()


def _iso_from_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def model_5h_cost(model: str, policy: Optional[BudgetPolicy] = None, tier_weight: float = 1.0) -> float:
    pol = policy or BudgetPolicy()
    norm = str(model or "neon").strip().lower()
    cost_map = dict(pol.model_5h_costs)
    base = float(cost_map.get(norm, cost_map.get("neon", 12.0)))
    return base / max(0.1, float(tier_weight))


def compute_in_flight_burn(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> float:
    pol = policy or BudgetPolicy()
    return round(sum(model_5h_cost(m, pol, acct.tier_weight) for m in acct.in_flight_models), 2)


def compute_control_in_flight_burn(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> float:
    pol = policy or BudgetPolicy()
    return round(sum(model_5h_cost(m, pol, acct.tier_weight) for m in acct.control_in_flight_models), 2)


def compute_worker_in_flight_burn(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> float:
    pol = policy or BudgetPolicy()
    return round(max(0.0, compute_in_flight_burn(acct, pol) - compute_control_in_flight_burn(acct, pol)), 2)


def compute_projected_5h_pct(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> Optional[float]:
    if acct.current_pct is None:
        return None
    return round(min(100.0, acct.current_pct + compute_in_flight_burn(acct, policy)), 2)


def compute_worker_projected_5h_pct(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> Optional[float]:
    if acct.current_pct is None:
        return None
    return round(min(100.0, acct.current_pct + compute_worker_in_flight_burn(acct, policy)), 2)


def compute_remaining_pro_units(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> float:
    proj = compute_projected_5h_pct(acct, policy)
    cur = 0.0 if proj is None else proj
    return round(max(0.0, 100.0 - cur) * float(acct.tier_weight), 2)


def is_5h_imminent(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> bool:
    pol = policy or BudgetPolicy()
    return acct.mins_to_5h_reset is not None and -5.0 <= acct.mins_to_5h_reset <= pol.imminent_5h_mins


def _acct_online_and_weekly_ok(acct: AccountBudget, policy: BudgetPolicy) -> bool:
    if not acct.running or acct.auth_state in _HALT_STATES or acct.free_slots <= 0:
        return False
    return acct.weekly_pct is None or acct.weekly_pct < policy.hard_weekly_pct


def is_expiring_5h_elastic(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> bool:
    pol = policy or BudgetPolicy()
    if not _acct_online_and_weekly_ok(acct, pol) or not is_5h_imminent(acct, pol):
        return False
    if acct.current_pct is None or acct.current_pct >= DEFAULT_ELASTIC_5H_MAX_PCT:
        return False
    proj = compute_projected_5h_pct(acct, pol)
    return proj is None or proj < pol.soft_5h_pct


def _slot_tier_for_pct(cur: Optional[float]) -> int:
    if cur is None or cur < 35.0:
        return 5
    for thresh, slots in ((50.0, 4), (65.0, 3), (75.0, 2)):
        if cur < thresh:
            return slots
    return 1


def _acct_healthy_quota(acct: AccountBudget, policy: BudgetPolicy) -> bool:
    if not acct.running or acct.auth_state in _HALT_STATES:
        return False
    if acct.weekly_pct is not None and acct.weekly_pct >= policy.hard_weekly_pct:
        return False
    proj = compute_projected_5h_pct(acct, policy)
    return proj is None or proj < policy.hard_5h_pct


def compute_account_slot_limit(acct: AccountBudget, policy: Optional[BudgetPolicy] = None) -> int:
    pol = policy or BudgetPolicy()
    if not _acct_healthy_quota(acct, pol):
        return 0
    hw_max = max(1, min(acct.max_leases, MAX_WORKER_LEASES))
    wk_tight = acct.weekly_pct is not None and acct.weekly_pct >= pol.soft_weekly_pct and not acct.weekly_reset_imminent
    return 1 if (acct.recently_challenged or wk_tight) else min(_slot_tier_for_pct(acct.current_pct), hw_max)


def has_projected_headroom(acct: AccountBudget, model: str, policy: BudgetPolicy) -> bool:
    if not _acct_online_and_weekly_ok(acct, policy):
        return False
    if acct.worker_leases >= compute_account_slot_limit(acct, policy):
        return False
    norm = str(model or "neon").strip().lower()
    if "*" in acct.cooldown_models or norm in acct.cooldown_models:
        return False
    proj = compute_projected_5h_pct(acct, policy)
    if proj is not None and (proj >= policy.hard_5h_pct or (proj + model_5h_cost(norm, policy, acct.tier_weight)) > 100.0):
        return False
    fresh_cool_5h = acct.usage_fresh and proj is not None and proj < policy.soft_5h_pct
    return fresh_cool_5h or acct.turns_5h < policy.max_turns_5h_per_account


def _model_tier_affinity(model: str, tier_weight: float) -> int:
    norm = str(model or "neon").strip().lower()
    if norm in _HEAVY_MODELS:
        return 0 if tier_weight > 1.0 else 1
    if norm in _LIGHT_MODELS:
        return 0 if tier_weight <= 1.0 else 1
    return 0


def account_rank_key(acct: AccountBudget, model: str, policy: BudgetPolicy) -> tuple:
    proj = compute_projected_5h_pct(acct, policy)
    cur = 0.0 if proj is None else proj
    wk = 0.0 if acct.weekly_pct is None else acct.weekly_pct
    soft_5h_hit = cur >= policy.soft_5h_pct
    soft_wk_hit = wk >= policy.soft_weekly_pct and not acct.weekly_reset_imminent
    over_soft = 1 if (soft_5h_hit or soft_wk_hit) else 0
    prefer_exp_5h = 0 if (is_5h_imminent(acct, policy) and not soft_5h_hit) else 1
    prefer_exp_wk = 0 if (acct.weekly_reset_imminent and wk < policy.soft_weekly_pct) else 1
    exp_5h_mins = max(0.0, acct.mins_to_5h_reset) if (prefer_exp_5h == 0 and acct.mins_to_5h_reset is not None) else 0.0
    eff_wk = 0.0 if (acct.weekly_reset_imminent and wk < policy.hard_weekly_pct) else wk
    affinity = _model_tier_affinity(model, acct.tier_weight)
    rem_units = compute_remaining_pro_units(acct, policy)
    return (over_soft, prefer_exp_5h, prefer_exp_wk, affinity, -rem_units, exp_5h_mins, acct.active_leases, eff_wk, acct.ext_lag, acct.turns_5h, acct.name)


def routing_reason_for_account(acct: AccountBudget, policy: BudgetPolicy) -> str:
    proj = compute_projected_5h_pct(acct, policy)
    if is_5h_imminent(acct, policy) and (proj is None or proj < policy.soft_5h_pct):
        return "expiring_5h_window"
    if acct.weekly_reset_imminent and (acct.weekly_pct is None or acct.weekly_pct < policy.soft_weekly_pct):
        return "expiring_weekly_window"
    if proj is not None:
        return "lowest_projected_5h"
    return "ready_dispatched"


def _elastic_boosted_cap(admittable: Sequence[AccountBudget], base_cap: int, pol: BudgetPolicy) -> int:
    bonus = sum(1 for a in admittable if is_expiring_5h_elastic(a, pol))
    return min(base_cap + bonus, sum(a.max_leases for a in admittable)) if bonus > 0 else 0


def _explicit_concurrency_cap(policy: BudgetPolicy) -> int:
    caps = [c for c in (policy.target_concurrency, policy.max_concurrency) if c and c > 0]
    return min(caps) if caps else 0


def _fleet_target_cap(online: Sequence[AccountBudget], explicit_cap: int) -> int:
    fleet_max = sum(max(1, min(a.max_leases, MAX_WORKER_LEASES)) for a in online)
    return min(fleet_max, explicit_cap) if (explicit_cap and fleet_max) else (explicit_cap or fleet_max or MAX_WORKER_LEASES)


def _weighted_normal_cap(admittable: Sequence[AccountBudget], base_cap: int, pol: BudgetPolicy, rem_units: float) -> int:
    if not any(a.tier_weight > 1.0 for a in admittable):
        return base_cap
    lease_cap = sum(a.max_leases for a in admittable)
    ceiling = max(pol.max_concurrency, DEFAULT_WEIGHTED_MAX_CONCURRENCY)
    return max(base_cap, min(lease_cap, ceiling, int(rem_units // 100.0)))


def _resolve_pacing_tier(admittable: Sequence[AccountBudget], caps: tuple, pol: BudgetPolicy, meta: tuple) -> PacingSummary:
    dyn_total, max_lim, target, explicit_cap = caps
    rem_units, limits = meta
    if max_lim >= 4:
        base = min(dyn_total, explicit_cap) if explicit_cap else dyn_total
        eff = _weighted_normal_cap(admittable, base, pol, rem_units) if explicit_cap else dyn_total
        return PacingSummary("normal", eff, target, "healthy_headroom", rem_units, limits)
    if max_lim >= 2:
        eff = min(dyn_total, max(1, explicit_cap - 1)) if explicit_cap else dyn_total
        return PacingSummary("paced", eff, target, "quota_pacing_5h_moderate", rem_units, limits)
    eff = min(dyn_total, 1) if explicit_cap else dyn_total
    return PacingSummary("tight", eff, target, "quota_pacing_tight_single_flight", rem_units, limits)


def compute_pacing_state(accounts: Sequence[AccountBudget], policy: Optional[BudgetPolicy] = None) -> PacingSummary:
    pol = policy or BudgetPolicy()
    explicit_cap = _explicit_concurrency_cap(pol)
    online = [a for a in accounts if a.running and a.auth_state not in _HALT_STATES]
    target = _fleet_target_cap(online, explicit_cap)
    if not online:
        return PacingSummary("deferred", 0, target, "no_online_accounts", 0.0)
    limits = tuple((a.name, compute_account_slot_limit(a, pol)) for a in online)
    admittable_accts = [a for a, (_, lim) in zip(online, limits) if lim > 0]
    admittable = [lim for _, lim in limits if lim > 0]
    if not admittable:
        return PacingSummary("deferred", 0, target, "projected_headroom_exhausted", 0.0, limits)
    rem_units = round(sum(compute_remaining_pro_units(a, pol) for a in admittable_accts), 2)
    boosted = _elastic_boosted_cap(admittable_accts, target, pol)
    if boosted > 0:
        return PacingSummary("elastic_burn", boosted, target, "expiring_5h_elastic_boost", rem_units, limits)
    return _resolve_pacing_tier(admittable_accts, (sum(admittable), max(admittable), target, explicit_cap), pol, (rem_units, limits))


def _cooldown_refresh_times(acct: AccountBudget, model: str) -> tuple:
    if "*" not in acct.cooldown_models and model not in acct.cooldown_models:
        return [], []
    times = [until for cm, until in acct.cooldown_until if cm in ("*", model) and until > 0]
    return times, [f"{acct.name}:cooldown"]


def _in_flight_only_blocked(acct: AccountBudget, model: str, policy: BudgetPolicy) -> bool:
    if not acct.in_flight_models or acct.current_pct is None:
        return False
    return acct.current_pct < policy.hard_5h_pct and (acct.current_pct + model_5h_cost(model, policy, acct.tier_weight)) <= 100.0


def _account_refresh_candidates(acct: AccountBudget, model: str, policy: BudgetPolicy, now_ts: Optional[float]) -> tuple:
    times, reasons = _cooldown_refresh_times(acct, model)
    if acct.next_reset_ts is not None and acct.next_reset_ts > 0:
        times.append(acct.next_reset_ts)
    elif now_ts is not None and acct.mins_to_5h_reset is not None and acct.mins_to_5h_reset > 0:
        times.append(now_ts + acct.mins_to_5h_reset * 60.0)
    proj = compute_projected_5h_pct(acct, policy)
    if proj is not None and (proj >= policy.hard_5h_pct or (proj + model_5h_cost(model, policy, acct.tier_weight)) > 100.0):
        reasons.append(f"{acct.name}:proj_5h={proj:.0f}%")
        if now_ts is not None and _in_flight_only_blocked(acct, model, policy):
            times.append(now_ts + IN_FLIGHT_REFRESH_SEC)
    return times, reasons


def compute_next_refresh_at(accounts: Sequence[AccountBudget], model: str, policy: BudgetPolicy, now_ts: Optional[float] = None) -> tuple:
    norm = str(model or "neon").strip().lower()
    all_times: list = []
    reasons: list = []
    for acct in accounts:
        if not acct.running or acct.auth_state in _HALT_STATES:
            continue
        t_list, r_list = _account_refresh_candidates(acct, norm, policy, now_ts)
        all_times.extend(t_list)
        reasons.extend(r_list)
    future = [t for t in all_times if now_ts is None or t > now_ts]
    if future:
        next_iso = _iso_from_ts(min(future))
    elif now_ts is not None:
        next_iso = _iso_from_ts(now_ts + DEFAULT_DEFER_REFRESH_SEC)
    else:
        next_iso = ""
    detail = f"model={norm} awaiting headroom ({', '.join(reasons[:3]) or 'no_eligible_sandbox'})"
    return next_iso, detail
