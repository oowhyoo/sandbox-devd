---
id: ADR-002
applies_to: ["extension/background.js", "extension/bg_pool.js", "app/bridge.py", "gauto"]
status: accepted
---

# Extension-Owned Tab State, On-Demand Disk Writes, and Pinned Hub Sidebar

## Context

Mirroring browser tab/document state in a multi-threaded external Python CDP daemon produced dual-source-of-truth drift, while rewriting `status.json` unconditionally or merging sidebar lists from passive worker tabs causes unnecessary disk churn and tab-pool ping-pong rotation.

## Rules

- MUST: Keep all tab, document (`sender.documentId`), and lease state inside the single-threaded MV3 extension Service Worker (`chrome.tabs` + `chrome.storage.session`), connected to a stateless single-threaded `asyncio` `app/bridge.py` over loopback WebSocket (`127.0.0.1:9223/ws`).
- MUST: Write `status.json` only when dirty (`STATUS_PUSH` or mode/breaker transitions); compute live `uptime`, `ttl_left`, and `idle` dynamically in `gauto status`.
- MUST: Pin exactly one `/app` Hub tab (`tab.pinned === true`) as the single authoritative conversation sidebar source and use cold-first LRU rotation.
- MUST NOT: Use module-level `global` statements or `threading.Lock` inside `app/bridge.py`.

## Verify

```bash
./ops/verify-harness.sh
```
