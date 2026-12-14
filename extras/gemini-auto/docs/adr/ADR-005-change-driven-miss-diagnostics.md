---
id: ADR-005
applies_to: ["extension/*.js", "app/bridge.py", "gauto"]
status: accepted
---

# Change-Driven Miss Diagnostics Isolated from Guard Event Counters

## Context

`gemini-auto` previously recorded only outcome-level **Guard Event** entries (`events.jsonl`) and left container stdout empty, making it impossible to attribute why a **Chat Record** required manual approval (for example, missed **Sidebar Signal** icons, pool capacity starvation, card/button skip conditions, CDP fallback exhaustion, extension disconnects, or silent `auth_required` standby). Logging every 1.5s heartbeat poll would violate `ADR-002`'s zero-disk-churn invariant, while mixing high-volume diagnostic records into `events.jsonl` would evict long-lived approval history and pollute `./gauto stats` counters.

## Rules

- MUST: Emit **Diagnostic Trace** records strictly on state transitions (such as **Sidebar Signal** icon/rank changes, including unrecognized icons) or anomaly/failure edges (card skip, CDP click failure/exhaustion, pool starvation, `softSync` failure, extension disconnect/inject failure, uncaught runtime error, and `auth_required` trigger source), never on steady-state periodic polls.
- MUST: Isolate **Diagnostic Trace** storage and rolling retention (7-day window and bounded byte cap) from **Guard Event** approval counters so `./gauto stats` remains exact and long-lived approval records are not evicted by diagnostic bursts.
- MUST: Attach an **Incident Snapshot** (active tab states and hot **Sidebar Signal** entries) to high-severity misses and standby transitions while enforcing the existing local privacy boundary (title, URL, button label, and `<= 160`-char snippet only; never full chat bodies, cookies, or credentials).
- MUST: Unify all container-side **Guard Event** and **Diagnostic Trace** querying under `./gauto logs` (supporting `--chat`, `--errors`, and `--since`) and surface a concise recent-anomaly summary in `./gauto status`, scoped to the Debian container guard role without adding external push alerts or changing desktop popup logging.

## Verify

```bash
./ops/verify-harness.sh
```
