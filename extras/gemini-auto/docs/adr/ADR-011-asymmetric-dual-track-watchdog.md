---
id: ADR-011
applies_to: ["ops/norn_oob_probe.py", "ops/immutable_evaluators.sha256", "ops/harnesscheck.py", "ops/systemd/norn-oob-watchdog.service", "ops/systemd/norn-oob-watchdog.timer", "task/repo_guard.py", "task/integrator.py", "task/merge_queue.py"]
status: accepted
---

# Asymmetric Dual-Track Watchdog & Track B Freeze

An autonomous control plane that modifies its own code (`Track A`) cannot safely rely solely on its own in-band loop to detect and recover from control-plane regressions: a broken dispatcher, wedged Critic lock, or red trunk commit can simultaneously disable the in-band auditor meant to diagnose it.

To eliminate single-plane failure modes without introducing token burn or runaway self-modification, Norn enforces an **Asymmetric Dual-Track** architecture separating the mutable in-band control plane (**Track A**) from a minimal, frozen out-of-band watchdog (**Track B**), sealed across the E1–E12 evolution cycle.

## Architectural Boundary

| Layer | Owned Surface | Permitted Autonomous Actions | Hard Red Lines |
| :--- | :--- | :--- | :--- |
| **Track A (In-Band, 90%)** | `task/`, `extension/`, `app/`, `swarm/`, `history/`, sibling repos, playbooks | Mission slicing, worktree coding, autonomous merge queue, rebase/conflict & harness repair, stale CAPTCHA recovery, allowlisted auto-push. | Never edit Guarded Harness files, Track B probe/evaluators, or bypass hooks (`--no-verify`). |
| **Track B (Frozen Watchdog, 10%)** | `ops/norn_oob_probe.py`, `ops/systemd/norn-oob-watchdog.{service,timer}`, `ops/immutable_evaluators.sha256`, `lkg/norn-main` reverter | 0-token raw Git/Docker/state sampling, bounded `flock` orphan-lease GC, `> 30m` stalled Critic reset, dormant 5h quota-reset sandbox start, single-shot L3 `meta-audit` wake, non-destructive `git revert` to `lkg/norn-main`. | **Zero AI mission self-modification** (human-authorized edits only); never mutate feature code or bypass active `/sorry` CAPTCHAs. |
| **Human (Intent Anchor)** | `PARKED_NEEDS_DECISION`, cross-boundary RFCs, product specs, `ALLOW_HARNESS_CONFIG_EDIT=1` overrides | Approve feature scope, requirement changes, core domain contracts, and explicit Track B / evaluator hash updates. | Zero routing of technical operational noise (dirty worktrees, dead-Critic locks, quota rollover dormancy, red-gate auto-reverts). |

## Rules

- MUST: Keep `ops/norn_oob_probe.py` at **`<= 150` lines** (`MAX_OOB_PROBE_LINES = 150`), `<= 20,000` bytes (`<= 5,000` tokens), pure Python stdlib with **zero LLM tokens**, and zero imports from Track A packages (`task`, `app`, `swarm`, `history`), enforced by `ops/harnesscheck.py` (`check_oob_probe`, `verify_oob_probe_content`).
- MUST: Seal Track B and efficacy evaluators in **`ops/immutable_evaluators.sha256`** covering `ops/norn_oob_probe.py` and `task/meta_efficacy.py`. Both files and the manifest MUST remain listed in `ops/harnesscheck.py` (`GUARDED_FILES`) and `task/repo_guard.py` (`GUARDRAIL_CONFIGS`). Any digest mismatch MUST fail `ops/harnesscheck.py` and `ops/verify-harness.sh`; updating hashes via `python3 ops/harnesscheck.py --update-evaluator-hashes` requires explicit human authorization (`ALLOW_HARNESS_CONFIG_EDIT=1`).
- MUST: Perform all Track B state mutations (`tasks.json`, `missions.json`, `meta_audit_state.json`, `oob_watchdog_state.json`, `oob_watchdog.jsonl`) under non-blocking `fcntl.flock` with a bounded `<= 5s` timeout, atomic temp-file + `fsync` + `os.replace`, fail-closed handling on lock timeout or corrupt JSON, and a hard retry cap of `3` attempts per episode.
- MUST: Enforce the 3-step **`lkg/norn-main` non-destructive revert protocol** on `main`:
  1. **Live-Proven Promotion:** Advance floating tag `lkg/norn-main` to `main` `HEAD` only when on clean `main`, trunk `ops/verify-harness.sh` + `ops/harnesscheck.py` exit `0`, zero deadlock alerts exist, and `>= 1` non-self post-commit mission reaches `DONE` within `30m`.
  2. **10-Minute Surgical Repair & Freeze:** On red trunk harness (`harness_rc != 0`) or `>= 45m` runnable-mission stall, set `integration_freeze: true` in `oob_watchdog_state.json` (honored by `task/integrator.py` and `task/merge_queue.py`) and dispatch at most 1 out-of-band `neon` surgical repair lease via File-Spool with raw diagnostics and a `600s` (10m) deadline.
  3. **Non-Destructive Forward Revert & Attribution:** If trunk is still red or stalled after `600s`, execute a forward `git revert --no-edit` restoring `lkg/norn-main` tree state (never `git reset --hard`), preserve all `mission/*` worktrees and branch refs intact, release `integration_freeze`, attribute the offending mission via `integrated_sha` or commit log, and requeue it to `PENDING` with `oob_auto_revert` evidence in `repair_context` without human escalation.
- MUST: Validate `< 15m` autonomous recovery for both `> 30m` dead-Critic `VERIFY_PENDING` stalls and red-gate trunk commits in isolated clone/state fixtures (`tests/test_e11_fault_injection_drills.py`).
- MUST NOT: Allow autonomous Track A missions to modify `ops/norn_oob_probe.py`, `ops/immutable_evaluators.sha256`, or `ops/harnesscheck.py`, or rewrite `main` history with destructive git commands (`git reset --hard`, `git push --force`).

## Verify

```bash
python3 ops/harnesscheck.py
python3 -m unittest tests.test_oob_probe tests.test_e11_fault_injection_drills -v
./ops/verify-harness.sh
```
