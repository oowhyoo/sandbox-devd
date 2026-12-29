# Ticket 02: Structural Modal Dismissal & Agent UI Settled-State Convergence

- **Spec:** `docs/specs/gtalk-lease-reliability-and-agent-ui.md` (AC-5, AC-6)
- **Blocked By:** None
- **Target Files:** `extension/reflex_core.js`, `extension/content_main.js`, `tests/` (existing reflex/content JS harness)

## Acceptance Criteria

1. **AC-5 (Structural Benign Modal Dismissal, ADR-001):** Add a structural helper (e.g., `dismissBenignInfoModal()` in `reflex_core.js`, invoked from `content_main.js` reactive scan when `!authRequired && !captchaChallenge`):
   - Matches visible `mat-dialog-container, [role="dialog"]` on `/app*` containing ZERO `input, textarea, select, remy-confirmation-card-v2`.
   - Matches ONLY when there is **exactly 1** visible, enabled `button, [role="button"]` inside the dialog (leaves 2+ button delete/confirm dialogs untouched).
   - Clicks that single button via `dispatchSyntheticClick`, enforces a 10s cooldown, and reports a `modal_dismissed` diagnostic signal.
2. **AC-6 (Agent UI Settled State):** In `extension/reflex_core.js` `classifyDomActivity()`, when `!hasPendingCard && !hasThinking && hasStopButton`:
   - Check the latest `model-response` via `isResponseCompleted(latestResp)` (visible `message-actions` buttons rendered).
   - If `isResponseCompleted(latestResp)` is `true`, treat the turn as settled (`domState: 'IDLE'`, `hasStopButton: false` or effective generating false) so Agent UI chrome does not wedge `TOOL_RUNNING` for 600s and block `TURN_COMPLETED` / `gtask export`.
   - Keep `TOOL_RUNNING` when `latestResp` is absent or `isResponseCompleted(latestResp)` is `false` (genuine in-progress tool execution).
3. **Tests (TDD):** Add Node VM tests verifying AC-5 (1-button info dialog dismissed + cooldown; 2-button delete dialog & input rename dialog untouched) and AC-6 (completed response with lingering stop button -> `IDLE`; incomplete response with stop button -> `TOOL_RUNNING`).
4. **Constraints:** Zero bilingual text regexes (`ADR-001`), all JS files `<= 800` lines.
