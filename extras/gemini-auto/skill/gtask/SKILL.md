---
name: gtask
description: Manage general, Git-agnostic Gemini Web Task sessions across one or more gemini-auto Account Sandboxes via gtask (including @gtask requests). Use when spawning asynchronous research or long-running tasks, attaching existing /app/<id> chat records, reading/waiting across parallel sessions, steering/escalating models to Carbon, or reclaiming idle lease slots.
allowed-tools: execute_bash
---
# gtask

Coordinate standalone Gemini Web Task sessions (`t_<6hex>`) across one or more `gemini-auto` **Account Sandbox** instances (`MAX_WORKER_LEASES = 5` per sandbox) without requiring a host Git repository. All subcommands support `--json`.

## When to Use

- **Use `gtask`:** General non-Git Task sessions, cross-account fan-out (`--auto` or `-a <name>`), attaching an existing canonical `https://gemini.google.com/app/<id>` chat record, or interactively monitoring/steering multiple sessions.
- **Use `gswarm` instead:** Multi-module code changes inside a host Git repository requiring worktree isolation, dependency waves, and local merge gates.

## Workflow

1. **Check sandbox health and free slots:**
   ```bash
   gtask accounts
   gtask ls            # active sessions reconciled against live leases (--all includes RELEASED/HALTED)
   ```

2. **Spawn or attach asynchronously:**
   - Models (see `docs/models.md`): `helium`, `neon` (default), `carbon` (account-dependent). Pass `-f/--file <path>` (repeatable) to attach local files.
   - Target precedence: `-a <name>` > `--auto` (least-loaded online `auth_state == OK` sandbox) > `default_account`.
   ```bash
   # Spawn new session (returns immediately with task_id, account, lease_id, chat_url)
   gtask new --auto -m neon -t "Market scan" --idle 2h "Summarize Q4 trends"
   gtask new -a pro01 -m helium -f /tmp/bundle.tar.gz "Inspect attachment..."

   # Attach an existing canonical chat record (URL or bare chat_id)
   gtask attach -a pro01 https://gemini.google.com/app/<chat_id>
   ```

3. **Wait and read in parallel:**
   ```bash
   gtask wait <id1> <id2> --timeout 10m         # wait for all (--any returns on first completion)
   gtask read <id1>                             # bounded preview + status, turn_seq, approvals, anomalies
   gtask read <id1> --full                      # full latest_response
   ```

4. **Steer, switch model, or stop:**
   ```bash
   gtask send <id1> -m carbon "Verify sources and tighten section 2"
   gtask send <id1> --interrupt "Stop that approach; summarize key findings only"
   gtask stop <id1>                             # halt current turn without releasing lease slot
   ```

5. **Handle `HALTED` anomalies (never bypass):**
   When `read` or `wait` reports `HALTED` (`AUTH_REQUIRED`, `CAPTCHA_HALT`, `CARD_BLOCKED` / `card_skipped`, or `TAB_CLOSED`), do not retry in a loop or bypass safety prompts. Surface the reported `halt_reason`, `chat_url`, and sandbox `vnc_port` to the user so they can resolve sign-in, CAPTCHA, or disabled confirmation cards manually via noVNC.

6. **Clean up and reclaim slots:**
   ```bash
   gtask rm <id1>               # release browser tab/slot, mark RELEASED (keeps chat_url in cloud history)
   gtask prune                  # reclaim idle completed leases across all online sandboxes (--idle 90m)
   ```

## Gotchas

- **Steer budget:** Each session defaults to `max_steers = 5`. Exceeding it returns `ERR_STEER_BUDGET_EXCEEDED` (exit `3`); pass `--max-steers N` at `new`/`attach` time when longer loops are expected.
- **Canonical URLs only:** `gtask attach` accepts `https://gemini.google.com/app/<id>` or bare `<id>` (`ADR-006`). `/u/N/app/...` and external domains are rejected with `ERR_INVALID_CHAT_URL`.
- **Re-attaching reclaimed sessions:** Completed leases stay open for follow-ups and auto-reclaim after `--idle` (default `2h`). Cloud history is preserved; re-attach anytime via `gtask attach <chat_url>`.
