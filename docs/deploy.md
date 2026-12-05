# Host Deployment & Client Bootstrap

## Prerequisites

- **Linux Host (Server):**
  - Linux (`amd64` or `arm64`) with `systemd --user` and `/proc`.
  - **Go 1.24+** installed to build `devd` and `devctl`.
  - One HTTPS ingress forwarding external TLS traffic to `http://127.0.0.1:19443`.
- **Client Container:**
  - Linux container with outbound HTTPS access and **Python 3.10+**.
  - Writable executable directory under `$HOME` (if `/tmp` is mounted `noexec`, keep `devctl` in `$HOME/.local/` and set `TMPDIR` under `$HOME` when running `go test`).
  - **CPU Architecture Match:** `devctl` must match the client container's CPU architecture. If the host is `arm64` (e.g., Raspberry Pi) and the client is `amd64`, pass `--client-arch amd64` to `./ops/setup-host.sh`.

## 1. Expose Local Port via HTTPS

`devd` binds `127.0.0.1:19443` only and strips an optional `/devd` URL prefix automatically:

- **Option A — Tailscale Funnel (simplest):**
  - Prerequisite: enable **MagicDNS**, **HTTPS Certificates**, and **Funnel** in your Tailscale admin console.
  ```bash
  tailscale funnel --bg --set-path /devd 19443
  # Endpoint: https://<node>.<tailnet>.ts.net/devd
  ```
- **Option B — Reverse Proxy (Caddy / Nginx / Tunnel):**
  - Forward TLS traffic to `http://127.0.0.1:19443`.
  - **Streaming Requirement:** Disable response buffering so NDJSON logs and 10s heartbeats flush immediately (e.g. Nginx: `proxy_buffering off; proxy_read_timeout 3600s;`; Caddy: `flush_interval -1`).
  - If proxying through Cloudflare CDN, use a supported HTTPS port (`443`, `2053`, `2083`, `2087`, `2096`, `8443`).

## 2. Install Host Service & Export Client Bundle

```bash
./ops/setup-host.sh   --base-url https://<your-endpoint>   --bundle-out ~/devctl-bundle.tar.gz
```

Optional flags:
- `--fallback-urls https://<backup1>,https://<backup2>` for automatic multi-endpoint failover.
- `--client-arch amd64|arm64` when the client container's CPU architecture differs from the host.

The script compiles `devd` + `devctl` into `~/.local/bin/`, initializes `~/.config/devd/config.json` (`0600`), enables `systemd --user` `devd.service` + `loginctl enable-linger` (so `devd` survives unattended reboots), and writes a `0600` client archive.

## 3. Bootstrap Remote Client Container

1. Extract `devctl-bundle.tar.gz` in the client container and run `python3 devctl-bundle/install.py` once.
2. Import `skill/SKILL.md` as the client workflow skill (executes via `.devx.py` + `python3 -m devx`).

## 4. Token Lifecycle & Emergency Revocation

- Mint or replace permanent static key: `~/.local/bin/devd token static`
- Mint short-lived session token (1s–168h): `~/.local/bin/devd token issue --ttl 12h`
- Revoke all active keys & tokens immediately (hot-reloaded without restarting `devd.service`): `~/.local/bin/devd token rotate`
