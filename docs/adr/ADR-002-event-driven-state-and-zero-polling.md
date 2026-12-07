---
id: ADR-002
applies_to: ["app/supervisor.py", "gauto"]
status: accepted
---

# Event-Driven Supervisor, On-Demand Disk Writes, and Single-Source Sidebar

## Context

Polling all tabs every 2 seconds and rewriting `status.json` unconditionally wastes CPU and SSD endurance, while merging stale sidebar lists from old worker tabs causes tab-pool ping-pong rotation.

## Rules

- MUST: Drive target attachment, approvals, and state sync via CDP events (`Target.*`, `Runtime.bindingCalled`, `Network.*`) waking `threading.Event`.
- MUST: Write `status.json` only when `status_dirty` is set; compute live `uptime`, `ttl_left`, and `idle` dynamically in `gauto status` from `started_at` and `last_activity_ts`.
- MUST: Treat the `/app` Hub tab's sidebar as the single authoritative conversation order and use cold-first LRU rotation.
- MUST NOT: Use module-level `global` mutations inside `Supervisor`.

## Verify

```bash
./ops/verify-harness.sh
```
