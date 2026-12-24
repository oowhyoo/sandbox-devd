---
id: ADR-007
applies_to: ["gtask", "task/**", "extension/bg_lease.js", "extension/content_lease.js", "app/bridge.py"]
status: accepted
---

# General Cross-Account Task Session Control Plane (`gtask`) Layered Below `gswarm`

## Context

`gswarm` couples browser **Worker Lease** execution to host Git worktrees, dependency waves, and test verification, leaving non-Git delegation, ad-hoc multi-session control from a human-operated Gemini Task, and attaching existing **Chat Record** conversations unaddressed. Meanwhile, single-**Account Sandbox** users should not be forced to run multiple containers, while multi-sandbox users need seamless cross-account routing and visibility. Introducing a standalone, Git-agnostic **Task Session** control plane (`gtask`) cleanly separates general session primitives from `gswarm`'s Git workflow and establishes the foundation for future script-triggered **Supervisor Session** monitoring.

## Rules

- MUST: Expose `gtask` as a standalone host CLI layered independently of `gswarm` (leaving existing `gswarm` workflows intact) to manage **Task Session** lifecycles across one or more **Account Sandbox** instances.
- MUST: Support both spawning fresh Gemini Task sessions and attaching existing **Chat Record** conversations (by `chat_url` or `chat_id`) onto a **Worker Lease**, with normal read/send control and no separate `--readonly` permission tier.
- MUST: Default new **Task Session** creation to the resolved `default_account` **Account Sandbox** (single-sandbox closed loop), while supporting explicit `-a <name>` targeting and `--auto` least-loaded online sandbox selection.
- MUST: Return asynchronously on task dispatch with a persistent host-side **Task Session** record (short ID, sandbox name, lease ID, `chat_url`), keep completed leases alive for follow-up turns, and reclaim idle lease tabs automatically after the configured idle window (default 2h) while preserving the cloud **Chat Record**.
- MUST: Enforce finite-autonomy guardrails (bounded retry/steer budgets and hard halt on safety blocks such as `card_skipped`, `auth_required`, or `captcha_challenge`) with structured local status output for Phase 1 and pluggable external alert hooks for Phase 2.
- MUST NOT: Attempt to bypass disabled safety confirmation cards, CAPTCHAs, or sign-in screens, or require a **Task Session** to attach to itself for Phase 2 monitoring (host scripts MUST trigger an independent **Supervisor Session** instead).

## Considered Options

- **Extend `gswarm` with a non-Git mode**: Rejected to avoid tangling Git worktree/integration semantics with lightweight ad-hoc session control and to keep existing `gswarm` tests untouched.
- **Add `--readonly` attach modes and runtime caller-identity self-loop locks**: Rejected as unnecessary complexity for interactive control; anti-self-loop is handled cleanly by spawning a fresh **Supervisor Session** in Phase 2 host scripts.

## Verify

```bash
python3 ops/harnesscheck.py
```
