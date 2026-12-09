# 02: Prefactor `SessionPool` for Eviction-Immune `LEASED` Roles and `ActuationLock`

**What to build:** Decouple `extras/gemini-auto/app/tab_pool.py` below complexity and file-size ceilings by extracting `app/cdp_port.py` with serialized foreground actuation (`ActuationLock`), introduce explicit `HUB | PASSIVE | LEASED` tab roles in `SessionPool` so up to 5 **Worker Lease** tabs coexist with guaranteed **Passive Guard Tab** slots without LRU eviction or premature standby, raise container Chromium renderer limits, and dynamically enforce AST harness checks across all Python modules.

**Blocked by:** None (can start immediately).

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extras/gemini-auto/app/cdp_port.py` owns `BrowserPort`, `LiveCDPBrowserAdapter`, and `ActuationLock` (serializing foreground focus operations with configurable inter-send stagger, default `2.5s`, without blocking background Tier-1 `DOM-Instant` approvals).
- [ ] `SessionPool` in `extras/gemini-auto/app/tab_pool.py` tracks explicit tab roles (`HUB`, `PASSIVE`, `LEASED`), caps concurrent `LEASED` reservations at `MAX_WORKER_LEASES = 5` independently of `>= 3` guaranteed `PASSIVE` slots, never selects `LEASED` tabs in `_is_evictable_worker` / `_pick_coldest_victim`, and auto-wakes / defers `ttl_expired` and `idle_timeout` standby while active leases exist (halting only on `auth_required` or `captcha_challenge`).
- [ ] `extras/gemini-auto/app/entrypoint.sh` raises `--renderer-process-limit` from `5` to `12`.
- [ ] `extras/gemini-auto/ops/harnesscheck.py` dynamically discovers and validates all `.py` files under `app/` and `swarm/` (when present) plus `gauto` and `gswarm` (when present) against `<= 500` lines, cyclomatic/cognitive `<= 15`, nesting `<= 4`, params `<= 5`, and zero `global`.
- [ ] Unit tests in `extras/gemini-auto/tests/test_supervisor_unit.py` verify 5-lease capacity reservation, `LEASED` immunity from passive sidebar LRU rotation, `ActuationLock` serialization, and standby auto-wake/deferral via `FakeBrowserPort`.
