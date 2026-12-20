---
id: ADR-006
applies_to: ["gauto", "gswarm", "ghistory", "swarm/orchestrator.py", "extension/*.js", "app/bridge.py"]
status: accepted
---

# Per-Account Sandbox Isolation Over Single-Browser `/u/N` Multi-Login

## Context

Running multiple Google accounts inside a single Chromium profile via `/u/N/app` URLs couples cookies and session lifecycles, suffers from `/u/N` index drift whenever any account re-authenticates, mixes `ghistory` exports and guard logs across accounts, and cannot watch multiple accounts simultaneously. Because the Debian host has ample RAM (~1 GiB per container), isolating each Google account as its own **Account Sandbox** (`accounts/<name>/` + container `gemini-auto-<name>`) eliminates URL routing complexity, supports concurrent multi-account approval, and keeps the browser extension strictly on canonical `/app` paths.

## Rules

- MUST: Model every managed Google account as an independent **Account Sandbox** under `~/.local/share/gemini-auto/accounts/<name>/` (owning its own `account.json`, `profile/`, `state/`, `history/`, and `swarms/`) backed by its own container `gemini-auto-<name>` with a non-conflicting noVNC port.
- MUST: Allow multiple **Account Sandbox** containers to run concurrently without forced mutual exclusion; switching the default **Account Sandbox** (`gauto account use <name>`) only updates the default CLI target and never stops other running sandboxes.
- MUST: Share one unified account resolution path (`-a/--account` > `GAUTO_ACCOUNT` > `config.json` `default_account`) across `gauto`, `gswarm`, and `ghistory` while keeping explicit `--sock` / `--data-dir` overrides intact.
- MUST: Extract and surface the signed-in Google account display name read-only on the **Pinned `/app` Hub** into `status.json` so `gauto status` and `gauto account ls` immediately reveal any slot-to-account mismatch.
- MUST: Require an **Account Sandbox** container to be stopped, have zero active **Worker Lease** slots, and receive explicit `--yes` confirmation before `gauto account rm <name>` deletes its local directory.
- MUST NOT: Retain legacy singleton directory fallbacks, legacy socket symlinks, or `/u/N` multi-account routing (`--authuser`) in the extension, bridge, or CLI.

## Considered Options

- **Single-browser `/u/N` multi-login (`--authuser`)**: Rejected as a long-term architecture because `/u/N` indices drift on re-login, cookies share one browser profile, and only one account can be watched per Hub tab.
- **Single-container profile directory swapping**: Rejected because it prevents concurrent multi-account auto-approval and requires restarting Chromium on every account switch.

## Verify

```bash
./ops/verify-harness.sh
```
