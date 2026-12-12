# 03: Pure-Go `devd audit` Friction, Compliance & Redundancy Analyzer

**What to build:** Add `devd audit [--log <path>] [--since <duration>] [--join-gauto <events.jsonl>] [--shims-dir <dir>] [--json]` (`internal/audit/analyze.go` + `cmd/devd/audit.go`) to compute per-version call/error/latency/popup metrics, 45s retry clusters, fragmented micro-probe bursts, anti-pattern hits, progressive-disclosure compliance (`nodes.md` read prior to cross-node tools), and zero-hit ops/shims.

**Blocked by:** 01 (Agent-Transparent Telemetry Pipeline)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `devd audit --json` accurately joins `audit.jsonl` and `gemini-auto` `events.jsonl` by 16-hex `sid` and computes per-version calls, sessions, error rate, P50/P95 `dur_ms`, failover rate, `auto_approved` popups/session, and `remote_stall_refreshed`.
- [ ] Detects rapid retry clusters (`<= 45s` after non-zero exit in same `cwd`), fragmented probe bursts (`>= 4` `<3s` calls spaced `<20s` apart, or `>= 3` `job-logs` polls), anti-pattern hits, progressive-doc compliance rates (`compliant` vs `skipped` error rate), and zero-hit `op`s / shims.
- [ ] Gracefully skips malformed JSONL lines (`skipped_lines` counter) and works cleanly when `events.jsonl` is absent.
- [ ] `tests/e2e/audit_cli_test.go`, `ops/verify-harness.sh`, `GOOS=windows go vet ./...`, and `go test -race ./...` pass.
