# AGENTS.md — `gemini-auto`

## Fast Commands

- Deterministic harness & unit check (<20s): `./ops/verify-harness.sh`
- Unit & real-Git swarm tests: `python3 -m unittest discover -s tests -p "test_*.py" -v`
- Full containerized Chromium + unpacked extension E2E test: `python3 tests/selftest.py`
- Account sandbox ops: `./gauto account {add,ls,use,rm}` (`-a/--account <name>` or `GAUTO_ACCOUNT`; `config.json` `default_account`)
- Guard daemon ops: `./gauto {status,tabs} [-a <name>] [--json]` | `./gauto {start,stop,reload,restart} [-a <name> | --all]` | `./gauto {login,shot,stats,logs} [-a <name>]` | `./gauto capabilities [--json]` | `./gauto build`
- Swarm orchestrator ops: `./gswarm [-a <name>] {init,run,steer,integrate,finalize,status,cancel}`
- Task control-plane ops: `./gtask {snapshot,capabilities,accounts,new,attach,ls,read,wait,send,stop,rm,prune,quota,patrol,mission,dispatch,commander,meta-audit}` (one-shot observability + Git-agnostic **Task Session** & converged **DAG Kernel** CLI, `ADR-007`/`ADR-008`/`ADR-009`)
- History manager ops: `./ghistory [-a <name>] {list,export,plan,delete}`

## Core Invariants & Red Lines

- **Single browser runtime (`extension/*.js`, zero `app/*.js`):** Maintain one MV3 extension loaded both in container (`--load-extension=/opt/gauto-ext --silent-debugger-extension-api` + `/etc/chromium/policies/managed/gauto.json` `role: "server"`) and on desktop as a fallback (`<= 800` lines/JS file). Target `<remy-confirmation-card-v2>` + `gem-button.primary-button`, `gem-segmented-button[data-value="40"]` (Task mode), and `data-mode-id` model items structurally; never add bilingual text-matching regexes (`ADR-001`). Operate strictly on canonical `/app` paths (`ADR-006`; no `--authuser` or `/u/\d+` routing).
- **Stateless single-threaded IPC bridge (`app/bridge.py`, `swarm/*.py`):** Keep browser tab/lease state exclusively inside the extension Service Worker (`chrome.tabs` + `chrome.storage.session`); `app/bridge.py` (`asyncio`, zero thread locks) only proxies `/data/state/supervisor.sock` <-> `127.0.0.1:9223/ws` and writes `status.json`/`events.jsonl`. Keep Python functions at cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, `<= 800` lines/file, and zero `global` statements.
- **Container / host isolation (`ADR-003`, `ADR-006`):** Run **Account Sandbox** containers (`gemini-auto-<name>`, isolated under `~/.local/share/gemini-auto/accounts/<name>/`) concurrently; run **Worker Lease** tabs inside the sandbox (`MAX_WORKER_LEASES = 5`, immune from passive LRU eviction alongside `>= 3` **Passive Guard Tab** slots and 1 Pinned `/app` Hub tab) while managing Git worktrees on the host via `gswarm`; never mount host Git repos into the browser container or auto-run `git push`.
- **Unified account resolution (`account_ctx.py`, `gauto_ops.py`):** Resolve `AccountContext` in order: CLI `-a/--account` -> `GAUTO_ACCOUNT` -> `config.json` `default_account` (explicit `--sock` / `--data-dir` / `GSWARM_*` overrides still win for tests and ad-hoc runs). Never add legacy singleton-directory runtime fallbacks.
- **Shell policy hygiene:** Prefer `./gauto restart [-a <name>]` (for extension/container reloads) and `./gauto stop --down` over `--kill` flags to avoid agent command-policy blocks.
- **Login safety:** Never inject into or interact with `accounts.google.com` forms or `/sorry` CAPTCHAs; enter `standby` (`auth_required` / `captcha_challenge`) when signed out or challenged.

## Progressive Context Index

- Architecture & review judgement standards: `ARCHITECTURE.md`, `CODING_STANDARDS.md`
- Hub Session swarm reference: `docs/swarm-usage.md`
- Executable ADRs: `docs/adr/ADR-001-structural-dom-and-reactive-reflex.md`, `docs/adr/ADR-002-event-driven-state-and-zero-polling.md`, `docs/adr/ADR-003-container-worker-leases-and-host-worktrees.md`, `docs/adr/ADR-004-history-dom-worker-and-deletion-guardrails.md`, `docs/adr/ADR-005-change-driven-miss-diagnostics.md`, `docs/adr/ADR-006-multi-account-sandboxes.md`, `docs/adr/ADR-007-general-task-session-control-plane.md`, `docs/adr/ADR-008-quota-aware-routing-and-patrol-loop.md`, `docs/adr/ADR-009-event-driven-dag-kernel-and-semantic-brain.md`, `docs/adr/ADR-010-task-typed-models-and-quota-pacing.md`
- Domain glossary & specs: `GLOSSARY.md`, `docs/specs/`
