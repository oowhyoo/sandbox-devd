#!/usr/bin/env bash
set -euo pipefail

STAMP="/tmp/vnc-last-active"

vnc_running() {
  pgrep -x x11vnc >/dev/null 2>&1 || pgrep -f "websockify.*6080" >/dev/null 2>&1
}

vnc_has_client() {
  awk '$4 == "01" && ($2 ~ /:17C0$/ || $2 ~ /:170C$/) { found=1; exit 0 } END { exit !found }' \
    /proc/net/tcp /proc/net/tcp6 2>/dev/null
}

case "${1:-}" in
  start)
    if ! pgrep -x x11vnc >/dev/null 2>&1; then
      nohup x11vnc -display :99 -forever -shared -nopw -rfbport 5900 -localhost >/tmp/x11vnc.log 2>&1 </dev/null &
    fi
    if ! pgrep -f "websockify.*6080" >/dev/null 2>&1; then
      nohup websockify --web=/usr/share/novnc/ 0.0.0.0:6080 127.0.0.1:5900 >/tmp/novnc.log 2>&1 </dev/null &
    fi
    touch "$STAMP"
    ;;
  stop)
    pkill -f "websockify.*6080" >/dev/null 2>&1 || true
    pkill -x x11vnc >/dev/null 2>&1 || true
    rm -f "$STAMP"
    ;;
  idle-stop)
    max_idle="${2:-900}"
    if ! vnc_running; then
      rm -f "$STAMP"
      echo "inactive"
      exit 0
    fi
    if vnc_has_client; then
      touch "$STAMP"
      echo "active"
      exit 0
    fi
    now="$(date +%s)"
    ref="$STAMP"
    [[ -f "$ref" ]] || ref="/tmp/x11vnc.log"
    last_ts="$(stat -c %Y "$ref" 2>/dev/null || echo 0)"
    if (( now - last_ts >= max_idle )); then
      pkill -f "websockify.*6080" >/dev/null 2>&1 || true
      pkill -x x11vnc >/dev/null 2>&1 || true
      rm -f "$STAMP"
      echo "stopped"
    else
      echo "idle"
    fi
    ;;
  *)
    echo "Usage: vnc-ctl.sh {start|stop|idle-stop [max_idle_sec]}" >&2
    exit 1
    ;;
esac
