#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data/profile /data/state /data/home
rm -f /data/profile/SingletonLock /data/profile/SingletonSocket /data/profile/SingletonCookie \
      /tmp/.X99-lock /tmp/.X11-unix/X99 /tmp/gauto-exit
rm -rf "/data/profile/Default/Service Worker/ScriptCache" "/data/profile/Default/Service Worker/Database"
if [[ -f "/data/profile/Default/Preferences" ]]; then
    sed -i 's/"exit_type":"Crashed"/"exit_type":"Normal"/g; s/"exited_cleanly":false/"exited_cleanly":true/g' "/data/profile/Default/Preferences" 2>/dev/null || true
fi

Xvfb :99 -screen 0 1280x800x24 -ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 &
XVFB_PID=$!
for _ in $(seq 1 20); do
    [[ -S /tmp/.X11-unix/X99 ]] && break
    sleep 0.1
done

openbox >/tmp/openbox.log 2>&1 &
OPENBOX_PID=$!

START_URL="${GAUTO_START_URL:-https://gemini.google.com/app}"
EXT_DIR="${GAUTO_EXT_DIR:-/opt/gauto-ext}"
if [[ -d /data/extensions ]]; then
    for extra_ext in /data/extensions/*; do
        if [[ -f "${extra_ext}/manifest.json" ]]; then
            EXT_DIR="${EXT_DIR},${extra_ext}"
        fi
    done
fi

PROXY_ARGS=()
if [[ -n "${GAUTO_PROXY_URL:-}" ]]; then
    PROXY_ARGS+=(
        "--proxy-server=${GAUTO_PROXY_URL}"
        "--proxy-bypass-list=${GAUTO_PROXY_BYPASS:-127.0.0.1;localhost;[::1];192.168.0.0/16;100.64.0.0/10;*.lan}"
    )
fi

GPU_ARGS=()
if [[ "${GAUTO_DISABLE_GPU:-0}" != "1" && -r /dev/dri/renderD128 && -w /dev/dri/renderD128 ]]; then
    GPU_ARGS+=(
        "--use-gl=angle"
        "--use-angle=gl-egl"
        "--ignore-gpu-blocklist"
        "--enable-gpu-rasterization"
    )
else
    GPU_ARGS+=("--disable-gpu")
fi

chromium \
    "${PROXY_ARGS[@]}" \
    --user-data-dir=/data/profile \
    --password-store=basic \
    --load-extension="${EXT_DIR}" \
    --disable-extensions-except="${EXT_DIR}" \
    --silent-debugger-extension-api \
    --window-size=1280,800 \
    --window-position=0,0 \
    --no-first-run \
    --no-default-browser-check \
    --hide-crash-restore-bubble \
    --disable-quic \
    "${GPU_ARGS[@]}" \
    --num-raster-threads=1 \
    --renderer-process-limit=16 \
    --disable-background-timer-throttling \
    --disable-backgrounding-occluded-windows \
    --disable-renderer-backgrounding \
    --disable-features=DisableLoadExtensionCommandLineSwitch,CalculateNativeWinOcclusion,HttpsUpgrades,DeviceBoundSessions,BoundSessionCredentials \
    --disable-dev-shm-usage \
    "$START_URL" >/tmp/chromium.log 2>&1 &
CHROME_PID=$!

BRIDGE_PID=""
CLEANED=0
cleanup() {
    [[ "$CLEANED" -eq 1 ]] && return
    CLEANED=1
    touch /tmp/gauto-exit
    /opt/gauto/vnc-ctl.sh stop >/dev/null 2>&1 || true
    if [[ -n "${BRIDGE_PID:-}" ]]; then
        kill -TERM "$BRIDGE_PID" 2>/dev/null || true
        wait "$BRIDGE_PID" 2>/dev/null || true
    fi
    kill -TERM "$CHROME_PID" 2>/dev/null || true
    wait "$CHROME_PID" 2>/dev/null || true
    kill -TERM "$OPENBOX_PID" 2>/dev/null || true
    kill -TERM "$XVFB_PID" 2>/dev/null || true
}
trap 'cleanup; exit 0' INT TERM
trap cleanup EXIT

while [[ ! -f /tmp/gauto-exit ]]; do
    if ! kill -0 "$CHROME_PID" 2>/dev/null; then
        break
    fi
    python3 /opt/gauto/bridge.py &
    BRIDGE_PID=$!
    wait -n "$CHROME_PID" "$BRIDGE_PID" || true
    if ! kill -0 "$CHROME_PID" 2>/dev/null; then
        kill -TERM "$BRIDGE_PID" 2>/dev/null || true
        wait "$BRIDGE_PID" || true
        break
    fi
    if [[ ! -f /tmp/gauto-exit ]]; then
        sleep 0.5
    fi
done
