# 04: gswarm and ghistory Unified Account Resolution

**What to build:** Wire `-a/--account <name>` and the shared `account_ctx.py` resolver into `ghistory`, `gswarm`, and `swarm/orchestrator.py` so both tools automatically target the selected **Account Sandbox** (`accounts/<name>/state/supervisor.sock`, `accounts/<name>/history`, `accounts/<name>/swarms`) while preserving explicit `--sock` / `--data-dir` / `GSWARM_SOCK` / `GSWARM_STATE_DIR` overrides.

**Blocked by:** 01: Account Sandbox Registry and CLI Lifecycle

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `ghistory` accepts `-a/--account <name>` and defaults `sock` to `<account>/state/supervisor.sock` and `data_dir` to `<account>/history` via `account_ctx` when `--sock` / `--data-dir` are not explicitly passed (`AC-9`).
- [ ] `gswarm` accepts `-a/--account <name>` on its common parser and `swarm/orchestrator.py` defaults `state_root` to `<account>` and `sock_path` to `<account>/state/supervisor.sock` via `account_ctx` when `--sock` / `GSWARM_SOCK` / `GSWARM_STATE_DIR` are not explicitly passed (`AC-9`).
- [ ] Explicit `--sock`, `--data-dir`, `GSWARM_SOCK`, and `GSWARM_STATE_DIR` overrides continue to take precedence over `AccountContext` so ad-hoc runs and existing unit tests work unchanged.
- [ ] Zero business-logic changes are made inside `history/{client,store,planner,runner}.py` or `swarm/{git_ops,lease_client,integrate,preflight}.py`.
- [ ] Unit tests in `tests/test_history_cli.py` and `tests/test_gswarm_git.py` verify `-a` / `GAUTO_ACCOUNT` / `default_account` resolution, `ERR_NO_ACCOUNT` error behavior when no account is registered, and explicit override precedence.
