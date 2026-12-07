# AGENTS.md — `gemini-auto`

## Fast Commands

- Deterministic harness & unit check (<1s): `./ops/verify-harness.sh`
- Full containerized Chromium E2E test: `python3 tests/selftest.py`
- Live operations: `./gauto status` | `./gauto reload` | `./gauto stats` | `./gauto logs -n 25` | `./gauto start` | `./gauto stop`

## Core Invariants & Red Lines

- **Structural DOM only (`app/page_reflex.js`):** Target `<remy-confirmation-card-v2>` + `gem-button.primary-button` and `gem-icon-button.send-button.stop`; never add bilingual text-matching regexes or document-wide `querySelector` on attribute mutations.
- **Event-driven & zero global state (`app/supervisor.py`):** Keep Python functions at cyclomatic/cognitive complexity `<= 15`, nesting `<= 4`, params `<= 5`, zero `global` statements, and write `status.json` only when dirty.
- **Persistent state isolation:** Keep Chromium profile and runtime logs strictly outside Git in `~/.local/share/gemini-auto/`.
- **Login safety:** Never interact with `accounts.google.com` forms; enter `standby` (`auth_required`) if signed out.

## Progressive Context Index

- Architecture & subsystem boundaries: `ARCHITECTURE.md`
- Executable ADRs: `docs/adr/ADR-001-structural-dom-and-reactive-reflex.md`, `docs/adr/ADR-002-event-driven-state-and-zero-polling.md`
