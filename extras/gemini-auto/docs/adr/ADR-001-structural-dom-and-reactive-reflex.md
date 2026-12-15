---
id: ADR-001
applies_to: ["extension/*.js"]
status: accepted
---

# Single-Source Structural DOM Locators and Two-Tier Reactive Reflex

## Context

Gemini's web UI is a first-party Angular application with stable component tags (`<remy-confirmation-card-v2>`, `<gem-button class="primary-button">`, `<gem-icon-button class="send-button stop">`). Bilingual text regexes and point-scoring heuristics are brittle across locales, and maintaining separate CDP-injected `app/*.js` scripts alongside `extension/*.js` caused chronic dual-runtime drift.

## Rules

- MUST: Maintain all browser DOM/reflex logic in the single MV3 `extension/` directory (`<= 800` lines/JS file, syntax-checked via `node --check`), loaded both in containerized Chromium (`--load-extension=/opt/gauto-ext`) and on desktop; never reintroduce `app/*.js` scripts or embed multi-line JS strings in Python.
- MUST: Locate confirmation buttons strictly by `<remy-confirmation-card-v2>` + `gem-button.primary-button` (with `gem-button:not(.secondary-button)` structural fallback) and generating state by `gem-icon-button.send-button.stop`.
- MUST: Restrict `MutationObserver` `attributes` callbacks to O(1) `matches`/`closest` checks (never subtree `querySelector` on document-wide attribute mutations).
- MUST NOT: Reintroduce bilingual button-text regexes (`DANGER_RE`, `EXACT_CONFIRM_RE`, etc.).
- MUST NOT: Infer component collapsed/expanded state from hardcoded pixel-dimension thresholds (such as `.width < 60` or `.width < 160`) or hardcoded screen coordinates; determine layout state strictly from semantic DOM structure (`<conversations-list>` presence, `aria-expanded`, `aria-hidden`) and zero/non-zero layout-box checks (`width > 0`).

## Verify

```bash
./ops/verify-harness.sh
```
