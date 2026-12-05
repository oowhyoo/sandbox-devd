---
id: ADR-001
applies_to: ["go.mod", "cmd/**/*", "internal/**/*"]
status: accepted
---

# Pure Go Standard Library and Acyclic Capability Slice Isolation

## Context

`devd` and `devctl` are foundational workspace binaries built and deployed directly on Linux hosts. Avoiding third-party runtime dependencies eliminates supply-chain churn and offline build failures, while acyclic slice isolation keeps artifact transfer decoupled from process execution.

## Rules

- MUST: Build `cmd/devd` and `cmd/devctl` exclusively with the Go standard library (`go.mod` contains zero `require` directives).
- MUST: Keep `internal/config`, `internal/auth`, and `internal/pathguard` free of imports from capability slices (`clientembed`, `artifacts`, `runner`, `jobs`) or `cmd/`.
- MUST NOT: Import sibling capability slices across `clientembed`, `artifacts`, and `runner` (only `internal/jobs` may depend unidirectionally on `internal/runner` for process-group lifecycle primitives).
- MUST NOT: Invoke external shell `tar` binaries to unpack untrusted archive streams; use Go `archive/tar` paired with `internal/pathguard`.

## Verify

```bash
go run ./ops/harnesscheck
```
