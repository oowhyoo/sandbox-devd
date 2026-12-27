# AGENTS.md — `gemini-auto` & Norn

## Fast Commands

- Deterministic harness & unit check (<20s): `./ops/verify-harness.sh`
- Unit & real-Git swarm tests: `python3 -m unittest discover -s tests -v`
- Full containerized Chromium + unpacked extension E2E test: `python3 tests/selftest.py`
- Account & guard daemon ops: `./gauto capabilities --json` (or `./gauto --help`; `-a/--account <name>` or `GAUTO_ACCOUNT`, `config.json` `default_account`)
- Swarm orchestrator ops: `./gswarm --help` (single-step `gswarm launch --plan -` + worktree orchestration; see `docs/references/swarm-usage.md`)
- Norn control-plane ops: `./gtask capabilities --json` (or `./gtask --help`; Git-agnostic **Task Session**, **DAG Kernel**, NORN-01 `run_at`/`recur` scheduling, `board`/`digest`/`snapshot`, `sync-skills`; `ADR-007`..`ADR-010`)
- History manager ops: `./ghistory --help` (`list`, `export`, `plan`, `delete`)

## Core Invariants & Red Lines

- **Single browser runtime (`extension/*.js`, zero `app/*.js`):** Maintain one MV3 extension loaded both in container (`--load-extension=/opt/gauto-ext --silent-debugger-extension-api` + `/etc/chromium/policies/managed/gauto.json` `role: "server"`) and on desktop as a fallback (`<= 800` lines/JS file). Target `<remy-confirmation-card-v2>` + `gem-button.primary-button`, `gem-segmented-button[data-value="40"]` (Task mode), and `data-mode-id` model items structurally; never add bilingual text-matching regexes (`ADR-001`). Operate strictly on canonical `/app` paths (`ADR-006`; no `--authuser` or `/u/\d+` routing).
- **Stateless single-threaded IPC bridge (`app/bridge.py`, `swarm/*.py`):** Keep browser tab/lease state exclusively inside the extension Service Worker (`chrome.tabs` + `chrome.storage.session`); `app/bridge.py` (`asyncio`, zero thread locks) only proxies `/data/state/supervisor.sock` <-> `127.0.0.1:9223/ws` and writes `status.json`/`events.jsonl`. Keep Python functions at cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, `<= 800` lines/file, and zero `global` statements.
- **Container / host isolation (`ADR-003`, `ADR-006`):** Run **Account Sandbox** containers (`gemini-auto-<name>`, isolated under `~/.local/share/gemini-auto/accounts/<name>/`) concurrently; run **Worker Lease** tabs inside the sandbox (`MAX_WORKER_LEASES = 5`, immune from passive LRU eviction alongside `>= 3` **Passive Guard Tab** slots and 1 Pinned `/app` Hub tab) while managing Git worktrees on the host via `gswarm`; never mount host Git repos into the browser container or auto-run `git push`.
- **Unified account resolution (`account_ctx.py`, `gauto_ops.py`):** Resolve `AccountContext` in order: CLI `-a/--account` -> `GAUTO_ACCOUNT` -> `config.json` `default_account` (explicit `--sock` / `--data-dir` / `GSWARM_*` overrides still win for tests and ad-hoc runs). Never add legacy singleton-directory runtime fallbacks.
- **Shell policy hygiene:** Prefer `./gauto restart [-a <name>]` (for extension/container reloads) and `./gauto stop --down` over `--kill` flags to avoid agent command-policy blocks.
- **Login safety:** Never inject into or interact with `accounts.google.com` forms or `/sorry` CAPTCHAs; enter `standby` (`auth_required` / `captcha_challenge`) when signed out or challenged.

## Progressive Context Index (Load On Demand)

- Architecture & subsystem layout -> read `ARCHITECTURE.md`
- PR review judgement rules & invariants -> read `REVIEW.md`
- Norn control plane, NORN-01 scheduling, runtime state & systemd -> read `docs/references/norn-control-plane.md`
- Hub Session `gswarm` orchestration reference -> read `docs/references/swarm-usage.md`
- Gemini Web Task-mode model IDs -> read `docs/references/models.md`
- Agent skill entrypoints -> read `skill/norn/SKILL.md` (`norn`), `skill/SKILL.md` (`gswarm`)
- Ubiquitous domain glossary -> read `GLOSSARY.md`
- Executable ADRs & design specs -> read `docs/adr/` (`ADR-001`..`ADR-010`), `docs/specs/`
