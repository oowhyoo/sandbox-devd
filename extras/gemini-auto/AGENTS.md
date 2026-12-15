# AGENTS.md — `gemini-auto`

## Fast Commands

- Deterministic harness & unit check (<20s): `./ops/verify-harness.sh`
- Unit & real-Git swarm tests: `python3 -m unittest discover -s tests -p "test_*.py" -v`
- Full containerized Chromium + unpacked extension E2E test: `python3 tests/selftest.py`
- Guard daemon ops: `./gauto status` | `./gauto shot` | `./gauto build` | `./gauto reload` | `./gauto stats` | `./gauto logs -n 25` | `./gauto start` | `./gauto stop`
- Swarm orchestrator ops: `./gswarm init` | `./gswarm run` | `./gswarm steer` | `./gswarm integrate` | `./gswarm finalize` | `./gswarm status` | `./gswarm cancel`
- History manager ops: `./ghistory list [--json]` | `./ghistory export [--all | --chat-id ID]` | `./ghistory plan --out plan.json` | `./ghistory delete --plan plan.json [--execute]`

## Core Invariants & Red Lines

- **Single browser runtime (`extension/*.js`, zero `app/*.js`):** Maintain one MV3 extension loaded both in container (`--load-extension=/opt/gauto-ext --silent-debugger-extension-api` + `/etc/chromium/policies/managed/gauto.json` `role: "server"`) and on desktop as a fallback (`<= 800` lines/JS file). Target `<remy-confirmation-card-v2>` + `gem-button.primary-button`, `gem-segmented-button[data-value="40"]` (Task mode), and `data-mode-id` model items structurally; never add bilingual text-matching regexes (`ADR-001`).
- **Stateless single-threaded IPC bridge (`app/bridge.py`, `swarm/*.py`):** Keep browser tab/lease state exclusively inside the extension Service Worker (`chrome.tabs` + `chrome.storage.session`); `app/bridge.py` (`asyncio`, zero thread locks) only proxies `/data/state/supervisor.sock` <-> `127.0.0.1:9223/ws` and writes `status.json`/`events.jsonl`. Keep Python functions at cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, `<= 800` lines/file, and zero `global` statements.
- **Container / host isolation (`ADR-003`):** Run **Worker Lease** tabs inside the `gemini-auto` container (`MAX_WORKER_LEASES = 5`, immune from passive LRU eviction alongside `>= 3` **Passive Guard Tab** slots and 1 Pinned `/app` Hub tab) while managing Git worktrees on the host via `gswarm`; never mount host Git repos into the browser container or auto-run `git push`.
- **Login safety:** Never inject into or interact with `accounts.google.com` forms or `/sorry` CAPTCHAs; enter `standby` (`auth_required` / `captcha_challenge`) when signed out or challenged.

## Progressive Context Index

- Architecture & review judgement standards: `ARCHITECTURE.md`, `CODING_STANDARDS.md`
- Hub Session swarm reference: `docs/swarm-usage.md`
- Executable ADRs: `docs/adr/ADR-001-structural-dom-and-reactive-reflex.md`, `docs/adr/ADR-002-event-driven-state-and-zero-polling.md`, `docs/adr/ADR-003-container-worker-leases-and-host-worktrees.md`, `docs/adr/ADR-004-history-dom-worker-and-deletion-guardrails.md`, `docs/adr/ADR-005-change-driven-miss-diagnostics.md`
- Domain glossary & specs: `GLOSSARY.md`, `docs/specs/`
