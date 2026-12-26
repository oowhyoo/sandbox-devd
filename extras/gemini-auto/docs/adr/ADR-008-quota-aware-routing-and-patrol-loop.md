---
id: ADR-008
applies_to: ["gtask", "task/**"]
status: accepted
---

# Quota-Aware Cross-Sandbox Routing, Session Reuse, and Host Patrol Loop

Real-world `gtask` runs exposed four operational frictions: 5-hour rolling quota exhaustion on `neon`, rapid-burst CAPTCHAs on a single **Account Sandbox**, sidebar pollution from one-off chats, and 4 Hz foreground `wait` polling over remote `devctl` links. We extend `gtask` with host-side **Quota Cooldown** tracking, `helium`-first lightweight routing with `--fallback`, title-based session reuse (`--reuse`), adaptive `wait` backoff, and a low-cost **Patrol Loop** (`gtask patrol`) driven by a user-level `systemd` timer.

## Rules

- MUST: Track per-(**Account Sandbox**, model) 5-hour turn counts and **Quota Cooldown** windows on the host, and exclude cooled-down sandboxes during `--auto` selection (supporting `--fallback` from `neon` to `helium`).
- MUST: Support `--prompt-file` / `--stdin` on `new`/`send`, `--reuse` by title on `new`, adaptive backoff in `wait`, and `gtask patrol` for bounded, unattended lease hygiene, `META-06` dead-stream stall detection, **3-Tier Agent Memory** maintenance, and failover telemetry.
- MUST: Delegate mission supervision (`gtask patrol --supervise`) exclusively through the converged `ADR-009` **Event-Driven Dispatcher** (`task/mission.py` -> `task/dispatcher.py` -> `task/dag_kernel.py`), with zero legacy `patrol_queue.json` or Macro Observer supervisor paths.
- MUST NOT: Attempt to bypass CAPTCHA, sign-in screens, or disabled safety confirmation cards (`ADR-007`); instead record a **Quota Cooldown** on the affected **Account Sandbox**, surface `vnc_port`, and fail over to healthy sandboxes.

## Verify

```bash
python3 ops/harnesscheck.py
```
