---
id: ADR-001
applies_to: ["app/page_reflex.js", "app/supervisor.py"]
status: accepted
---

# Structural DOM Locators and Two-Tier Reactive Reflex

## Context

Gemini's web UI is a first-party Angular application with stable component tags (`<remy-confirmation-card-v2>`, `<gem-button class="primary-button">`, `<gem-icon-button class="send-button stop">`). Bilingual text regexes and point-scoring heuristics are brittle across locales and tool types.

## Rules

- MUST: Keep injected frontend DOM logic in standalone `app/page_reflex.js` (syntax-checked via `node --check`), never embedded as multi-hundred-line Python strings.
- MUST: Locate confirmation buttons strictly by `<remy-confirmation-card-v2>` + `gem-button.primary-button` (with `gem-button:not(.secondary-button)` structural fallback) and generating state by `gem-icon-button.send-button.stop`.
- MUST: Restrict `MutationObserver` `attributes` callbacks to O(1) `matches`/`closest` checks (never subtree `querySelector` on document-wide attribute mutations).
- MUST NOT: Reintroduce bilingual button-text regexes (`DANGER_RE`, `EXACT_CONFIRM_RE`, etc.) or duplicate loop-fuse counters across JS and Python.

## Verify

```bash
./ops/verify-harness.sh
```
