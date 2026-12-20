# 02: Revert --authuser Debt and Add Signed-In Account Readout

**What to build:** Remove all tactical `--authuser` / `/u/N` multi-account URL routing branches across `extension/*.js`, `app/bridge.py`, and `gauto` so the browser runtime operates exclusively on canonical `/app` paths, and add read-only `signed_in_account` display-name extraction from the **Pinned `/app` Hub** through `bg_pool.js` into `app/bridge.py` `status.json`.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] Zero `--authuser` CLI arguments, zero `authuser` control/status/WS fields, and zero `/u/\d+` URL-prefix routing branches remain in `gauto`, `app/bridge.py`, or `extension/*.js` (`AC-7`).
- [ ] `extension/content_main.js` extracts the visible signed-in Google account display label read-only on the **Pinned `/app` Hub** (trimmed, `<= 60` chars; `null` when signed out or absent; never reading cookies, tokens, or credentials) and includes it in content reports.
- [ ] `extension/bg_pool.js` propagates `signed_in_account` into `buildSummary()`, and `app/bridge.py` persists `"signed_in_account": "<name>" | null` in `status.json` (`AC-8`).
- [ ] `extension/manifest.json` version is bumped (`4.0.3` -> `4.0.4`) so the harness version-bump gate passes.
- [ ] Behavioral tests in `tests/pool_harness.js` / `tests/test_bg_pool.py` and `tests/test_bridge_rpc.py` verify both signed-in label propagation and `null` fallback when signed out, and all existing tests + `tests/test_harness_gates.py` pass.
