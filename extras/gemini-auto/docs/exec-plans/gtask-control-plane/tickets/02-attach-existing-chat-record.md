# 02: Attach Existing `Chat Record` End-to-End

**What to build:** Extend the browser extension (`extension/bg_lease.js`), IPC bridge (`app/bridge.py`), `UnixLeaseClient`, and `gtask attach [-a <name>] [--max-steers N] [--idle 2h] <chat_url_or_id>` so callers can attach any canonical `/app/<id>` **Chat Record** onto a **Worker Lease** and immediately read its latest response or send follow-up turns.

**Blocked by:** `01: gtask Tracer Bullet — Accounts, Spawn, List & Release`

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `POST /v1/leases/attach` in `app/bridge.py` wakes the supervisor (`wake=True`), coalesces duplicate `request_id` calls idempotently, and proxies `attach_lease` to the extension Service Worker.
- [ ] `attachLease()` in `extension/bg_lease.js` validates canonical `https://gemini.google.com/app/<id>` paths (rejecting `/u/N/app/...` or external hosts with `400 ERR_INVALID_CHAT_URL` and zero tabs opened), enforces `MAX_WORKER_LEASES = 5` (`429 ERR_LEASE_CAPACITY`), and fails fast on `AUTH_REQUIRED` / `CAPTCHA_HALT` (`503`).
- [ ] Attaching promotes an existing **Passive Guard Tab** already on that URL or opens a new tab at `/app/<id>`, waits for composer readiness without toggling Task mode, initializes `turnSeq: 0` with `sawTurnActivity: true`, and exposes the live `latest_response` immediately via `serializeLease()`.
- [ ] Attaching a URL that is already owned by an active **Worker Lease** returns `409 ERR_ALREADY_LEASED` with `existing_lease_id`; `gtask attach` re-links/returns the existing **Task Session** without opening a duplicate tab.
- [ ] `gtask attach` accepts either a full canonical URL or bare `chat_id`, normalizes it to `https://gemini.google.com/app/<id>`, persists the **Task Session** in `tasks.json`, and outputs `task_id`, `account`, `lease_id`, `chat_url`, `status`, and `latest_response` preview.
- [ ] Behavioral tests in `tests/lease_harness.js`, `tests/test_bridge_rpc.py`, and `tests/test_gtask_cli.py` plus `./ops/verify-harness.sh` pass (`bg_lease.js <= 800` lines, zero bilingual regexes).
