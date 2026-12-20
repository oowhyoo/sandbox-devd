# System Architecture & Boundaries

## 1. Repository Layout

- `cmd/devd/`: Server CLI (`serve`, `init`, `token issue|rotate|static`, `bundle`) and HTTP router wiring.
- `cmd/devctl/`: Transparent SSH-style Go client (`devctl [-C dir] [-w] ...`, `status`, `read_file`, `write_file`, `edit_file`, `push`, `pull`, `job`, plus hidden legacy `read`/`patch` aliases) and Unix-socket HTTP/1.1 connection pool (`--pool-daemon`).
- `internal/`: Production packages split into the **Immutable Security Skeleton** (`config`, `auth`, `pathguard`) and **Capability Slices** (`clientembed`, `artifacts`, `patch`, `runner`, `jobs`), with OS-specific primitives isolated in `*_unix.go` and `*_windows.go`.
- `tests/e2e/`: Black-box contract suite running real ephemeral `devd` HTTP instances driven by the compiled `devctl` binary.
- `ops/`: Host installers (`setup-host.sh`, `setup-host.ps1`), AST boundary/complexity gate (`harnesscheck/`), and verification runner (`verify-harness.sh`).
- `skill/`: Portable client workflow specification (`SKILL.md`).
- `extras/gemini-auto/`: Optional, self-contained Linux/Docker Chromium CDP companion (Python/JS) with its own `AGENTS.md` and `ops/verify-harness.sh`; zero build or runtime coupling to the Go core.

## 2. Security Skeleton

- `internal/config/`: Enforces loopback-only bind default (`127.0.0.1:19443`), `0600` mode check on Unix (paired with NTFS user-only ACLs on Windows), `allowed_roots`, and zero plaintext token storage.
- `internal/auth/`: Constant-time Bearer verification for short-lived HMAC-SHA256 tokens (`dvt1.*`) and SHA-256 hashed static keys (`dvk1_*`), with rate-limited `401` stderr logging.
- `internal/pathguard/`: Expands `~` and home-relative paths across `/` and `\`, resolves real symlinks via `filepath.EvalSymlinks`, enforces case-insensitive containment on Windows, and write-protects `devd` binary/config/service paths.

## 3. File Primitives (`internal/patch/`)

- `ReadSlice` (`GET /v1/read`): Bounded line-slice and byte-offset continuation (`800` lines / `46 KiB` cap), binary rejection, and read-only spill-file access.
- `WriteFile` (`POST /v1/write`): Single-file create/overwrite/append with non-destructive conflict protection (`409` by default) and atomic rename.
- `EditFile` (`POST /v1/edit`): Single-file atomic multi-block edits using a 4-pass matcher (`seek.go`), strict uniqueness checks (`409` on ambiguity), nearest-match ±10 numbered lines on mismatch (`422`), and CRLF/BOM preservation.
- `PerPathLocker`: In-memory per-canonical-path mutex map serializing concurrent mutations to the same file while distinct files run in parallel.
- Legacy `Apply` (`POST /v1/patch`): Retained as a hidden compatibility alias for Codex `*** Begin Patch` envelopes.

## 4. Package Dependency DAG

`internal/{config,auth,pathguard}` <- `internal/{clientembed,artifacts,patch,runner}` <- `internal/jobs` <- `cmd/{devd,devctl}`

Enforced mechanically by `ops/harnesscheck/main.go`.
