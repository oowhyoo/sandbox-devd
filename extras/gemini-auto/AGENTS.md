# AGENTS.md — `gemini-auto`

## Fast Commands

- Deterministic harness & unit check (<2s): `./ops/verify-harness.sh`
- Unit & real-Git swarm tests: `python3 -m unittest discover -s tests -p "test_*.py" -v`
- Full containerized Chromium E2E test: `python3 tests/selftest.py`
- Guard daemon ops: `./gauto status` | `./gauto reload` | `./gauto stats` | `./gauto logs -n 25` | `./gauto start` | `./gauto stop`
- Swarm orchestrator ops: `./gswarm init` | `./gswarm run` | `./gswarm steer` | `./gswarm integrate` | `./gswarm finalize` | `./gswarm status` | `./gswarm cancel`

## Core Invariants & Red Lines

- **Structural DOM only (`app/reflex_core.js`, `app/page_reflex.js`, `extension/*.js`):** Target `<remy-confirmation-card-v2>` + `gem-button.primary-button`, `gem-segmented-button[data-value="40"]` (Task mode), and `data-mode-id` model items; never add bilingual text-matching regexes, and keep `app/reflex_core.js` byte-identical to `extension/reflex_core.js`.
- **Event-driven & zero global state (`app/*.py`, `swarm/*.py`):** Keep Python functions at cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, `<= 500` lines/file, and zero `global` statements.
- **Container / host isolation (`ADR-003`):** Run **Worker Lease** tabs inside the `gemini-auto` container (`MAX_WORKER_LEASES = 5`, immune from passive LRU eviction) while managing Git worktrees on the host via `gswarm`; never mount host Git repos into the browser container or auto-run `git push`.
- **Login safety:** Never interact with `accounts.google.com` forms or `/sorry` CAPTCHAs; enter `standby` (`auth_required`) if signed out.

## Progressive Context Index

- Architecture & subsystem boundaries: `ARCHITECTURE.md`
- Hub Session swarm reference: `docs/swarm-usage.md`
- Executable ADRs: `docs/adr/ADR-001-structural-dom-and-reactive-reflex.md`, `docs/adr/ADR-002-event-driven-state-and-zero-polling.md`, `docs/adr/ADR-003-container-worker-leases-and-host-worktrees.md`
