#!/bin/zsh
COIN_AGENT="$HOME/Library/LaunchAgents/local.coin.app.plist"
COIN_UID="$(id -u)"
launchctl bootout "gui/$COIN_UID" "$COIN_AGENT" 2>/dev/null || true
rm -f "$COIN_AGENT"
echo "Coin login service removed. Project data and statement folders were left in place."
