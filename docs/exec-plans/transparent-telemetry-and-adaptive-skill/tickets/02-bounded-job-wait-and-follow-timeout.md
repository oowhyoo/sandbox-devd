# 02: Bounded `devctl job wait --tail` & `devctl job logs --follow --timeout`

**What to build:** Add `devctl job wait <job_id> [--timeout <sec>] [--tail <lines>]` and `--timeout <sec>` on `devctl job logs <job_id> [--follow|-f]`, returning the job's exit code on completion or exiting cleanly with `124` on timeout while leaving the remote job running, plus updating CLI help and `docs/references/devctl-usage.md`.

**Blocked by:** 01 (Agent-Transparent Telemetry Pipeline)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `devctl job wait <id> --timeout 30 --tail 20` prints at most the last 20 lines of output and exits with the job's exit code as soon as the job finishes.
- [ ] `devctl job wait <id> --timeout 2 --tail 10` and `devctl job logs <id> -f --timeout 2` against a longer-running job flush partial output, emit a single timeout notice to `stderr`, exit `124`, and leave the remote job in `state=running`.
- [ ] Invalid `--timeout <= 0` or `--tail < 0` values are rejected at the CLI boundary with exit `2` before any network call.
- [ ] `tests/e2e/jobs_test.go`, `ops/verify-harness.sh`, `GOOS=windows go vet ./...`, and `go test -race ./...` pass.
