#!/usr/bin/env bash
# Deterministic local release: build devd/devctl, refresh existing recovery bundle binary in-place, and fast-restart devd.service.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

BASE_VER="${DEVD_BASE_VER:-0.4.3}"
SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
DIRTY="$(git status --porcelain 2>/dev/null | head -n 1 || true)"
VER="${BASE_VER}+${SHA}${DIRTY:+-dirty}"

echo "[deploy] Building ${VER} ..."
mkdir -p "$HOME/.local/bin"
tmp_devd="$(mktemp "$HOME/.local/bin/.devd.XXXXXX")"
tmp_ctl="$(mktemp "$HOME/.local/bin/.devctl.XXXXXX")"
go build -trimpath -ldflags "-s -w -X devd/internal/clientembed.ServerVersion=${VER}" -o "$tmp_devd" ./cmd/devd
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "-s -w -X main.clientVersion=${VER}" -o "$tmp_ctl" ./cmd/devctl
chmod 0755 "$tmp_devd" "$tmp_ctl"
cp -f "$tmp_ctl" "${tmp_ctl}.amd64"
chmod 0755 "${tmp_ctl}.amd64"
mv -f "$tmp_devd" "$HOME/.local/bin/devd"
mv -f "$tmp_ctl" "$HOME/.local/bin/devctl"
mv -f "${tmp_ctl}.amd64" "$HOME/.local/bin/devctl-linux-amd64"

BUNDLE_PATH="${DEVD_RECOVERY_BUNDLE:-$HOME/backups/devd/devctl-sandbox-bundle.tar.gz}"
if [[ -f "$BUNDLE_PATH" ]]; then
    tmp_bdir="$(mktemp -d -p "$(dirname "$BUNDLE_PATH")" .bundle-upd.XXXXXX)"
    chmod 0700 "$tmp_bdir"
    trap 'rm -rf "$tmp_bdir"' EXIT
    tar -xzf "$BUNDLE_PATH" -C "$tmp_bdir"
    if [[ -d "$tmp_bdir/devctl-bundle" ]]; then
        install -m 0700 "$HOME/.local/bin/devctl-linux-amd64" "$tmp_bdir/devctl-bundle/devctl"
        tar -czf "$tmp_bdir/new.tar.gz" -C "$tmp_bdir" devctl-bundle
        chmod 0600 "$tmp_bdir/new.tar.gz"
        mv -f "$tmp_bdir/new.tar.gz" "$BUNDLE_PATH"
        echo "[deploy] Refreshed devctl binary in ${BUNDLE_PATH} (token preserved)"
    fi
    rm -rf "$tmp_bdir"
    trap - EXIT
fi

unit_name="devd-restart-$(date +%s)"
systemd-run --user --unit="$unit_name" --timer-property=AccuracySec=100ms --on-active=300ms systemctl --user restart devd.service >/dev/null
echo "[deploy] Scheduled ${unit_name}.timer -> devd.service (${VER})"
