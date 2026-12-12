#!/usr/bin/env bash
# Build and install devd + devctl under systemd --user and optionally export a client bundle.
set -euo pipefail

usage() {
    cat <<'HELP'
Usage:
  ./ops/setup-host.sh [--base-url <https-url>] [--fallback-urls <u1,u2>] [--client-arch <amd64|arm64>] [--bundle-out <path.tar.gz>]

Examples:
  ./ops/setup-host.sh
  ./ops/setup-host.sh --base-url https://host.example.ts.net/devd --bundle-out ~/devctl-bundle.tar.gz
  ./ops/setup-host.sh --base-url https://host.example.ts.net/devd --client-arch amd64 --bundle-out ~/devctl-bundle.tar.gz
HELP
}

BASE_URL=""
FALLBACK_URLS=""
CLIENT_ARCH=""
BUNDLE_OUT=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --base-url) BASE_URL="${2:-}"; shift 2 ;;
        --fallback-urls) FALLBACK_URLS="${2:-}"; shift 2 ;;
        --client-arch) CLIENT_ARCH="${2:-}"; shift 2 ;;
        --bundle-out) BUNDLE_OUT="${2:-}"; shift 2 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

mkdir -p "$HOME/.local/bin" "$HOME/.config/systemd/user"

BUILD_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
BUILD_DIRTY="$(git status --porcelain 2>/dev/null | head -n 1 || true)"
BUILD_VER="0.4.3+${BUILD_SHA}${BUILD_DIRTY:+-dirty}"
BUILD_LDFLAGS="-s -w -X devd/internal/clientembed.ServerVersion=${BUILD_VER} -X main.clientVersion=${BUILD_VER}"

echo "[1/4] Building devd and devctl (${BUILD_VER})..."
tmp_devd="$(mktemp "$HOME/.local/bin/.devd.XXXXXX")"
tmp_devctl="$(mktemp "$HOME/.local/bin/.devctl.XXXXXX")"
go build -trimpath -ldflags="$BUILD_LDFLAGS" -o "$tmp_devd" ./cmd/devd
go build -trimpath -ldflags="$BUILD_LDFLAGS" -o "$tmp_devctl" ./cmd/devctl
chmod 0755 "$tmp_devd" "$tmp_devctl"
mv -f "$tmp_devd" "$HOME/.local/bin/devd"
mv -f "$tmp_devctl" "$HOME/.local/bin/devctl"

if [[ -n "$CLIENT_ARCH" ]]; then
    tmp_cross="$(mktemp "$HOME/.local/bin/.devctl-cross.XXXXXX")"
    CGO_ENABLED=0 GOOS=linux GOARCH="$CLIENT_ARCH" go build -trimpath -ldflags="$BUILD_LDFLAGS" -o "$tmp_cross" ./cmd/devctl
    chmod 0755 "$tmp_cross"
    mv -f "$tmp_cross" "$HOME/.local/bin/devctl-linux-${CLIENT_ARCH}"
fi

echo "[2/4] Initializing ~/.config/devd/config.json (if absent)..."
if [[ ! -f "$HOME/.config/devd/config.json" ]]; then
    "$HOME/.local/bin/devd" init
fi
if [[ ! -f "$HOME/.config/ripgreprc" ]]; then
    cat > "$HOME/.config/ripgreprc" <<'RGCFG'
# Global ripgrep defaults (non-silent long-line preview; no silent -m match cap)
--max-columns=240
--max-columns-preview
--smart-case
--glob=!.git/
RGCFG
fi

echo "[3/4] Installing and restarting systemd --user devd.service..."
cat > "$HOME/.config/systemd/user/devd.service" <<'UNIT'
[Unit]
Description=devd Workspace Sync and Task Runner
After=network.target

[Service]
Type=simple
ExecStart=%h/.local/bin/devd serve
WorkingDirectory=%h
Restart=always
RestartSec=2
KillMode=process

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable devd.service
systemctl --user restart devd.service
loginctl enable-linger "${USER:-$(id -un)}" 2>/dev/null || true

if [[ -n "$BASE_URL" ]]; then
    out_file="${BUNDLE_OUT:-$HOME/devctl-bundle.tar.gz}"
    echo "[4/4] Exporting client bundle to ${out_file}..."
    bundle_args=(bundle --base-url "$BASE_URL" --out "$out_file")
    [[ -n "$FALLBACK_URLS" ]] && bundle_args+=(--fallback-urls "$FALLBACK_URLS")
    [[ -n "$CLIENT_ARCH" ]] && bundle_args+=(--client-arch "$CLIENT_ARCH")
    "$HOME/.local/bin/devd" "${bundle_args[@]}"
    chmod 0600 "$out_file"
    echo "Done. Client bundle: ${out_file} | Skill template: ${REPO_DIR}/skill/SKILL.md"
else
    echo "[4/4] Skipping bundle export (pass --base-url <https-url> to generate devctl-bundle.tar.gz)."
fi
