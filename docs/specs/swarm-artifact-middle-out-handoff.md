# Swarm Artifact Offloading & Line-Boundary Middle-Out Handoff

## 1. Problem & Release Scope

- **Problem Statement:** When a **Swarm Run** returns verification failures or missing worker reports to the **Hub Session**, naive character-level tail truncation (`raw[-1200:]`) drops the first compiler/assertion root cause near the top of the log, splits lines mid-token, and leaves `latest_response` without a persistent artifact handle on disk.
- **Solution & Release Boundary:** Replace character-tail truncation in `gswarm` with **Artifact Offloading + Line-Boundary Middle-Out Previews**:
  1. Keep `VERIFIED`, `QUEUED`, `RUNNING`, and `CANCELED` task summaries strictly slim (the 8 core worker report fields only; `.swarm/result.json` `summary` is never truncated).
  2. Persist full untruncated verification logs (`<Task Worktree>/.swarm/verify.log`, `<Integration Worktree>/.swarm-integrate-verify.log`) and diagnostic worker responses (`<Task Worktree>/.swarm/last_response.txt`) on disk.
  3. On `NEEDS_REPAIR`, `HALTED`, or `VERIFY_FAILED`, return artifact file paths (`verify_log`, `response_log`, `verify_lines`) alongside line-boundary **Middle-Out** previews (preserving head lines + tail lines with an explicit omitted-line marker, plus single-line middle-out capping for unformatted one-line dumps).

## 2. Explicit Non-Goals (Out of Scope)

- DO NOT: Introduce LLM-based log summarization inside `gswarm` or add external dependencies (preserves `ADR-001` zero-deps standard library constraint).
- DO NOT: Change the **Worker Lease** Unix socket RPC contract (`/v1/leases`, `/v1/health`, `/v1/wake`), `SessionPool` tab scheduling, or `.swarm/result.json` schema.
- DO NOT: Truncate or rewrite the worker's `.swarm/result.json` `summary` field.

## 3. User Stories

1. As a **Hub Session** coordinating a **Swarm Run**, I want `VERIFIED` tasks to return only the worker's structured final report (`summary`, `commit_sha`, `branch`, `chat_url`), so that my context window is never polluted by green test output.
2. As a **Hub Session** diagnosing a `NEEDS_REPAIR` **Task Worktree** or failed **Integration Worktree** check, I want the returned preview to preserve both the first error lines at the head and the exit summary at the tail without breaking lines, plus the exact artifact path on disk, so that I can either steer immediately or inspect the full log with `rg`/`sed`.

## 4. Architecture & Contract Decisions

- **Owning Slice & Reused Modules:** `extras/gemini-auto/swarm/` (`preflight.py`, `orchestrator.py`, `integrate.py`) and CLI entrypoint `extras/gemini-auto/gswarm`. Zero changes to `app/` or `extension/`.
- **Public Interfaces & Schema Contracts:**
  - `middle_out_lines(text: str, head_lines: int, tail_lines: int, log_path: str = "") -> str` in `swarm/preflight.py`:
    - Normalizes `\r\n` to `\n` and splits on line boundaries.
    - Caps any individual line exceeding `400` characters via character-level middle-out (`line[:200] + " ...[omitted N chars]... " + line[-200:]`) so single-line dumps cannot bypass line budgets.
    - If `len(lines) <= head_lines + tail_lines`, returns all lines joined by `\n`.
    - Otherwise returns `head_lines` + `\n... [omitted {omitted} lines ({total} total); inspect {log_path}] ...\n` + `tail_lines`.
  - Default budgets:
    - Task `verify_output` & integration `verify_output`: `head_lines=20`, `tail_lines=25`.
    - Diagnostic `latest_response`: `head_lines=10`, `tail_lines=15`.
  - Artifact persistence:
    - Task verify stdout+stderr -> `<Task Worktree>/.swarm/verify.log` (manifest stores `verify_log`, `verify_lines`, and Middle-Out `verify_output`).
    - Diagnostic worker response (when task transitions to `NEEDS_REPAIR` or `HALTED` and `latest_response` is non-empty) -> `<Task Worktree>/.swarm/last_response.txt` (manifest stores `response_log`).
    - Integration verify failure -> `<Integration Worktree>/.swarm-integrate-verify.log` (response includes `verify_log`, `verify_lines`, and Middle-Out `verify_output`).
  - Summary projection (`format_task_summary`):
    - Non-diagnostic states (`VERIFIED`, `QUEUED`, `RUNNING`, `CANCELED`): strictly `{task_id, title, status, difficulty, branch, commit_sha, summary, chat_url}`.
    - Diagnostic states (`NEEDS_REPAIR`, `HALTED`): base 8 fields + `{worktree, verify_output, latest_response}` + optional `{verify_log, verify_lines, response_log}` when present.
