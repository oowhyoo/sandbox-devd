# 04: Idle `Worker Lease` Reclamation & `gtask prune`

**What to build:** Add idle-timeout lease reclamation (default 2 hours) in `extension/bg_lease.js` and host-side `gtask prune [--idle 2h]` so completed **Task Session** leases remain alive for follow-up turns but automatically release their browser tabs once idle beyond their window, without deleting the cloud **Chat Record**.

**Blocked by:** `01: gtask Tracer Bullet — Accounts, Spawn, List & Release`, `02: Attach Existing Chat Record End-to-End`

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extension/bg_lease.js` tracks `lastActivityAt` and per-lease `idleTimeoutSec` (default `7200`s) across `createLease`, `attachLease`, `sendTurn`, `get_lease`, and active generation/approval reports, and reclaims idle completed leases automatically (closing the tab, freeing the slot, and emitting `lease_reclaimed`).
- [ ] Running/generating leases are never reclaimed while active (`RUNNING` / `STARTING` / `SETTLING` / `has_pending_card`).
- [ ] `gtask prune [--idle 2h]` scans all online **Account Sandbox** instances, releases idle completed **Task Session** leases exceeding the threshold, marks them `RELEASED` in `tasks.json` while preserving `chat_url`, and reports the reclaimed count and IDs.
- [ ] Calling `gtask read` or `gtask send` on a previously reclaimed or container-restarted session reconciles its status to `RELEASED` and returns an actionable error pointing to `gtask attach <chat_url>`.
- [ ] Behavioral tests in `tests/lease_harness.js` (simulated clock expiry vs. active generation immunity) and `tests/test_gtask_cli.py` plus `./ops/verify-harness.sh` pass.
