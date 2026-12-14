---
id: ADR-003
applies_to: ["extension/bg_lease.js", "extension/content_lease.js", "app/bridge.py", "gauto"]
status: accepted
---

# Containerized Task-Mode Worker Leases Decoupled from Host Git Worktrees

## Context

Gemini Web Task-mode sessions synchronize across devices and expose agent sandbox tools across three model tiers (`Hydrogen`, `Neon`, `Carbon`). Running headless Task-mode tabs inside the Debian `gemini-auto` container executes parallel delegated work without stealing desktop focus while keeping conversations inspectable from any client, and keeping Git repositories unmounted from the browser container preserves host isolation as `devctl` bridges execution to host Git worktrees.

## Rules

- MUST: Run automated **Worker Lease** tabs inside the containerized `gemini-auto` Chromium runtime in Gemini Task mode (`data-value="40"`), selecting model tiers structurally without bilingual text regexes and stamping `turnSeq` at submit time inside `content_lease.js`.
- MUST: Protect active **Worker Lease** tabs (`MAX_WORKER_LEASES = 5`) from passive sidebar LRU rotation while preserving `>= 3` **Passive Guard Tab** slots alongside the Pinned `/app` Hub tab.
- MUST: Manage **Task Worktree** baselines, conflict integration in an **Integration Worktree**, and full-suite verification on the host outside the `gemini-auto` container.
- MUST NOT: Mount host Git source repositories into the `gemini-auto` browser container.

## Verify

```bash
python3 ops/harnesscheck.py
```
