# RFC: Sandbox `devctl` Auth-Tainted Circuit Breaker & Zero-Hit Verification Gate

- **Status**: Draft — Pending Human Approval (Run #18 L3 Batch Trajectory Miner)
- **Date**: 2026-12-27
- **Trigger**: `VNEXT-09..12` silently burned ~7% of `pro` 5h quota (`11% -> 18%`, 4 consecutive `neon` dispatches) with **0 commits** and **0 `devd` calls** due to `HTTP 401: ERR_UNAUTHORIZED (static token mismatch)`.

## Problem Statement

When a worker sandbox holds a stale `~/.config/devctl/config.json` token after host `devd` token rotation:
1. Every `devctl` call fails with `HTTP 401` (`ERR_UNAUTHORIZED`).
2. The worker reports the blocker in natural language and stops at `TURN_COMPLETED` — which `gtask` treats as a normal turn completion rather than an infrastructure halt.
3. The dispatcher keeps selecting the same broken sandbox for subsequent `PENDING` missions (`VNEXT-09` -> `VNEXT-10` -> `VNEXT-11` -> `VNEXT-12`), compounding wasted `neon` quota (`avg 23.55%` per mission).

## Proposed Architecture

### 1. `DEVCTL_AUTH_TAINTED` Anomaly Classification (`task/anomalies.py`, `task/patrol.py`)
- Classify worker reply tails containing `ERR_UNAUTHORIZED` / `static token mismatch` / `HTTP 401` alongside `devctl` as **`DEVCTL_AUTH_TAINTED`** (distinct from `AUTH_REQUIRED`, which refers to Google Web login).
- On detection:
  - Mark the affected account sandbox with a temporary `devctl_auth_cooldown` (do not route new `worker`/`critic` missions to it until cleared by a human refresh or passing probe).
  - Emit a clear `patrol_status.json` `health_anomaly` (`kind: "devctl_auth_mismatch"`, `account`, `vnc_port`, `chat_url`).
  - Recycle the tainted lease (`safe_reclaim_terminal_mission_task`) and return the mission to `PENDING` without incrementing retry exhaustion against the mission itself.

### 2. Zero-`devd`-Call Post-Turn Verification (`task/reclamation.py` / `task/dispatcher.py`)
- Before marking a code mission `VERIFY_PENDING` or accepting a `TURN_COMPLETED` turn, verify in `~/.local/share/devd/audit.jsonl` (excluding `record_kind == "client_timing"`) whether `sid == chat_id` recorded at least 1 host call.
- If `devd_calls == 0` on a code mission with `worktree` commits == 0, automatically route to `gtask export` / anomaly check rather than assuming progress or re-queuing blindly onto the same sandbox.

### 3. Single-Account `history.lock` Awareness (`gtask export`)
- Document/serialize batch `gtask export` invocations per account (or add a small retry/backoff on `ERR_HISTORY_LOCKED`) so L3 audits do not fail when exporting multiple recent sessions from the same sandbox.

## Non-Goals & Guardrails
- Never auto-rotate, print, or copy `~/.config/devd/config.json` tokens inside agent prompts or `AGENTS.md`.
- Never auto-restart containers or bypass `devd` authentication; human refreshes `devctl-bundle.tar.gz` out-of-band.
- Zero permanent `SKILL.md` / `AGENTS.md` instruction bloat.
