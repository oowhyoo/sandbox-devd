# PR Review Rules

Run PR review in a fresh session separate from the implementing session.

## Block On (High-Severity Failures)

- Auth bypasses, loopback-default regressions, `pathguard` symlink/containment escapes, or secret/token leakage into logs or child environments.
- Unsafe archive extraction (shelling out to `tar`, path traversal, or symlink escape) or data loss in atomic `WriteFile`/`EditFile` paths.
- Semantic bypasses of `internal/{config,auth,pathguard,archiveio}` contracts or weakened test assertions (relaxing checks to pass without fixing behavior).
- Unintended edits under `extras/gemini-auto/` during Go core PRs, or broken Unix/Windows cross-platform builds.
- Silent error swallowing on security-sensitive or persistence paths.

## Review Output & Post-PR Fix Discipline

- Cite exact `file:line` and concrete failure mechanism for every finding.
- Verify or reproduce reported high-severity findings against surrounding context before editing to filter false positives; cap post-PR `auto-fix` loops at 2 rounds before escalating to a human.
- Focus on architecture, seams, security invariants, and real-server `tests/e2e` coverage rather than checks already owned by `gofmt`, `go vet`, `harnesscheck`, or hooks (max 2 minor suggestions per PR).
- Scale human review depth by blast radius: routine slice PRs get focused seam/test review; Immutable Skeleton, wire-contract, or guardrail edits require full human line-by-line review.

## Agent-Consumed Docs (`SKILL.md`, `AGENTS.md`, `docs/`)

- When a diff touches `SKILL.md`, `AGENTS.md`, or agent-facing docs, apply the `writing-for-agents` Review Checklist: zero changelog/history sediment, zero environment caching (`--help`/config dumps), zero no-op or tutorial fluff, positive-first framing, progressive disclosure into pointer-reached references, and one sharp trigger per branch.
