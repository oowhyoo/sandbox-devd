# Execution Plan: Norn 60h (12x5h) Dual-Track Evolution

- **Spec:** `docs/specs/norn-60h-dual-track-evolution.md`
- **Runtime State & Gate Evaluator:** `~/.local/share/gemini-auto/evolution/epoch_ledger.json` & `evaluate_epoch.py`
- **Visual Roadmap Archive:** `~/.local/share/gemini-auto/evolution/norn-5h-evolution-plan.html`

## 1. Dynamic Duration-Driven Epoch Schedule (`E1`–`E12`)

Anchor `T0 = 2026-12-28 01:15 CST` (`E1` bootstrap commit `3e171ef`). All `LOCKED` epochs store relative `duration_hours: 5` instead of hardcoded wall-clock timestamps:

- **`SOAK` epochs:** `window_start = now` and `window_end = now + 5h` are stamped dynamically upon entering the epoch. A `HOLD` verdict extends `window_end = now + 5h` without eating into downstream `SOAK` windows.
- **`BUILD` epochs:** Advance immediately into the next `SOAK` epoch (`window_start = now`, `window_end = now + 5h`) as soon as the epoch's `NORN-EVO-*` mission reaches `DONE` with green `harnesscheck` (no forced idle wait).

| Epoch | Duration / Trigger | Type | Ticket / Focus | Promotion Gate (`GO` Criteria) |
| :--- | :--- | :--- | :--- | :--- |
| `E1` | `PASSED` (`01:15 CST`) | `BUILD` | Bootstrap `NORN-30` (`3e171ef`), `4.0.25`, `NORN-31/32`, requeue 6 stuck `NEEDS_MERGE` cards | **PASSED** (`verify-harness.sh == 0`, `pro01` woken) |
| `E2` | `5h` (`01:15–06:15`) | `SOAK #1` | Zero intervention; observe autonomous resolution of 6 target `NEEDS_MERGE` cards | In-scope `NEEDS_MERGE <= 1`; zero `VERIFY_PENDING > 30m`; `done_delta >= 3` |
| `E3` | Dynamic `5h` after `E2` | `SOAK #2` | Cross 5h quota rollover wake, dirty-tree split commit & stale CAPTCHA auto-heal | New technical `needs_human_action == 0` for 5h; `devd` error rate `< 2%` |
| `E4` | Until `NORN-EVO-01` `DONE` | `BUILD` | [`tickets/01-e4-readonly-oob-shadow-probe.md`](tickets/01-e4-readonly-oob-shadow-probe.md) | Probe `< 3s`, 0 tokens, registered in Guarded Files, tests green |
| `E5` | Dynamic `5h` after `E4` | `SOAK #3` | 20 consecutive 15m shadow samples comparing raw facts vs `patrol_status.json` | Probe crashes `== 0`; false-positive rate calibrated to `0%` |
| `E6` | Until `NORN-EVO-02` `DONE` | `BUILD` | [`tickets/02-e6-anti-tamper-lock-and-direct-l3-wake.md`](tickets/02-e6-anti-tamper-lock-and-direct-l3-wake.md) | Evaluator SHA-256 lock tested; synthetic drift triggers 1 File-Spool wake |
| `E7` | Dynamic `5h` after `E6` | `SOAK #4` | Verify state-fingerprint deduplication & zero lease contention with Track A | Duplicate wake count `== 0` over 5h; healthy concurrency maintained |
| `E8` | Until `NORN-EVO-03` `DONE` | `BUILD` | [`tickets/03-e8-flock-state-lock-breaker.md`](tickets/03-e8-flock-state-lock-breaker.md) | Idempotent `flock` zombie-lease/Critic/dormant-wake breaker (`<= 3` retries) |
| `E9` | Dynamic `5h` after `E8` | `SOAK #5` | Soak `flock` state breaker alongside 2m `gtask-patrol.timer` | Ledger JSON corruption/lock errors `== 0`; single-point stalls heal `< 15m` |
| `E10` | Until `NORN-EVO-04` `DONE` | `BUILD` | [`tickets/04-e10-lkg-tag-and-surgical-auto-revert.md`](tickets/04-e10-lkg-tag-and-surgical-auto-revert.md) | `lkg/norn-main` promotion + 10m surgical repair + `git revert` pass clone tests |
| `E11` | Until `NORN-EVO-05` `DONE` | `BUILD` | [`tickets/05-e11-fault-injection-and-track-b-freeze-adr.md`](tickets/05-e11-fault-injection-and-track-b-freeze-adr.md) | 2 injected faults (stalled Critic + red gate) auto-heal `< 15m` + `ADR-011` |
| `E12` | Dynamic `5h` after `E11` | `SOAK #6` | Final 5h zero-intervention seal soak -> freeze Track B into steady-state watch | All steady-state SLOs green for 5h (`0` tech escalations, `<= 15m` heal) |

## 2. Gate Evaluation & Unlock Commands

Run read-only status inspection at any point (safe during `SOAK` windows; mutates zero repo files):

```bash
python3 ~/.local/share/gemini-auto/evolution/evaluate_epoch.py --json
```

Evaluate a completed boundary (or finished `BUILD` card), append empirical metrics to `soak_checkpoints.jsonl`, advance `epoch_ledger.json` dynamically (`window_start = now`, `window_end = now + 5h`) on `GO` (or extend `now + 5h` on `HOLD`), and enqueue the newly unlocked `BUILD` ticket via File-Spool:

```bash
python3 ~/.local/share/gemini-auto/evolution/evaluate_epoch.py --advance --enqueue --json
```
