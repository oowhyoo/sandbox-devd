# Host Deployment & Client Bootstrap (Linux & Windows)

## Prerequisites

- **Host Machine (Linux or Windows 10/11):**
  - **Go 1.24+** installed (`go version`).
  - Linux: `systemd --user` and `/proc`.
  - Windows 10/11: PowerShell 7 (`pwsh`, recommended) or Windows PowerShell 5.1, and Task Scheduler.
  - One or more HTTPS ingresses forwarding external TLS traffic to `http://127.0.0.1:19443`.
- **Client Container:**
  - Linux container (`amd64` or `arm64`) with outbound HTTPS access and **Python 3.10+**.
  - Writable executable directory under `$HOME` (if `/tmp` is mounted `noexec`, keep `devctl` in `$HOME/.local/` and set `TMPDIR` under `$HOME` when running `go test`).

## 1. Expose Local Port via HTTPS

`devd` binds `127.0.0.1:19443` only and strips an optional `/devd` URL prefix automatically:

- **Option A — Tailscale Funnel (simplest on both Linux & Windows):**
  - Prerequisite: enable **MagicDNS**, **HTTPS Certificates**, and **Funnel** in your Tailscale admin console.
  ```bash
  tailscale funnel --bg --set-path /devd 19443
  # Endpoint: https://<node>.<tailnet>.ts.net/devd
  ```
- **Option B — Reverse Proxy (Caddy / Nginx / Tunnel):**
  - Forward TLS traffic to `http://127.0.0.1:19443`.
  - Disable response buffering so NDJSON streams and 10s heartbeats flush immediately (Nginx: `proxy_buffering off; proxy_read_timeout 3600s;`; Caddy: `flush_interval -1`).
  - If proxying through Cloudflare CDN, use a supported HTTPS port (`443`, `2053`, `2083`, `2087`, `2096`, `8443`).
- **Multi-Path Server-Advertised Ingress (Optional):**
  - Add `"ingress_urls": ["https://<funnel>.ts.net/devd", "https://<cdn-domain>:2053"]` (`https://`-only, up to 16 entries) to `~/.config/devd/config.json` so existing `devctl` clients automatically merge new or rotated host HTTPS paths via `/v1/health` without re-exporting `devctl-bundle.tar.gz`. Inspect live client path scores with `devctl status --routes`.

## 2. Install Host Service & Export Client Bundle

### On a Linux Host

```bash
./ops/setup-host.sh \
  --base-url https://<your-endpoint> \
  --bundle-out ~/devctl-bundle.tar.gz
```

(Pass `--client-arch amd64` if the Linux host is `arm64` and the client container is `amd64`. For in-place local rebuilds that keep `~/.local/bin/{devd,devctl,devctl-linux-amd64}` and `$HOME/backups/devd/devctl-sandbox-bundle.tar.gz` in sync, run `./ops/deploy-local.sh`.)

### On a Windows 10/11 Host (PowerShell)

```powershell
pwsh -ExecutionPolicy Bypass -File .\ops\setup-host.ps1 `
  -BaseUrl "https://<your-endpoint>" `
  -BundleOut "$HOME\devctl-bundle.tar.gz"
```

`setup-host.ps1` builds native `devd.exe` + `devctl.exe`, cross-compiles `devctl-linux-amd64` automatically (so the exported `devctl-bundle.tar.gz` runs directly inside Linux client containers), locks `~/.config/devd` ACLs via `icacls`, and registers the background Scheduled Task `devd`.

## 3. Bootstrap Remote Client Container

1. Extract `devctl-bundle.tar.gz` in the client container and run `python3 devctl-bundle/install.py` once.
2. Import `skill/SKILL.md` as the client workflow skill (`status` prints `os=linux/...` or `os=windows/...` so commands match the host shell).

## 4. Token Lifecycle & Emergency Revocation

- Export/refresh client bundle without rotating the host key (reuses existing static token by default): `devd bundle --base-url <url> --out <path.tar.gz>` (optional flags: `--rotate`, `--config`, `--fallback-urls`, `--client-os`, `--client-arch`, `--token`)
- Mint or replace permanent static key: `devd token static`
- Mint short-lived session token (1s–168h): `devd token issue --ttl 12h`
- Revoke all active keys & tokens immediately (hot-reloaded without restarting `devd`): `devd token rotate`
