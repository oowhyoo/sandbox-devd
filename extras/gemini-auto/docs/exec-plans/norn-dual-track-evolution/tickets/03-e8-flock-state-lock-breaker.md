# 03: Enable flock-guarded state lock-breaker without repo mutations (E8)

**Model:** neon
**Priority:** 5
**Lock scope:** oob-watchdog/
**Blocked by:** 02
**Status:** gated-by-e7-soak
**What to build:** Extend Track B out-of-band watchdog with Tier-1 non-code state remediation under `flock` (`.missions.lock` / `.tasks.lock`): reclaim orphan leases whose sandbox container is stopped, clear dead Critic dispatch markers for `VERIFY_PENDING` cards stalled `> 30m`, and invoke `./gauto start -a <acct>` for healthy dormant sandboxes whose 5h quota window has reset.

## Acceptance Criteria

- [ ] All state-ledger mutations acquire the exact `.missions.lock` / `.tasks.lock` `flock` file locks with bounded timeout (`<= 5s`) and atomic rename writes, guaranteeing zero JSON corruption alongside 2-minute `gtask-patrol.timer`.
- [ ] Each remediation action enforces a per-mission / per-account retry ceiling (`<= 3` attempts per distinct stall Episode) recorded in `oob_watchdog_state.json` and logs every action to `oob_watchdog.jsonl`.
- [ ] Watchdog performs zero writes to any tracked Git repository working tree or source file, and total Track B watchdog runtime code remains `<= 150` lines.
- [ ] Unit tests verify concurrent lock safety, orphan lease reclamation, `> 30m` stalled Critic reset, dormant quota-reset sandbox start, and hard retry-cap stop after 3 attempts.
