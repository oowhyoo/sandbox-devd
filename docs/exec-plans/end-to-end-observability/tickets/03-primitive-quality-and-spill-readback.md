# 03: Primitive Quality Signals & Unique-Command Spill Readback

**What to build:** Capture structured primitive quality **Call Context** from `edit_file`, `write_file`, `read_file`, and `run` into `audit.jsonl`—including `edit_file` **Match Tier** (`1..4`), unified `file_err`, `read_file` pagination stats, stable `spill_id` linking `run` spills to `read_file` **Spill Readback**, and `run` `term_reason`/`exit_sig`—and render the `spill_readback` and `edit_quality` decision metrics in `devd audit` (`[observability]` text + `--json`).

**Blocked by:** 01: Audit Event Schema, req_id Correlation & Metric Isolation

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `internal/patch` exposes structured metadata (never file contents) to `audit.Recorder`: `match_tier` (`1..4`) and closed `file_err` (`none | parse | conflict | match | forbidden | io | invalid`) for `edit_file`; `file_err` for `write_file`; `read_lines`, `read_bytes`, `slice_truncated`, `continue_mode` (`none | next_line | next_offset`), `spill_readback`, and `spill_id` for `read_file`.
- [ ] `internal/runner` emits a stable short `spill_id` alongside `truncated` / `spill_bytes`, plus `term_reason` (`exit | timeout | canceled | signal`) and `exit_sig` (POSIX signal number when `term_reason == "signal"`).
- [ ] When a spilled `run` (`spill_id=S`) is read back `K >= 1` times via `read_file`, `devd audit` computes default `spill_readback` rate as `unique_spilled_ids_read_back / total_spilled_runs` (`0%`–`100%`, with `n=...`), and exposes raw `spill_readback_calls=K` in `--json`.
- [ ] `devd audit` `[observability]` renders `edit_quality` (Tier 1–4 counts and `file_err` distribution with `n=...`) and `--json` includes `read_file` pagination and `run` `term_reason`/`exit_sig` breakdowns.
- [ ] `go test -race ./internal/patch/... ./internal/runner/... ./internal/audit/... ./tests/e2e/...` and `go test ./ops/harnesscheck` pass.
