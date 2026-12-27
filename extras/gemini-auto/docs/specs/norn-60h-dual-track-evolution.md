# Norn 60h (12x5h) Asymmetric Dual-Track Evolution Spec

- **Status:** Active (`E2` Soak in progress; anchored at `2026-12-28T01:15:00+08:00`, baseline commit `3e171ef`)
- **Execution Plan:** `docs/exec-plans/norn-dual-track-evolution/README.md`
- **Out-of-Tree Runtime Ledger:** `~/.local/share/gemini-auto/evolution/epoch_ledger.json`

## 1. Architectural Target: Asymmetric Dual-Track Control Plane

Isolate a minimal, immutable out-of-band watchdog (**Track B**, `<= 150` lines pure Python stdlib, zero LLM tokens) from Norn's self-modifying execution loop (**Track A**) so control-plane bugs cannot simultaneously disable the auditor that detects and recovers them:

| Layer | Owned Surface | Permitted Autonomous Actions | Hard Red Lines |
| :--- | :--- | :--- | :--- |
| **Track A (In-Band, 90%)** | `task/`, `extension/`, `app/`, `swarm/`, sibling repos, playbooks | Mission slicing, worktree coding, autonomous rebase/conflict & harness repair (`NORN-30`), stale CAPTCHA recovery (`NORN-32`), allowlisted auto-push & CI follow-up (`NORN-29`). | Never edit Guarded Harness files, Track B probe/evaluators, or bypass hooks (`--no-verify`). |
| **Track B (Frozen Watchdog, 10%)** | `ops/norn_oob_probe.py`, `norn-oob-watchdog.timer`, `lkg/norn-main` reverter (`<= 150` lines) | 0-token raw Git/process/age sampling, orphan lease GC, `> 30m` stalled Critic re-dispatch, quota-reset dormant sandbox wake, non-destructive `git revert` to `lkg/norn-main`. | **Zero AI mission self-modification** (human-authorized edits only); never mutate feature code or bypass active `/sorry` CAPTCHAs. |
| **Human (Intent Anchor)** | `PARKED_NEEDS_DECISION`, cross-boundary RFCs (`docs/specs/rfc-*.md`), product specs | Approve feature scope, requirement changes, core domain contracts, and trust-boundary changes. | Zero routing of technical operational noise (dirty worktrees, cherry-pick conflicts, file-length gates, quota rollover dormancy, stale CAPTCHAs). |

## 2. The 5-Hour Metabolic Epoch Invariant

Every structural control-plane change is paired with **1 to 2 full 5-hour zero-intervention observation windows** (`12 x 5h = 60h` total across `E1`–`E12`):

1. **Quota & Efficacy Closure:** A 5-hour window spans one full Gemini rolling quota reset cycle, dormant account rollover wake (`pro01`/`main`), `turns_5h` pacing calibration, and post-merge `EFFICACY_2H` evaluation.
2. **Soak Freeze Rule:** During any `SOAK` epoch (`E2`, `E3`, `E5`, `E7`, `E9`, `E12`), push zero manual or structural control-plane patches to `extras/gemini-auto/{app,extension,swarm,history,task}`. If human rescue is required, mark the epoch failed, fix root cause, and restart a full 5-hour soak window.
3. **Gate-Locked Ticket Materialization:** Future `BUILD` tickets (`01`–`05` under `docs/exec-plans/norn-dual-track-evolution/tickets/`) stay locked on disk and out of `missions.json` until `evaluate_epoch.py` records a `GO` verdict for the preceding `SOAK` epoch.

## 3. Quantitative Promotion Rubric (`GO` / `HOLD` / `ROLLBACK`)

At the end of every 5h window, `~/.local/share/gemini-auto/evolution/evaluate_epoch.py` evaluates raw host state:

- **`GO` (Promote & Unlock Next Epoch):** Zero manual rescue, trunk `ops/verify-harness.sh` exit code `0`, probe false-positive rate `0%` (from `E5` onward), epoch-specific threshold satisfied, and `>= 3` missions completed end-to-end (`PENDING -> VERIFY_PENDING -> DONE`) when backlog demand exists.
- **`HOLD` (Extend Current Window +5h):** Zero deadlocks or regressions, but insufficient mission throughput sample (empty backlog) or transient non-fatal DOM jitter. Keep current Track B privilege level unchanged for one additional 5h cycle.
- **`ROLLBACK` (Demote Watchdog & Re-Soak):** Track B lock contention, duplicate wake storm, or false revert detected. Demote `norn-oob-watchdog` immediately to `E4` read-only shadow mode, add regression coverage, and re-run `E5`.

## 4. Three-Step Non-Destructive LKG Recovery Protocol (`E10+`)

1. **Step 01 — Live-Proven `lkg/norn-main` Tagging:** Advance floating tag `lkg/norn-main` to `sandbox-devd` `main` `HEAD` only after `verify-harness.sh` exits `0` **and** at least 1 subsequent mission dispatches, passes L2 Critic, and archives `DONE` within 30 minutes without deadlock alerts.
2. **Step 02 — 10-Minute Surgical Out-of-Band Repair:** When trunk `verify-harness.sh` turns red or runnable missions make zero state transitions for `45` minutes, acquire `flock` to pause regular merges and spawn 1 out-of-band `neon` repair lease carrying raw probe diagnostics with a hard 10-minute wall-clock cap.
3. **Step 03 — Non-Destructive Auto-Revert:** If trunk gates and dispatch progress are not green after 10 minutes, create a forward `git revert` commit restoring `lkg/norn-main` tree state (never `git reset --hard`), preserve the offending worktree branch intact, and requeue the offending mission to `PENDING` with attached failure diagnostics.

## 5. Steady-State Post-E12 Cadence

After `E12` seals Track B and records `ADR-011`, Track A continues autonomous evolution on 5h quota cycles while Track B runs silently at 0 tokens; every 6 epochs (`30h`), L3 emits a net-efficacy ledger pruning rules that fail to reduce error rate or demand-idle ratio.

## 6. Three-Layer Persistence & Hosting Topology

- **Layer 1 (Git Static SSOT):** This spec (`docs/specs/norn-60h-dual-track-evolution.md`) + `ticket_compiler`-compatible phased tickets (`docs/exec-plans/norn-dual-track-evolution/`).
- **Layer 2 (Out-of-Tree Runtime State):** `~/.local/share/gemini-auto/evolution/{epoch_ledger.json,soak_checkpoints.jsonl,evaluate_epoch.py,norn-5h-evolution-plan.html}` — updates every 5h without dirtying `sandbox-devd` working tree.
- **Layer 3 (Out-of-Band 5h Gate Driver):** Independent 5h scheduled check invoking `evaluate_epoch.py --advance --enqueue` at epoch boundaries (`01:15 / 06:15 / 11:15 / 16:15 / 21:15 CST`) so gate evaluation survives even a total Track A stall.

## 7. Prior Art & Design Grounding

1. Darwin Gödel Machine (`arXiv:2505.22954`, Sakana AI 2025) — immutable outer harness guarding against objective/marker tampering.
2. SICA (`arXiv:2504.15228`, 2025) — unified meta/coding agent paired with outer wall-clock overseer and utility-archive rollback.
3. ADAS (`arXiv:2408.08435`, ICLR 2025) & Safeguard Review — strict separation of mutable agent search space from frozen evaluation evidence.
