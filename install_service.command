#!/bin/zsh
set -e
COIN_PROJECT="$(cd "$(dirname "$0")" && pwd)"
COIN_AGENT_DIR="$HOME/Library/LaunchAgents"
COIN_AGENT="$COIN_AGENT_DIR/local.coin.app.plist"
COIN_UID="$(id -u)"

mkdir -p "$COIN_AGENT_DIR" "$COIN_PROJECT/data"
sed "s|__COIN_PROJECT__|$COIN_PROJECT|g" "$COIN_PROJECT/launchd/local.coin.app.plist" > "$COIN_AGENT"
launchctl bootout "gui/$COIN_UID" "$COIN_AGENT" 2>/dev/null || true
launchctl bootstrap "gui/$COIN_UID" "$COIN_AGENT"
launchctl kickstart -k "gui/$COIN_UID/local.coin.app"
for COIN_ATTEMPT in {1..12}; do
  if curl --max-time 1 -fsS -o /dev/null "http://127.0.0.1:8765/"; then
    echo "Coin is installed as a login service. Open http://127.0.0.1:8765 in your browser."
    echo "To stop it: launchctl bootout gui/$COIN_UID $COIN_AGENT"
    echo "To remove it: run uninstall_service.command"
    exit 0
  fi
  sleep 1
done
launchctl bootout "gui/$COIN_UID" "$COIN_AGENT" 2>/dev/null || true
echo "Coin could not start. macOS may be blocking LaunchAgent access to this project in Documents."
echo "Use run_tracker.command in Terminal, or move the project to a folder the agent can read."
exit 1
