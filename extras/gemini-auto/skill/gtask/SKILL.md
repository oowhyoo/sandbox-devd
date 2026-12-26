---
name: gtask
description: Manage general, Git-agnostic Gemini Web Task sessions across one or more gemini-auto Account Sandboxes via gtask (including @gtask requests). Use when spawning asynchronous research or long-running tasks, attaching existing /app/<id> chat records, reading/waiting across parallel sessions, managing the mission backlog, or inspecting one-shot fleet snapshots.
allowed-tools: execute_bash
---
# gtask

Coordinate standalone Gemini Web Task sessions (`t_<6hex>`) across one or more `gemini-auto` **Account Sandbox** instances (`MAX_WORKER_LEASES = 5` per sandbox) without requiring a host Git repository. All subcommands support `--json` (including CLI usage errors).

## When to Use

- **Use `gtask`:** General non-Git Task sessions, cross-account fan-out (`--auto` or `-a <name>`), attaching an existing canonical `https://gemini.google.com/app/<id>` chat record, managing the converged mission queue (`gtask mission`), or inspecting fleet state in one shot (`gtask snapshot --json`).
- **Use `gswarm` instead:** Multi-module code changes inside a host Git repository requiring worktree isolation, dependency waves, and local merge gates.

## Workflow

1. **One-shot observability & CLI discovery (always start here):**
   Prefer reading the static fleet snapshot file (atomically refreshed on every patrol tick) for read-only fleet/account/mission/task checks; fall back to `gtask snapshot --json` only when an immediate live probe is needed:
   ```bash
   devctl read_file ~/.local/share/gemini-auto/snapshot.json  # preferred read-only fleet/account/mission/task snapshot
   devctl -- gtask snapshot --json                            # live on-demand snapshot fallback
   devctl -- gtask capabilities --json                        # machine-readable command & flag manifest
   devctl -- gtask ls                                         # live lease-reconciled active sessions (--all includes RELEASED/HALTED)
   ```

2. **Spawn or attach asynchronously:**
   - Models (see `docs/models.md`): `helium`, `neon` (default), `carbon` (account-dependent). Pass `-f/--file <path>` (repeatable) to attach local files, `--prompt-file <path>` or `--stdin` for long prompts, and `--reuse` with `-t/--title` to continue an existing active session without creating duplicates.
   - Target precedence: `-a <name>` > `--auto` (least-loaded online `auth_state == OK` sandbox) > `default_account`.
   ```bash
   # Spawn new session (returns immediately with task_id, account, lease_id, chat_url)
   devctl -- gtask new --auto -m neon -t "Market scan" --idle 2h "Summarize Q4 trends"
   devctl -- gtask new --auto -m helium -t "Audit" --reuse --prompt-file /tmp/prompt.txt
   devctl -- gtask new -a pro01 -m helium -f /tmp/bundle.tar.gz "Inspect attachment..."

   # Attach an existing canonical chat record (URL or bare chat_id)
   devctl -- gtask attach -a pro01 https://gemini.google.com/app/<chat_id>
   ```

3. **Wait, read, and export in parallel:**
   ```bash
   devctl -- gtask wait <id1> <id2> --timeout 10m            # wait for all (--any returns on first completion)
   devctl -- gtask wait <id1> <id2> --timeout 10m --partial  # exit 0 with outcome=PARTIAL if some finished on timeout/halt
   devctl -- gtask read <id1>                                # bounded preview + status, turn_seq, approvals, anomalies
   devctl -- gtask read <id1> --full                         # full latest_response
   devctl -- gtask export <id1>                              # policy-safe host-side ghistory export (--include-thoughts, --force)
   ```

4. **Steer, switch model, or stop:**
   ```bash
   devctl -- gtask send <id1> -m carbon "Verify sources and tighten section 2"
   devctl -- gtask send <id1> --interrupt --prompt-file /tmp/steer.txt
   devctl -- gtask stop <id1>                                # halt current turn without releasing lease slot
   ```

5. **Handle `HALTED` anomalies (never bypass):**
   When `read` or `wait` reports `HALTED` (`AUTH_REQUIRED`, `CAPTCHA_HALT`, `CARD_BLOCKED` / `card_skipped`, or `TAB_CLOSED`), do not retry in a loop or bypass safety prompts. Surface the reported `halt_reason`, `chat_url`, and sandbox `vnc_port` to the user so they can resolve sign-in, CAPTCHA, or disabled confirmation cards manually via noVNC.

6. **Clean up and reclaim slots:**
   ```bash
   devctl -- gtask rm <id1>                     # release browser tab/slot, mark RELEASED (keeps chat_url in cloud history)
   devctl -- gtask prune                        # reclaim idle completed leases across all online sandboxes (--idle 90m)
   ```

7. **Mission backlog, DAG dispatch, patrol watchdog, and quota telemetry (`ADR-008` / `ADR-009` / `ADR-010`):**
   ```bash
   devctl -- gtask mission ls                   # list active/pending missions (--all includes archived DONE)
   devctl -- gtask mission done <ID> --notes "summary" [--verified]
   devctl -- gtask mission add --id <ID> --priority 20 --repo ~/repo --model helium --title "..." --objective-file /tmp/obj.txt
   devctl -- gtask mission compact              # archive DONE cards into missions_archive.jsonl
   devctl -- gtask quota --refresh              # per-sandbox 5h/weekly quota & cooldown status
   devctl -- gtask dispatch once                # single deterministic DAG kernel dispatch + 3-tier memory injection
   devctl -- gtask dispatch run                 # inotify event-driven dispatcher loop (<5s transition reaction)
   devctl -- gtask patrol --supervise           # lease/control reclamation, stall checks, DAG tick & stateless exception wake
   devctl -- gtask meta-audit --status          # inspect meta-audit state without spawning
   devctl -- gtask sync-skills status --json    # inspect skills-mirror & online sync targets
   devctl -- gtask sync-skills pack --sync-local # refresh devctl/gswarm/gtask from Git & build MIME-safe tarball
   devctl -- gtask sync-skills push --all-online --dry-run # preview lossless helium sync across running auth=OK sandboxes
   ```

## Gotchas

- **`devctl --` no-glob & atomic command rule:** Always invoke `gtask` via atomic `devctl -- gtask ...` calls without shell globs (`*`, `?`, `[...]`), `&&` chains, or raw 16-hex `ghistory` chat IDs in CLI args (use `gtask export <task_id>` instead so `(account, chat_id)` resolves host-side without triggering `POLICY_DECISION_DENY`).
- **Steer budget:** Each session defaults to `max_steers = 5`. Exceeding it returns `ERR_STEER_BUDGET_EXCEEDED` (exit `3`); pass `--max-steers N` at `new`/`attach` time when longer loops are expected.
- **Canonical URLs only:** `gtask attach` accepts `https://gemini.google.com/app/<id>` or bare `<id>` (`ADR-006`). `/u/N/app/...` and external domains are rejected with `ERR_INVALID_CHAT_URL`.
- **Re-attaching reclaimed sessions:** Completed leases stay open for follow-ups and auto-reclaim after `--idle` (default `2h`). Cloud history is preserved; re-attach anytime via `gtask attach <chat_url>`.

## Progressive Disclosure References

Read these bundled references via `get_skill_resources` only when needed:
- `references/control-plane.md` — Host runtime state file map (`missions.json`, `quota_state.json`, `playbooks.json`, `status.json`) and systemd timers.
- `references/topology-and-safety.md` — PB-11 multi-agent topology rules, three-tier memory discipline, and alternate-sandbox-only reload / WIP safety guardrails.
