# 03: Offline Local Filter & Deletion Plan Generator (`ghistory plan`)

**What to build:** Deliver the pure-local `./ghistory plan [--title-re RE] [--body-re RE] [--only-exported] [--include-pinned] [--limit N] --out plan.json [--json]` subcommand backed by `history/planner.py` to filter local `index.json` and `chats/*.md` offline and emit a validated **Deletion Plan** JSON manifest.

**Blocked by:** 02: Incremental Dual-Format Export Vertical Slice

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `./ghistory plan` operates strictly offline against `~/.local/share/gemini-auto/history/` without requiring or touching `supervisor.sock`.
- [ ] Supports `--title-re`, `--body-re` (scanning `chats/<chat_id>.md`), `--only-exported`, `--limit`, and excludes `pinned` or already `deleted` entries by default unless `--include-pinned` is explicitly passed.
- [ ] Rejects invalid regular expressions or invalid arguments at the CLI boundary with `ERR_INVALID_INPUT` and zero file writes.
- [ ] Writes a versioned **Deletion Plan** JSON (`version`, `created_at`, `filters`, `targets`) and prints matching `--json` or human-readable summary.
- [ ] Host contract tests verify offline execution, regex validation failure, pinned exclusion vs. `--include-pinned`, body regex matching, and empty match sets.
