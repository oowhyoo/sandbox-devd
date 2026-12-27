# Coding Standards — `gemini-auto` (Review Judgement Rules)

Mechanical rules (line caps, AST complexity, zero `global`, banned text/pixel regexes, banned `chrome.runtime.reload(` and `Runtime.evaluate`, and `SKILL.md` changelog/size gates) are enforced deterministically by `./ops/harnesscheck.py`. Reviewers enforce the judgement calls below:

## 1. Priority-Ordered DOM Fallback Selectors

- **Never merge multi-tier fallback selectors with commas in a single `querySelector('specific, generic')`.** `Document.prototype.querySelector` returns the first match in **DOM tree order**, not selector-list order—so an outer container or earlier toolbar button (such as a Search icon) silently wins over a later specific control.
- Express priority fallbacks as short-circuit chains: `document.querySelector(TIER_1_SEL) || document.querySelector(TIER_2_SEL)`.

## 2. Multi-Frame State-Machine Regression Tests

- When testing multi-cycle state machines in `tests/*_harness.js` (such as repeated soft-syncs, reconnect loops, or lease turn settlement), **drive every intermediate transient frame inside each cycle** (for example, `chatUrl -> /app -> chatUrl` during SPA soft-sync) rather than jumping directly between steady states.
- Share virtual clock and `chrome.tabs` boundary fakes via `tests/sw_vm_common.js` rather than duplicating harness boilerplate across test suites.

## 3. Parent-Repo Guardrail Respect

- Never edit parent-repository anti-tamper guardrail files (`../../ops/verify-harness.sh`, `../../ops/harnesscheck/main.go`) without explicit human checkpoint approval; wire subproject verification hooks cleanly through `.git/hooks/pre-commit`.

## 4. Agent-Consumed Docs (`SKILL.md`, `AGENTS.md`, `docs/`)

- When a diff touches `SKILL.md`, `AGENTS.md`, or agent-facing docs, apply the `writing-for-agents` Review Checklist: zero changelog/history sediment, zero environment caching (`--help`/config dumps), zero no-op or tutorial fluff, positive-first framing, progressive disclosure into pointer-reached references, and one sharp trigger per branch.
