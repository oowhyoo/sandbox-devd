# 03: Introduce Shared internal/archiveio & Cut Over Server internal/artifacts

**What to build:** Create a stdlib-only skeleton-tier leaf package `internal/archiveio` consolidating default directory exclusions (`.git`, `node_modules`, `__pycache__`, `.venv`, `target`), smart gzip precompressed extension detection, Windows-safe close-before-rename SHA-256 atomic single-file writes, and bounded symlink-safe `tar.gz` pack/extract behind a `ResolveEntryFunc` seam; register `archiveio` in `ops/harnesscheck/main.go` (human-approved guardrail checkpoint) and cut `internal/artifacts/{archive,handler}.go` over to `internal/archiveio`.

**Blocked by:** None (can start immediately; human checkpoint approved for `ops/harnesscheck/main.go` skeleton whitelist)

**Status:** ready-for-agent

## Acceptance Criteria

- [ ] `internal/archiveio` imports only Go standard library packages and is registered under `skeletonSlices["archiveio"] = true` in `ops/harnesscheck/main.go`, preserving the ADR-001 acyclic import DAG.
- [ ] `internal/archiveio` exposes `DefaultExcludedNames`, `MinGzipBytes`, `ShouldCompressExt`, `WriteAtomicVerified` (explicit `Close()` before `Chmod`/`Rename`), `PackTarGzDir`, `ExtractTarGzSafe` (aggregate byte quota + atomic regular-file writes + symlink containment via `ResolveEntryFunc`), and `LocalRootResolver`.
- [ ] `internal/artifacts/{archive,handler}.go` delegate directory packing, safe extraction, smart gzip check, and atomic raw writes to `internal/archiveio` using `pathguard.Guard.ResolveWithinTarget` as the `ResolveEntryFunc` adapter.
- [ ] `./ops/verify-harness.sh`, `GOOS=windows GOARCH=amd64 go vet ./...`, and `go test -race ./...` all pass with zero warnings and working diff `< 600` lines.
