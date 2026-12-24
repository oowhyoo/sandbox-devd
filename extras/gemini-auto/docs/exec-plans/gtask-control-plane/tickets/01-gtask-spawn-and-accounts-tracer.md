# 01: `gtask` Tracer Bullet — Accounts, Spawn, List & Release

**What to build:** Deliver the working end-to-end `gtask` CLI (`accounts`, `new`, `ls`, `rm`, all supporting `--json`), its backing `task/` package (`store.py`, `router.py`, `service.py`), and `UnixLeaseClient.list_leases()` so a caller can inspect all **Account Sandbox** slots, spawn asynchronous **Task Session** instances (defaulting to `default_account`, targeting `-a <name>`, or picking the least-loaded online sandbox via `--auto`), list live-reconciled sessions, and release leases while preserving cloud `chat_url` records.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `gtask accounts [--json]` reports every registered **Account Sandbox** from `account_ctx.py` with `running`, `auth_state`, `signed_in_account`, `active_leases`, `free_slots` (`5 - active_leases`), and `recent_halt_reason`.
- [ ] `gtask new [-a <name> | --auto] [-d simple|standard|hard] [-t <title>] [--max-steers N] [--idle 2h] <prompt>` wakes the target sandbox, creates a **Worker Lease** with an idempotent `request_id`, persists an `ACTIVE` **Task Session** (`t_<6hex>`) in `flock`-protected atomic `<GAUTO_ROOT>/tasks.json`, and returns immediately without waiting for turn completion.
- [ ] `--auto` selects the online `auth_state == OK` sandbox with the fewest active leases, skips stopped/full/`AUTH_REQUIRED`/`CAPTCHA_HALT` sandboxes, and fails cleanly with `ERR_NO_ELIGIBLE_SANDBOX` (zero partial writes) when none qualify.
- [ ] Invalid arguments (empty prompt, invalid difficulty, mutually exclusive `-a` and `--auto`, or unknown account) exit with code `2` and structured error codes without mutating `tasks.json`.
- [ ] `gtask ls [-a <name>] [--all]` reconciles stored sessions against live `GET /v1/leases`, marking vanished leases `RELEASED` while keeping their `chat_url`, and returns clean empty output (`[]` in `--json`) when none exist.
- [ ] `gtask rm <task_id> [--keep-record]` calls `DELETE /v1/leases/<lease_id>`, transitions the **Task Session** to `RELEASED` preserving `chat_url`, and leaves existing `gswarm` CLI and tests untouched.
- [ ] Behavioral CLI tests in `tests/test_gtask_cli.py` (against simulated multi-sandbox Unix sockets + concurrent `flock` writes) and `./ops/verify-harness.sh` pass.
