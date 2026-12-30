#!/bin/zsh
# Install com.smartbaby.mac-server as a system-level LaunchDaemon so it auto-starts
# after a power outage even before GUI login.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
TARGET_USER="${SUDO_USER:-$USER}"
UID_NUM="$(id -u "${TARGET_USER}")"
PLIST_TEMPLATE="${SCRIPT_DIR}/com.smartbaby.mac-server.plist.example"
AGENT_DST="/Users/${TARGET_USER}/Library/LaunchAgents/com.smartbaby.mac-server.plist"
DAEMON_DST="/Library/LaunchDaemons/com.smartbaby.mac-server.plist"
TMP_PLIST="$(mktemp)"
trap 'rm -f "${TMP_PLIST}"' EXIT

sed -e "s|&lt;YOUR_MAC_USER&gt;|${TARGET_USER}|g" \
    -e "s|&lt;PROJECT_DIR&gt;|${PROJECT_DIR}|g" \
    "${PLIST_TEMPLATE}" > "${TMP_PLIST}"

echo "[1/4] Stopping legacy user LaunchAgent (if loaded)..."
launchctl bootout "gui/${UID_NUM}/com.smartbaby.mac-server" 2>/dev/null || true
rm -f "${AGENT_DST}"

echo "[2/4] Installing system LaunchDaemon to ${DAEMON_DST} (user=${TARGET_USER}, project=${PROJECT_DIR})..."
sudo launchctl bootout system/com.smartbaby.mac-server 2>/dev/null || true
sudo cp "${TMP_PLIST}" "${DAEMON_DST}"
sudo chown root:wheel "${DAEMON_DST}"
sudo chmod 644 "${DAEMON_DST}"

echo "[3/4] Bootstrapping system LaunchDaemon..."
sudo launchctl bootstrap system "${DAEMON_DST}"

echo "[4/4] Waiting for http://127.0.0.1:8900/health ..."
for i in $(seq 1 20); do
  if curl -s http://127.0.0.1:8900/health | grep -q '"status":"ok"'; then
    echo "SUCCESS: mac_server is running as a system LaunchDaemon!"
    curl -s http://127.0.0.1:8900/health; echo ""
    exit 0
  fi
  sleep 1
done

echo "WARNING: health check did not report ok within 20s; check /Users/${TARGET_USER}/Library/Logs/smartbaby-mac-server.err.log"
exit 1
