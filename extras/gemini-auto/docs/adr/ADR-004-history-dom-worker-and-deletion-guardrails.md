---
id: ADR-004
applies_to: ["extension/*.js", "app/bridge.py", "ghistory", "history/*.py"]
status: accepted
---

# Isolated-World History Worker Tab and Two-Phase Deletion Guardrails

## Context

Batch listing, exporting, and deleting `/app/<id>` **Chat Record** entries requires full pagination beyond the 20-item initial sidebar view without compromising `gemini-auto`'s MV3 isolated-world stealth invariant (`ADR-001`), fighting `gauto-ext` for `chrome.debugger` locks via external CDP, or accidentally destroying active/unbacked-up conversations. Injecting `MAIN`-world scripts or replaying private `batchexecute` RPCs violates isolated-world stealth, breaks deterministic container E2E testing against `tests/selftest.py`'s mock server, and trips agent safety policies.

## Rules

- MUST: Execute all browser-side history operations (`list`, `export`, `delete`) inside `gauto-ext`'s MV3 isolated world using a single-concurrency **History Worker Tab** exposed over `supervisor.sock` (`/v1/history/*`), never via `MAIN`-world script injection, private RPC token replay, or external `--remote-debugging-port` CDP clients.
- MUST: Locate sidebar items, message containers (`user-query`, `model-response`, `model-thoughts`), and deletion menu/dialog controls strictly via structural DOM selectors (no bilingual text regexes), queuing foreground UI interactions at lower priority than P0 confirmation-card auto-approvals.
- MUST: Enforce **Active Session Guard** (blocking deletion of **Pinned `/app` Hub**, active **Passive Guard Tab**, active **Worker Lease**, and pinned conversations unless explicitly overridden), default `delete` invocations to `dry-run`, and require a verified local **Trash Backup** on the host before issuing each cloud deletion.
- MUST: Abort any in-flight history batch immediately upon `auth_required`, `captcha_challenge`, or consecutive upstream failures so progress remains resumable from the host **History Index** and **Export Archive**.
- MUST NOT: Invoke CDP `Runtime.evaluate` anywhere in `extension/*.js`; compute all DOM state and bounding boxes inside MV3 isolated-world content scripts via `chrome.tabs.sendMessage` and restrict `chrome.debugger` strictly to `Input.dispatchMouseEvent`.

## Verify

```bash
./ops/verify-harness.sh
```
