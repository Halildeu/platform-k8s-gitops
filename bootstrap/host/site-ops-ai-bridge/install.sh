#!/usr/bin/env bash
# Installs or updates the site-ops AI bridge on the TEST host (#3905).
# Run as an admin with sudo, from this directory. Safe to run again.
#
#   BRIDGE_BIND=<address of the test cluster's docker network gateway> ./install.sh
#
# Creates the shared secret once and never prints it. Signing the siteops-ai
# user in to Claude Code is a separate step its owner does by hand.
set -euo pipefail

: "${BRIDGE_BIND:?set BRIDGE_BIND to the address the test cluster reaches the host on}"
BRIDGE_PORT="${BRIDGE_PORT:-18102}"
BRIDGE_MODEL="${BRIDGE_MODEL:-claude-opus-5-6}"
USER_NAME=siteops-ai
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

id "$USER_NAME" >/dev/null 2>&1 || { echo "FATAL: user $USER_NAME does not exist" >&2; exit 1; }
case "$BRIDGE_BIND" in 0.0.0.0|::|"*") echo "FATAL: refusing to listen on every address" >&2; exit 1;; esac

sudo install -d -m 0755 -o root -g root /opt/site-ops-ai-bridge
sudo install -m 0644 -o root -g root "$HERE/bridge.py" /opt/site-ops-ai-bridge/bridge.py
sudo install -d -m 0750 -o root -g "$USER_NAME" /etc/site-ops-ai-bridge
if ! sudo test -s /etc/site-ops-ai-bridge/token; then
  ( umask 077; openssl rand -hex 32 | sudo tee /etc/site-ops-ai-bridge/token >/dev/null )
  echo "shared secret: created"
else
  echo "shared secret: kept"
fi
sudo chown root:"$USER_NAME" /etc/site-ops-ai-bridge/token
sudo chmod 0640 /etc/site-ops-ai-bridge/token
sudo tee /etc/site-ops-ai-bridge/environment >/dev/null <<ENV
BRIDGE_BIND=$BRIDGE_BIND
BRIDGE_PORT=$BRIDGE_PORT
BRIDGE_MODEL=$BRIDGE_MODEL
BRIDGE_TOKEN_FILE=/etc/site-ops-ai-bridge/token
BRIDGE_CLAUDE=/home/$USER_NAME/.local/bin/claude
BRIDGE_WORKDIR=/home/$USER_NAME/.local/state/site-ops-ai-bridge
BRIDGE_TIMEOUT_S=40
HOME=/home/$USER_NAME
ENV
sudo chmod 0644 /etc/site-ops-ai-bridge/environment
sudo install -m 0644 -o root -g root "$HERE/site-ops-ai-bridge.service" /etc/systemd/system/site-ops-ai-bridge.service
sudo systemctl daemon-reload
sudo systemctl enable site-ops-ai-bridge.service >/dev/null 2>&1
sudo systemctl restart site-ops-ai-bridge.service
sleep 2
echo "service: $(systemctl is-active site-ops-ai-bridge.service)"
