# System Architecture & Boundaries

## 1. Repository Layout

- `cmd/devd/`: Server CLI (`serve`, `init`, `token issue|rotate|static`, `bundle`, `audit`) and HTTP router wiring.
- `cmd/devctl/`: Transparent SSH-style Go client (`devctl [-C dir] [-w] ...`, `status`, `read_file`, `write_file`, `edit_file`, `push`, `pull`, `job`, plus migration hints for retired `read`/`patch`) and Unix-socket HTTP/1.1 connection pool (`--pool-daemon`, `pool.sock` isolated per UID + config digest in `os.TempDir()` when `DEVCTL_STATE_DIR` is unset).
- `internal/`: Production packages split into the **Human-Owned Immutable Security Skeleton** (`config`, `auth`, `pathguard`, `archiveio`) and **Capability Slices** (`clientembed`, `artifacts`, `patch`, `runner`, `jobs`, `audit`), with OS-specific primitives isolated in `*_unix.go` and `*_windows.go`.
- `tests/e2e/`: Black-box contract suite running real ephemeral `devd` HTTP instances driven by the compiled `devctl` binary.
- `ops/`: Host installers (`setup-host.sh`, `setup-host.ps1`), local release helper (`deploy-local.sh`), AST boundary/complexity gate (`harnesscheck/`), hooks (`hooks/`), bootstrap (`init.sh`), change-time runner (`verify-harness.sh`), and drift audit (`audit-drift.sh`).
- `skill/`: Portable client workflow specification (`SKILL.md`, `ADAPTATION.md`, `facets/`, `templates/`).
- `extras/gemini-auto/`: Optional, self-contained multi-account Gemini Web browser runtime & **Norn** (`gtask`/`gswarm`/`ghistory`) control plane (Python/JS) with its own `AGENTS.md` and `ops/verify-harness.sh`; zero build or runtime coupling to the Go core.

## 2. Human-Owned Immutable Security Skeleton

**Human-Checkpoint Protected:** Capability slices plug into these packages rather than bypassing or weakening them without human approval.

- `internal/config/`: Enforces loopback-only bind default (`127.0.0.1:19443`), `0600` mode check on Unix (paired with NTFS user-only ACLs on Windows), `allowed_roots`, and zero plaintext token storage.
- `internal/auth/`: Constant-time Bearer verification for short-lived HMAC-SHA256 tokens (`dvt1.*`) and SHA-256 hashed static keys (`dvk1_*`), with rate-limited `401` stderr logging.
- `internal/pathguard/`: Expands `~` and home-relative paths across `/` and `\`, resolves real symlinks via `filepath.EvalSymlinks`, enforces case-insensitive containment on Windows, and write-protects `devd` binary/config/service paths.
- `internal/archiveio/`: Pure Go archive extraction and safe path validation without shelling out to `tar`.

## 3. Capability Slices

- `internal/clientembed/`: Serves target-matched `devctl` binaries (`/v1/client?os=&arch=`) and exposes `client_sha256` on health endpoints.
- `internal/artifacts/`: Single-file and directory `push`/`pull` HTTP handlers with streaming tar/compression.
- `internal/patch/`: `ReadSlice` (`GET /v1/read`), `WriteFile` (`POST /v1/write`), `EditFile` (`POST /v1/edit` with 4-pass `seek.go` matcher and CRLF/BOM preservation), and `PerPathLocker`.
- `internal/runner/`: Command execution with isolated process trees (`Setpgid` on Unix, Win32 Job Objects on Windows), `PYTHONUNBUFFERED=1`, and spill-file output capping.
- `internal/jobs/`: Background job lifecycle management with `meta.json` persistence across restarts.
- `internal/audit/`: Append-only structured audit recorder, secret redaction, telemetry ingest, and end-to-end observability analysis.

## 4. Package Dependency DAG & Seam Discipline

`internal/{config,auth,pathguard,archiveio}` <- `internal/{clientembed,artifacts,patch,runner,audit}` <- `internal/jobs` <- `cmd/{devd,devctl}`

- Prefer deep cohesive modules behind small public interfaces over shallow pass-through wrappers.
- Introduce an interface seam only when at least two adapters vary across it (e.g., OS-specific Unix/Windows implementations or test fakes).
- **Mechanical Enforcement:** Package DAG boundaries, complexity caps, file-size limits, and test-integrity gates are enforced by `ops/harnesscheck` and `ops/verify-harness.sh`; clone density and drift are tracked by `ops/audit-drift.sh`.
