# 03: gauto Multi-Sandbox Runtime, Status Overview, and Batch Ops

**What to build:** Refactor `gauto` to operate exclusively on `AccountContext` (eliminating singleton `CONTAINER_NAME` and module-level `DATA_DIR` / `PROFILE_DIR` / `STATE_DIR` globals), enabling concurrent per-account containers, default multi-sandbox `gauto status` overview, `--all` batch lifecycle ops, and multi-container `gauto build` hot-swap.

**Blocked by:** 01: Account Sandbox Registry and CLI Lifecycle, 02: Revert --authuser Debt and Add Signed-In Account Readout

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `gauto` removes all legacy singleton directory fallbacks and routes `login`, `start`, `stop`, `reload`, `logs`, `stats`, and `shot` through `AccountContext` (`-a/--account` > `GAUTO_ACCOUNT` > `default_account`), mounting `<GAUTO_ROOT>/accounts/<name>:/data` into container `gemini-auto-<name>` with its assigned `vnc_port`.
- [ ] `gauto status` without `-a` renders a multi-sandbox overview across all registered **Account Sandbox** entries (container status, guard mode, auth state, active leases, `vnc_port`, `signed_in_account`); `gauto status -a <name>` renders the detailed single-sandbox view (`AC-4`).
- [ ] `gauto start`, `gauto stop`, and `gauto reload` accept `--all` to operate across every registered **Account Sandbox** (rejecting simultaneous `-a` and `--all` at argument validation; continuing across remaining sandboxes on partial failure and exiting non-zero if any failed).
- [ ] `gauto build` detects all currently running `gemini-auto-*` **Account Sandbox** containers and hot-swaps every running container to the new image while preserving each sandbox's `control.json` mode (`AC-5`).
- [ ] `gauto account add <name>` (without `--no-login`) launches `login` noVNC on that sandbox's allocated port cleanly.
- [ ] Existing `tests/test_diag_store_cli.py` is updated to the multi-sandbox contract and new CLI tests verify `AC-4`, `AC-5`, port-conflict rejection, mutually-exclusive flag rejection, and partial-failure reporting; `tests/test_harness_gates.py` passes (`<= 800` lines, AST complexity `<= 15`, params `<= 5`, zero globals).
