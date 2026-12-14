# 05: Retire Legacy v3 CDP Runtime and Tighten Harness & Architecture Docs

**What to build:** Remove all superseded v3 CDP/Python state-machine modules, duplicate `app/*.js` scripts, and obsolete `FakeBrowserPort` unit tests, update `ops/harnesscheck.py` to enforce the single-source `extension/` layout, refresh `AGENTS.md`, `ARCHITECTURE.md`, and ADRs, and pass full repository harness verification.

**Blocked by:** `04: Cut Container Over to Unpacked Extension Runtime and Pass Chromium E2E selftest.py`.

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] Retired v3 files are deleted: `extras/gemini-auto/app/{cdp_client,cdp_port,lease_rpc,pool_sync,state_store,supervisor,tab_health,tab_pool}.py`, `extras/gemini-auto/app/{reflex_core,page_reflex}.js`, and obsolete `FakeBrowserPort` tests (`tests/test_supervisor_unit.py`, `tests/test_backend_hardening.py`).
- [ ] `extras/gemini-auto/ops/harnesscheck.py` enforces `<= 800` lines/Python, `<= 400` lines/JS across all `extension/*.js`, AST cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global`, `node --check` syntax validation, banned bilingual regex checks, and fails if any `app/*.js` or duplicate `reflex_core.js` reappears.
- [ ] `extras/gemini-auto/AGENTS.md` (`<= 150` lines), `extras/gemini-auto/ARCHITECTURE.md`, and `extras/gemini-auto/docs/adr/` accurately document the v4 Extension-Native Unified Runtime (`extension/` + `app/bridge.py`) without stale references to deleted v3 modules.
- [ ] `extras/gemini-auto/ops/verify-harness.sh`, `python3 -m unittest discover -s tests -p "test_*.py" -v`, and `python3 tests/selftest.py` all pass cleanly.
