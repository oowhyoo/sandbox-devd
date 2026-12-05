---
id: ADR-001
applies_to: ["go.mod", "cmd/**/*", "internal/**/*"]
status: accepted
---

# Standard Library First, Official Sys Primitives, and Acyclic Slice Isolation

## Context

`devd` and `devctl` run natively on both Linux and Windows hosts while serving remote Linux container clients. Using Go's standard library for HTTP, archive, and crypto plus official `golang.org/x/sys` packages for OS process-group / Win32 Job Object syscalls eliminates fragile `unsafe` DLL boilerplate without introducing third-party framework churn.

## Rules

- MUST: Keep dependencies minimal (Go standard library plus official `golang.org/x/sys` for OS primitives).
- MUST: Isolate OS-specific process and job syscalls inside `*_unix.go` and `*_windows.go` files.
- MUST: Keep `internal/config`, `internal/auth`, and `internal/pathguard` free of imports from capability slices (`clientembed`, `artifacts`, `runner`, `jobs`) or `cmd/`.
- MUST NOT: Import sibling capability slices across `clientembed`, `artifacts`, and `runner` (only `internal/jobs` may depend unidirectionally on `internal/runner`).
- MUST NOT: Invoke external shell `tar` binaries to unpack untrusted archive streams; use Go `archive/tar` paired with `internal/pathguard`.

## Verify

```bash
go run ./ops/harnesscheck && GOOS=windows GOARCH=amd64 go vet ./...
```
