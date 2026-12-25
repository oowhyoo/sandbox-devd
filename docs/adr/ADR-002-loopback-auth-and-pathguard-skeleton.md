---
id: ADR-002
applies_to: ["internal/config/**/*", "internal/auth/**/*", "internal/pathguard/**/*"]
status: accepted
---

# Loopback Security Skeleton and Child Environment Isolation

## Context

`devd` runs behind an HTTPS reverse proxy or tunnel on a developer Linux workstation and executes arbitrary commands on behalf of authenticated remote clients. Security invariants must live in a narrow, human-owned skeleton that capability slices cannot circumvent.

## Rules

- MUST: Enforce loopback-only listener defaults (`127.0.0.1:19443`), `0600` permission checks on `~/.config/devd/config.json`, zero plaintext token persistence (SHA-256 hash or HMAC secret only), `EvalSymlinks` workspace root containment, and read/write protection on `~/.config/devd` plus write protection on `devd` binary and service unit.
- MUST: Strip all `Authorization` headers and `DEVD_*` variables from child task environments, inject `PYTHONUNBUFFERED=1` by default, and run child tasks in dedicated process groups (`Setpgid: true`) for clean `-pgid` termination.
- MUST NOT: Relax `internal/config`, `internal/auth`, or `internal/pathguard` invariants without explicit human review.

## Verify

```bash
go test ./internal/config ./internal/auth ./internal/pathguard
```
