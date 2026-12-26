#!/bin/zsh
set -e
COIN_PROJECT="$(cd "$(dirname "$0")" && pwd)"
COIN_AGENT_DIR="$HOME/Library/LaunchAgents"
COIN_AGENT="$COIN_AGENT_DIR/local.coin.bank-sync.plist"
COIN_UID="$(id -u)"

mkdir -p "$COIN_AGENT_DIR" "$COIN_PROJECT/data"
sed "s|__COIN_PROJECT__|$COIN_PROJECT|g" "$COIN_PROJECT/launchd/local.coin.bank-sync.plist" > "$COIN_AGENT"
chmod 644 "$COIN_AGENT"
launchctl bootout "gui/$COIN_UID" "$COIN_AGENT" 2>/dev/null || true
launchctl bootstrap "gui/$COIN_UID" "$COIN_AGENT"

echo "Installed daily Synci bank sync agent (08:00 and 19:00 local time)."
echo "Logs: $COIN_PROJECT/data/bank-sync.{out,err}.log"
echo "Note: if macOS TCC blocks LaunchAgent access to ~/Documents, either grant access or rely on Coin's built-in scheduler when running via ~/Applications/Coin.app."
echo "To remove it: run uninstall_bank_sync.command"
