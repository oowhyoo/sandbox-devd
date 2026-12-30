# RFC: Reactive Meta-Audit Deduplication & Audit-Output Dirty-Tree Isolation

- **Status**: Historical Record / Superseded (originally Proposed; references retired path `skill/gtask/references/control-plane.md`, replaced under `skill/norn/`)
- **Author**: L3 Batch Trajectory Miner & System Auditor (Run #19)
- **Date**: 2026-12-27

## Problem Statement

Two tightly coupled feedback bugs surfaced during Run #18 -> Run #19:

1. **Reactive Meta-Audit Storm on Unchanged Blockers**: `meta_audit_state.json` sets `reactive_cooldown_sec=900` (15m) with no blocker fingerprinting. Both Run #18 (`02:49 CST`) and Run #19 (`03:01 CST`) fired on the identical `supervised_all_missions_repo_blocked` condition (`19/24` runs consumed). At 5 remaining runs, an unresolved dirty tree exhausts `max_runs=24` in ~60–75 minutes while burning ~37% 5h quota (`5 × 7.4%` avg `helium` cost) for zero mission progress.
2. **Self-Inflicted `repo_dirty_working_tree`**: The audit prompt instructs auditors to append findings to `extras/gemini-auto/docs/meta-system-audit.md` and write RFCs to `docs/specs/` inside the live root checkout (`~/projects/sandbox-devd`). Run #18 thereby grew the dirty tree from `2` files to `3` tracked modified + `1` untracked file, reinforcing the exact `repo_dirty` block keeping `VNEXT-09..14` stalled.

## Proposed Architecture

1. **Blocker-Fingerprinted Reactive Backoff (`task/meta_audit.py`)**:
   - Compute `blocker_fingerprint = sha256(trigger, sorted(blocked_mission_ids), sorted(dirty_files), sorted(unhealthy_accounts))[:12]`.
   - Persist `last_reactive_fingerprint` and `reactive_repeat_count` in `meta_audit_state.json`.
   - Apply exponential cooldown on identical fingerprints (`900s -> 3600s -> 14400s`, capped at `21600s`), resetting immediately when the fingerprint changes (new blocker, new failed account, or cleared dirty tree).
2. **Out-of-Tree Runtime Audit Staging (`task/meta_audit.py`, `task/patrol.py`)**:
   - Direct automated L3 runs to write append-only logs and draft RFCs under `~/.local/share/gemini-auto/audits/` (`meta-system-audit.md` + `rfcs/`), OR into a dedicated git worktree/branch (`audit/meta-system`).
   - Keep `extras/gemini-auto/docs/meta-system-audit.md` updated only via intentional commit/promotion so autonomous auditors never mutate the root checkout and trip `repo_dirty_working_tree`.
3. **Systemd Timer Hygiene (`ops/systemd/`, `skill/gtask/references/control-plane.md`)**:
   - Reconcile `references/control-plane.md` with the actual active timer set (`gtask-patrol.timer` only today, or `gtask-patrol.timer` + `gtask-dispatcher.service` after `VNEXT-13`). Archive or remove disabled `gtask-dispatcher.timer` / `gtask-meta-observer.timer` unit files.

## Verification Plan (Post-Approval)

- Unit tests verifying: identical blocker fingerprint backs off `900s -> 3600s -> 14400s`; changed fingerprint resets cooldown to `900s`; automated audit writes never modify `git status` of `~/projects/sandbox-devd`.
- Full `unittest` suite + `tests.test_harness_gates` PASS.
