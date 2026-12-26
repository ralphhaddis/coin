#!/bin/zsh
set -e
COIN_AGENT="$HOME/Library/LaunchAgents/local.coin.bank-sync.plist"
COIN_UID="$(id -u)"
launchctl bootout "gui/$COIN_UID" "$COIN_AGENT" 2>/dev/null || true
rm -f "$COIN_AGENT"
echo "Removed local.coin.bank-sync LaunchAgent."
