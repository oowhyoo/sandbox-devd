# System Architecture & Boundaries

## 1. Repository Layout

- `cmd/devd/`: Server CLI (`serve`, `init`, `token issue|rotate|static`, `bundle`) and HTTP router wiring.
- `cmd/devctl/`: Transparent SSH-style Go client (`devctl [-C dir] [-w] ...`, `status`, `push`, `pull`, `job`) and Unix-socket HTTP/1.1 connection pool (`--pool-daemon`).
- `internal/`: Production packages split into the **Immutable Security Skeleton** (`config`, `auth`, `pathguard`) and **Capability Slices** (`clientembed`, `artifacts`, `runner`, `jobs`), with OS-specific primitives isolated in `*_unix.go` and `*_windows.go`.
- `tests/e2e/`: Black-box contract suite running real ephemeral `devd` HTTP instances driven by the compiled `devctl` binary.
- `ops/`: Host installers (`setup-host.sh`, `setup-host.ps1`), AST boundary/complexity gate (`harnesscheck/`), and verification runner (`verify-harness.sh`).
- `skill/`: Portable client workflow specification (`SKILL.md`).
- `extras/gemini-auto/`: Optional, self-contained Linux/Docker Chromium CDP companion (Python/JS) with its own `AGENTS.md` and `ops/verify-harness.sh`; zero build or runtime coupling to the Go core.

## 2. Security Skeleton

- `internal/config/`: Enforces loopback-only bind default (`127.0.0.1:19443`), `0600` mode check on Unix (paired with NTFS user-only ACLs on Windows), `allowed_roots`, and zero plaintext token storage.
- `internal/auth/`: Constant-time Bearer verification for short-lived HMAC-SHA256 tokens (`dvt1.*`) and SHA-256 hashed static keys (`dvk1_*`), with rate-limited `401` stderr logging.
- `internal/pathguard/`: Expands `~` and home-relative paths across `/` and `\`, resolves real symlinks via `filepath.EvalSymlinks`, enforces case-insensitive containment on Windows, and write-protects `devd` binary/config/service paths.

## 3. Package Dependency DAG

`internal/{config,auth,pathguard}` <- `internal/{clientembed,artifacts,runner}` <- `internal/jobs` <- `cmd/{devd,devctl}`

Enforced mechanically by `ops/harnesscheck/main.go`.
