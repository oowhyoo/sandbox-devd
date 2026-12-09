# 03: Task-Mode Model Switching, Turn Settlement, and `supervisor.sock` Lease RPC

**What to build:** Deliver the containerized L1 **Worker Lease** control loop over a local `0600` Unix domain socket (`/data/state/supervisor.sock`), enabling callers to lease a tab in Gemini Task mode with a chosen **Difficulty Profile** (`Hydrogen` / `Neon` / `Carbon`) while restoring the user's personal default mode, submit and steer turns (including in-place `4 Carbon` escalation), track multi-condition `TURN_COMPLETED` settlement without artificial timeouts or approval caps, extract the latest `<model-response>` text, and close worker tabs cleanly.

**Blocked by:** `02: Prefactor SessionPool for Eviction-Immune LEASED Roles and ActuationLock`.

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `extras/gemini-auto/app/page_reflex.js` integrates `window.__GeminiReflexCore.createPhaseTracker` (`settleMs: 4000`, `approveCooldownMs: 10000`, `responseQuietMs: 3500`) into state pushes and exposes structural DOM helpers on `window.__gautoCtl` (zero bilingual regexes, respecting ADR-001/ADR-003) for Task-mode toggle (`gem-segmented-button[data-value="40"] button`), model selection (`56fdd199312815e2` Hydrogen, `797f3d0293f288ad` Neon, `95a4c0abcba24364` Carbon), composer submission (`rich-textarea .ql-editor[contenteditable="true"]` + `gem-icon-button.send-button.submit:not(.stop) button`), stop click, and latest `<model-response>` clean text extraction.
- [ ] `extras/gemini-auto/app/lease_rpc.py` and `app/supervisor.py` serve `/data/state/supervisor.sock` (`0600`) implementing `POST /v1/leases`, `POST /v1/leases/<id>/send` (supporting `interrupt` and in-place `difficulty` upgrade to `hard` / `Carbon`), `POST /v1/leases/<id>/stop`, `GET /v1/leases`, `GET /v1/leases/<id>`, and `DELETE /v1/leases/<id>` (`Target.closeTarget`), returning `429 ERR_LEASE_CAPACITY` above 5 active leases and `503` on `AUTH_REQUIRED` / `CAPTCHA_HALT`.
- [ ] Selecting a worker's **Difficulty Profile** captures and restores the user's baseline `data-mode-id` on the idle Hub `/app` tab after initial prompt dispatch.
- [ ] A leased turn enters `TURN_COMPLETED` only after post-send generation activity occurred, `active_streams == 0`, no pending confirmation card or `< 10s` post-click cooldown remains, and page phase reaches `COMPLETED`, with zero artificial wall-clock timeout or approval count cap.
- [ ] Verified in `tests/test_supervisor_unit.py` (real Unix socket + `FakeBrowserPort`) and extended in `tests/selftest.py` (Task-mode mock DOM fixture covering lease creation, model switch, default restore, turn completion, response extraction, and tab closure), passing `ops/harnesscheck.py` and `node --check`.
