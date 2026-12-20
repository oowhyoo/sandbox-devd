# 01: Account Sandbox Registry and CLI Lifecycle

**What to build:** Deliver the shared `account_ctx.py` registry module and the `gauto account {add,ls,use,rm}` CLI subcommands end-to-end so users can register, list, switch default, and safely remove isolated **Account Sandbox** instances (`~/.local/share/gemini-auto/accounts/<name>/` + `config.json` + `account.json`) with deterministic noVNC port allocation and removal guardrails.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `account_ctx.py` implements `AccountContext` (zero module-level mutable globals; Python complexity `<= 15`, params `<= 5`, `<= 800` lines) managing `<GAUTO_ROOT>/config.json` (`version: 1`, `default_account`) and `<GAUTO_ROOT>/accounts/<name>/account.json` (`name`, `vnc_port`, `created_at`, `note`) with atomic `.tmp` + `os.replace` writes.
- [ ] Account name validation enforces `^[a-z0-9][a-z0-9_-]{0,31}$` and maps each **Account Sandbox** to container name `gemini-auto-<name>` and isolated subdirectories (`profile/`, `state/`, `home/`, `history/`, `swarms/`).
- [ ] Unified account resolution follows exact precedence: CLI `-a/--account` > env `GAUTO_ACCOUNT` > `config.json` `default_account`, raising a clear error listing registered accounts when unknown or `ERR_NO_ACCOUNT` when none exist.
- [ ] `gauto account add <name> [--port N] [--note TEXT] [--no-login]` creates the sandbox directory, auto-allocates the lowest unused `vnc_port >= 6080` (rejecting explicit `--port` conflicts before creating files), sets `default_account` if none exists, and rejects duplicates without touching existing files.
- [ ] `gauto account ls [--json]` lists all registered **Account Sandbox** entries with default marker (`*`), container state, guard mode, auth state, active **Worker Lease** count, `vnc_port`, and `signed_in_account` (or clean empty-state prompt when zero accounts exist).
- [ ] `gauto account use <name>` updates `default_account` in `config.json` without stopping or pausing any running container.
- [ ] `gauto account rm <name> --yes` refuses deletion (non-zero exit, zero mutation) if `--yes` is missing, the container is running/paused, or `status.json` reports `active_leases > 0`; when safe, removes the stopped container and `accounts/<name>/` and reassigns `default_account` to the first remaining account or `null`.
- [ ] Unit tests cover AC-1, AC-2, AC-3, and AC-6 through public CLI / `account_ctx` seams, and `python3 -m unittest discover -s tests -p "test_*.py"` passes.
