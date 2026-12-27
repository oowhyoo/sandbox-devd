# PR Review Rules — `gemini-auto` & Norn

Mechanical gates (line caps, AST complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global`, banned text/pixel regexes, banned `chrome.runtime.reload(` / `Runtime.evaluate`, extension manifest version bump, and `AGENTS.md` budget) are enforced deterministically by `./ops/harnesscheck.py` and `tests/test_harness_gates.py`. Reviewers enforce the judgement rules below:

## Block On (High-Severity Failures)

- **Priority-ordered DOM fallback selectors:** Reject comma-merged multi-tier selectors in `querySelector('specific, generic')` (DOM tree order lets an earlier generic toolbar button shadow a later specific control). Require short-circuit chains: `document.querySelector(TIER_1_SEL) || document.querySelector(TIER_2_SEL)`.
- **Multi-frame state-machine regression tests:** In `tests/*_harness.js` (repeated soft-syncs, reconnect loops, lease turn settlement), require driving every intermediate transient frame inside each cycle (e.g., `chatUrl -> /app -> chatUrl`) and sharing virtual clock / `chrome.tabs` fakes via `tests/sw_vm_common.js`.
- **Control-plane & login safety:** Reject any interaction with `accounts.google.com` login forms or `/sorry` CAPTCHAs, any bypass of `AUTH_REQUIRED`/`CAPTCHA_HALT`/`CARD_BLOCKED` halts, non-atomic writes to `<GAUTO_ROOT>/*.json` state files (require `flock` + `tmp` + `os.replace`), or runtime writes that dirty Git-tracked docs instead of `~/.local/share/gemini-auto/reports/` or `audits/`.
- **Parent-repo guardrail respect:** Reject unauthorized edits to parent-repository anti-tamper guardrail files (`../../ops/verify-harness.sh`, `../../ops/harnesscheck/`, `../../ops/hooks/`) or `--no-verify` bypasses.

## Review Focus

- Cite exact `file:line` and concrete failure mechanism for every finding.
- Focus on DOM structural resilience, Service Worker queue invariants, DAG/quota/schedule determinism, and isolated worktree safety rather than style rules already owned by `./ops/harnesscheck.py`.