- **Non-Functional Budgets:** Pure Python stdlib (`O(n)` line pass), strict adherence to `ops/harnesscheck.py` (cyclomatic/cognitive <= 15, nesting <= 4, params <= 5, file lines <= 500).

## 5. Exhaustive State & Error Catalog

| State / Error Case | Trigger Condition | Exact System & Caller-Visible Behavior |
| :--- | :--- | :--- |
| `VERIFIED` (short or noisy verify log) | Worker wrote valid `.swarm/result.json` (`status=done`) and `verify_cmd` exited `0` | Full output written to `.swarm/verify.log`; CLI summary returns only the 8 core report fields (no `verify_output`, `latest_response`, `worktree`, or log paths). |
| `NEEDS_REPAIR` (verify failure, multi-line >45 lines) | `verify_cmd` exits non-zero with >45 lines of output | Full output written to `.swarm/verify.log`; summary includes `worktree`, `verify_log`, `verify_lines`, and 20-head + 25-tail Middle-Out `verify_output` with exact omitted line count. |
| `NEEDS_REPAIR` (verify failure, 1-line huge dump) | `verify_cmd` exits non-zero with a single >400-char line | Full output written to `.swarm/verify.log`; single line is middle-out capped at 200 head + 200 tail chars with omitted char count. |
| `NEEDS_REPAIR` (missing or invalid `result.json`) | Worker turn completes without valid `.swarm/result.json` | Full `latest_response` written to `.swarm/last_response.txt`; summary includes `response_log` and 10-head + 15-tail Middle-Out `latest_response`; `verify_log` omitted when no verify ran. |
| `HALTED` | Supervisor returns `503` / `AUTH_REQUIRED` / `CAPTCHA_HALT` | Task enters `HALTED`; CLI exits `1` and includes diagnostic fields (and `response_log` if a response exists). |
| `VERIFY_FAILED` (integration) | `gswarm integrate` or `finalize` `verify_cmd` exits non-zero | Full output written to `<Integration Worktree>/.swarm-integrate-verify.log`; CLI exits `1` with `verify_log`, `verify_lines`, and 20-head + 25-tail Middle-Out `verify_output`. |
| `QUEUED` / `CANCELED` | Unstarted dependency or canceled task | Summary returns only the 8 core fields; zero diagnostic noise. |

## 6. Machine-Testable Acceptance Criteria (EARS)

- **AC-1 (Slim Verified Report):** WHEN a task transitions to `VERIFIED` WHILE its `verify_cmd` produces multi-kilobyte output THE SYSTEM SHALL persist the full output to `.swarm/verify.log` and return only the 8 core report fields in `gswarm` CLI JSON output.
- **AC-2 (Line-Boundary Middle-Out on Multi-Line Failure):** WHEN a task's `verify_cmd` fails with more than 45 lines of output THE SYSTEM SHALL return both the first 20 lines and the last 25 lines intact in `verify_output`, include an explicit `omitted N lines` marker referencing `verify_log`, report `verify_lines`, and preserve all lines verbatim in `.swarm/verify.log`.
- **AC-3 (Single-Line Dump Protection):** WHEN a failing verification or response contains a single line exceeding 400 characters THE SYSTEM SHALL cap that line via head+tail character middle-out in the CLI summary while preserving the full raw line on disk.
- **AC-4 (Response Artifact Offloading):** WHEN a task enters `NEEDS_REPAIR` with a non-empty `latest_response` THE SYSTEM SHALL write the full response to `.swarm/last_response.txt`, expose `response_log` in the summary, and format `latest_response` with 10-head + 15-tail Middle-Out.
- **AC-5 (Integration Verify Failure Parity):** WHEN `gswarm integrate` fails its `verify_cmd` with >45 lines of output THE SYSTEM SHALL persist the full log to `<Integration Worktree>/.swarm-integrate-verify.log` and return `verify_log`, `verify_lines`, and 20-head + 25-tail Middle-Out `verify_output`.

## 7. Testing Decisions & Seams

- **Confirmed Public Seams:** `gswarm` CLI subprocess boundary (`launch --plan -`, `run`, `steer`, `integrate`, `finalize`, `cancel`) against real temporary Git repositories and `FakeSupervisorSocket` (`extras/gemini-auto/tests/test_gswarm_git.py`).
- **Behavioral Test Focus:** Assert externally visible CLI JSON schemas, exact head/tail line preservation, omitted-line counts, single-line overflow capping, and on-disk artifact completeness (`.swarm/verify.log`, `.swarm/last_response.txt`, `.swarm-integrate-verify.log`) without mocking internal helper functions.
- **Prior Art:** `extras/gemini-auto/tests/test_gswarm_git.py` and `extras/gemini-auto/ops/harnesscheck.py`.
