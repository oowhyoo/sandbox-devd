# Ticket 03: `gtalk` Bad-Lease Self-Heal, Empty-Response Guard & `dsh` Routing

- **Spec:** `docs/specs/gtalk-lease-reliability-and-agent-ui.md` (AC-3, AC-4)
- **Blocked By:** None
- **Target Files:** `~/.local/bin/gtalk`, `~/tmp/test_gtalk.py`, `~/.dsh/AGENTS.md`

## Acceptance Criteria

1. **AC-3 (`ERR_LEASE_URL_MISMATCH` Self-Heal):** In `~/.local/bin/gtalk` `cmd_send()`:
   - When `gtask send` fails with `ERR_LEASE_URL_MISMATCH` (even if `attached_fresh` or reused), invoke `gtask rm --json <stale_task_id>` (best-effort) to release the drifted lease, then `gtask attach` to acquire the real canonical tab, and retry `gtask send` at most once.
2. **AC-4 (`ERR_EMPTY_RESPONSE` Guard):** In `~/.local/bin/gtalk` `emit_reply()` / `wait_and_read()`:
   - If `str(read_doc.get("latest_response") or "").strip() == ""`, raise `GtalkError("ERR_EMPTY_RESPONSE", ..., exit_code=1)` and DO NOT overwrite `~/.local/state/gtalk/<alias>.last.md`.
3. **Routing (`~/.dsh/AGENTS.md`):** Ensure `~/.dsh/AGENTS.md` states concisely that all Gemini Web container turns and new sessions route through `gtalk` (never manual `xclick` or raw `gtask` assembly).
4. **Tests (TDD):** Extend `~/tmp/test_gtalk.py` to verify AC-3 (`ERR_LEASE_URL_MISMATCH` triggers `rm` -> `attach` -> `send` once and succeeds) and AC-4 (empty `latest_response` exits `1` with `ERR_EMPTY_RESPONSE` and preserves prior `<alias>.last.md`).
