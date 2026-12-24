# 03: Multi-Session `read`, `wait`, `send`, `stop` & Halt Guardrails

**What to build:** Deliver the interactive supervision commands (`gtask read`, `gtask wait`, `gtask send`, `gtask stop`) with finite-autonomy steer budgets and hard-halt surfacing so a human-operated Gemini Task can monitor multiple concurrent **Task Session** instances, inspect responses, steer or escalate difficulty to `hard` (`Carbon`), and halt cleanly on safety, auth, or CAPTCHA blocks.

**Blocked by:** `01: gtask Tracer Bullet — Accounts, Spawn, List & Release`

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `gtask read <task_id> [--full]` fetches live `GET /v1/leases/<lease_id>`, updates `tasks.json`, and returns status, `turn_seq`, `approvals`, `chat_url`, bounded `latest_response` preview (or full text with `--full`), and any matching `card_skipped` / `auth_required` / `captcha_challenge` diagnostic anomaly.
- [ ] `gtask wait <task_id> [<task_id> ...] [--timeout 10m] [--any]` polls all target sessions until all (or any with `--any`) reach `TURN_COMPLETED` or `HALTED`, returning exit code `0` on completion and non-zero on halt or timeout.
- [ ] `gtask send <task_id> [-d simple|standard|hard] [--interrupt] [-t <title>] <message>` dispatches the next turn via `POST /v1/leases/<lease_id>/send` asynchronously, increments `steer_count`, and updates difficulty/title metadata in `tasks.json`.
- [ ] When `steer_count >= max_steers`, `gtask send` rejects with exit code `3` and `ERR_STEER_BUDGET_EXCEEDED`, surfacing `steer_count`, `max_steers`, and `chat_url` without sending to the browser.
- [ ] When a session hits `AUTH_REQUIRED`, `CAPTCHA_HALT`, `TAB_CLOSED`, or a `card_skipped (button_disabled)` anomaly on its `chat_id`, `gtask read`/`wait` transitions the record to `HALTED` and outputs the halt reason, `chat_url`, and sandbox `vnc_port` without attempting any bypass.
- [ ] `gtask stop <task_id>` calls `POST /v1/leases/<lease_id>/stop` to halt active generation while keeping the **Worker Lease** slot open for subsequent turns.
- [ ] End-to-end tests in `tests/test_gtask_cli.py` and `./ops/verify-harness.sh` pass.
