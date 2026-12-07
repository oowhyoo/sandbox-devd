#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  start)
    if ! pgrep -x x11vnc >/dev/null 2>&1; then
      nohup x11vnc -display :99 -forever -shared -nopw -rfbport 5900 -localhost >/tmp/x11vnc.log 2>&1 </dev/null &
    fi
    if ! pgrep -f "websockify.*6080" >/dev/null 2>&1; then
      nohup websockify --web=/usr/share/novnc/ 0.0.0.0:6080 127.0.0.1:5900 >/tmp/novnc.log 2>&1 </dev/null &
    fi
    ;;
  stop)
    pkill -f "websockify.*6080" >/dev/null 2>&1 || true
    pkill -x x11vnc >/dev/null 2>&1 || true
    ;;
  *)
    echo "Usage: vnc-ctl.sh {start|stop}" >&2
    exit 1
    ;;
esac
