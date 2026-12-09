# 02: Deepen Stateful SessionPool & BrowserPort Seam

**What to build:** Encapsulate all per-tab tracker fields and pool invariants into a stateful `SessionPool` deep module in `extras/gemini-auto/app/tab_pool.py` operating through a narrow `BrowserPort` seam (`LiveCDPBrowserAdapter` in production, `FakeBrowserPort` in tests), decouple `state_store.py` via an explicit status snapshot DTO, shrink `extras/gemini-auto/app/supervisor.py` below 260 lines, and replace white-box helper unit tests in `extras/gemini-auto/tests/test_supervisor_unit.py` with `SessionPool` state-sequence tests.

**Blocked by:** 01 (Unified Gemini Reflex Core)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extras/gemini-auto/app/tab_pool.py` (`<= 500` lines) owns `BrowserPort`, `LiveCDPBrowserAdapter`, and `SessionPool` (`reconcile_targets`, `on_detached`, `on_page_loaded`, `on_network_event`, `on_page_push`, `tick`, `set_guard_mode`, `summary`), keeping all per-tab state private to the pool.
- [ ] `extras/gemini-auto/app/supervisor.py` is `< 260` lines and delegates all tab lifecycle, Hub authoritative sidebar reconciliation, `login` -> `guard` stale-auth worker rotation, stream stall evaluation, and reload-budget checks to `SessionPool`.
- [ ] `extras/gemini-auto/app/state_store.py` writes `status.json` from an explicit status snapshot mapping/dataclass without reaching into private `Supervisor` attributes.
- [ ] `extras/gemini-auto/tests/test_supervisor_unit.py` exercises `SessionPool` through `FakeBrowserPort` covering `AUTH_REQUIRED -> login -> guard` worker recovery, cold-first LRU rotation with hot-tab pinning, dead-stream/half-open reload budget, and `/sorry` CAPTCHA circuit breaker.
- [ ] `./ops/verify-harness.sh --all` passes with zero complexity/nesting/global/line violations.
