#!/bin/sh
# ===========================================================
#  WorkBuddy proxy - restart (LAN mode)
#
#  Stop only the Python service launched from this installation.
#  Both flat packages and backend/ source checkouts use absolute script paths.
#
#  Usage: ./restart-wb-proxy.sh [port] [api-key]
#         (both optional, forwarded to the LAN launcher)
# ===========================================================

set -u

HERE=$(cd -P "$(dirname "$0")" && pwd) || exit 1
if [ ! -f "$HERE/backend/wb_proxy.py" ] && [ ! -f "$HERE/wb_proxy.py" ]; then
  echo "[ERROR] No proxy entry point in this installation."
  exit 1
fi

# Escape the literal installation path for the extended regex used by pkill.
ROOT_RE=$(printf '%s' "$HERE" | sed 's/[][\\.^$*+?(){}|]/\\&/g') || exit 1
MATCH="^(.*/)?[Pp]ython([0-9.]+)?( -X utf8)?( -u)? $ROOT_RE/(backend/)?wb_(proxy|upgrade)\.py( |$)"

echo "Stopping the proxy in this folder ..."
pkill -f "$MATCH" 2>/dev/null || true
sleep 1
if pgrep -f "$MATCH" >/dev/null 2>&1; then
  echo "[ERROR] The previous proxy is still running. Close it before restarting."
  exit 1
fi

echo "Starting LAN mode ..."
exec "$HERE/start-wb-proxy-lan.sh" "$@"
