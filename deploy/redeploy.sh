#!/usr/bin/env bash
# =============================================================================
# Kalshi Scraper Bot - Redeploy Script
# Pulls the latest code from GitHub and restarts the bot.
#
# Usage: sudo bash /opt/kalshi-trading-bot/deploy/redeploy.sh
# =============================================================================

set -euo pipefail

INSTALL_DIR="/opt/kalshi-trading-bot"

echo "[redeploy] Pulling latest code..."
cd "${INSTALL_DIR}"
git fetch origin
git reset --hard origin/main

echo "[redeploy] Installing/updating dependencies..."
"${INSTALL_DIR}/venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt" -q

echo "[redeploy] Fixing file ownership..."
chown -R kalshi:kalshi "${INSTALL_DIR}"

# === CLEANUP: remove old hedger service ===
if systemctl is-active kalshi-hedger &>/dev/null || [[ -f /etc/systemd/system/kalshi-hedger.service ]]; then
    echo "[redeploy] Removing hedger service..."
    systemctl stop kalshi-hedger 2>/dev/null || true
    systemctl disable kalshi-hedger 2>/dev/null || true
    rm -f /etc/systemd/system/kalshi-hedger.service
    systemctl daemon-reload
    echo "[redeploy] Hedger service removed."
fi

echo "[redeploy] Restarting scraper bot..."
systemctl restart kalshi-bot

# === Cross-arb service: install and start if not already present ===
CROSS_ARB_SERVICE=/etc/systemd/system/kalshi-cross-arb.service
if [[ ! -f "${CROSS_ARB_SERVICE}" ]]; then
    echo "[redeploy] Installing kalshi-cross-arb service..."
    cp "${INSTALL_DIR}/deploy/kalshi-cross-arb.service" "${CROSS_ARB_SERVICE}"
    systemctl daemon-reload
    systemctl enable kalshi-cross-arb
    systemctl start kalshi-cross-arb
    echo "[redeploy] kalshi-cross-arb started."
else
    echo "[redeploy] Restarting kalshi-cross-arb..."
    systemctl restart kalshi-cross-arb
fi

echo "[redeploy] Done. Service status:"
systemctl --no-pager status kalshi-bot kalshi-cross-arb
