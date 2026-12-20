---
id: ADR-004
applies_to: ["cmd/devctl/**/*", "internal/patch/**/*", "skill/SKILL.md"]
status: accepted
---

# Antigravity-Aligned Single-File Primitives and Parallel Execution Contract

## Context

Analysis of 10,888 production audit records revealed a 14.6% failure rate on Codex `apply_patch` (rising to 36.8% on 5-file batches), driven by model-format mismatch on Gemini models and multi-file rollback coupling, alongside 313 stdout dumps >= 16 KB. Aligning file primitives verbatim with Google Antigravity (`read_file`, `write_file`, `edit_file`) while keeping shell execution transparent (`devctl [-C dir] -- <cmd>` + `devctl job`) minimizes AI cognitive load and enables safe single-step parallel edits across independent files.

## Rules

- MUST: Expose `read_file`, `write_file`, and `edit_file` as the primary `devctl` File Primitives, retiring `patch` and `read` from `--help` and `skill/SKILL.md` (keeping hidden compatibility aliases for one release cycle).
- MUST: Enforce single-file scope on `edit_file` with atomic intra-file multi-block replacement, 4-pass safe whitespace/punctuation matching (`seek.go`), strict unique-match enforcement at every tier (unless `--all` is explicitly passed), and nearest-match ±10-line numbered diagnostics on mismatch.
- MUST: Default `write_file` to non-destructive create (requiring `--overwrite` or `--append` for existing files) and reserve `push`/`pull` strictly for directory and binary Artifact Transfers.
- MUST: Support single-step parallel invocation (`--target`/`--replacement` inline flags and stdin `<<'EOF'` for multi-line payloads) backed by server-side per-path locking and atomic rename, without requiring intermediate temp files.
- MUST: Apply a default Output Cap on remote command stdout (preserving head/tail excerpts and spilling full output to a remote temp file readable via `read_file`, opt-out via `--no-trunc`).
- MUST NOT: Add `read_many_files`, `run_command`, or `grep_search` wrapper subcommands; rely on parallel `read_file` calls and transparent `devctl [-C dir] -- <cmd>` pass-through instead.

## Considered Options

- **Keep Codex `apply_patch`**: Rejected due to 14.6% mismatch rate on Gemini models and cross-file rollback blast radius.
- **Pull-to-sandbox local edit then push**: Rejected as primary workflow because build/test toolchains (`.venv`, `node_modules`, Docker, worktrees) live on the host; retained implicitly for short files via `write_file --overwrite`.

## Verify

```bash
go test -v ./ops/harnesscheck
```
