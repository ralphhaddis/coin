#!/bin/zsh
set -euo pipefail

COIN_PROJECT="$(cd "$(dirname "$0")" && pwd)"
COIN_BUILD="$(mktemp -d "${TMPDIR:-/private/tmp}/tracker-launcher.XXXXXX")"
COIN_APP="$COIN_BUILD/Coin.app"
COIN_DEST="$HOME/Applications/Coin.app"
COIN_CONTENTS="$COIN_APP/Contents"
COIN_ASSETS="$COIN_BUILD/Assets.xcassets"
COIN_TRASH="$HOME/.Trash"
trap 'rm -rf "$COIN_BUILD"' EXIT

mkdir -p "$COIN_CONTENTS/MacOS" "$COIN_CONTENTS/Resources" "$HOME/Applications"
cp "$COIN_PROJECT/macos/launcher/Info.plist" "$COIN_CONTENTS/Info.plist"
/usr/libexec/PlistBuddy -c "Add :CoinProjectPath string $COIN_PROJECT" "$COIN_CONTENTS/Info.plist"

COIN_ICONSET="$COIN_ASSETS/AppIcon.appiconset"
mkdir -p "$COIN_ICONSET"
cp "$COIN_PROJECT/macos/launcher/AppIcon.appiconset/Contents.json" "$COIN_ICONSET/Contents.json"
for COIN_SIZE in 16 32 64 128 256 512 1024; do
  sips -z "$COIN_SIZE" "$COIN_SIZE" "$COIN_PROJECT/public/app-icon.png" \
    --out "$COIN_ICONSET/icon-${COIN_SIZE}.png" >/dev/null
done
cp "$COIN_ICONSET/icon-32.png" "$COIN_ICONSET/icon-32-1x.png"
cp "$COIN_ICONSET/icon-256.png" "$COIN_ICONSET/icon-256-1x.png"
cp "$COIN_ICONSET/icon-512.png" "$COIN_ICONSET/icon-512-1x.png"
xcrun actool --compile "$COIN_CONTENTS/Resources" --platform macosx \
  --minimum-deployment-target 13.0 --app-icon AppIcon \
  --output-partial-info-plist "$COIN_BUILD/asset-info.plist" "$COIN_ASSETS"

xcrun swiftc -parse-as-library -swift-version 5 \
  "$COIN_PROJECT/macos/launcher/main.swift" \
  -framework AppKit -framework Foundation -framework UserNotifications -framework WebKit \
  -o "$COIN_CONTENTS/MacOS/Coin"

# Also build the optional Apple Foundation Models narrator helper if available.
if [ -f "$COIN_PROJECT/macos/narrator/main.swift" ]; then
  mkdir -p "$COIN_PROJECT/macos/narrator/.build"
  if ! xcrun swiftc -parse-as-library -swift-version 5 \
    "$COIN_PROJECT/macos/narrator/main.swift" \
    -framework Foundation -framework FoundationModels \
    -o "$COIN_PROJECT/macos/narrator/.build/coin-narrator" 2>/dev/null; then
    echo "Note: skipped building coin-narrator (FoundationModels SDK unavailable); deterministic phrasing will be used."
  fi
fi

# Build outside Documents/File Provider folders: those can attach Finder
# metadata that codesign rejects as a resource fork.
xattr -cr "$COIN_APP"
codesign --force --deep --sign - "$COIN_APP"

# Keep the existing Dock path, but replace the Safari web app with this native
# app. Preserve the Safari bundle under a distinct name in case it is needed.
if [ -d "$COIN_DEST" ]; then
  COIN_EXISTING_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$COIN_DEST/Contents/Info.plist" 2>/dev/null || true)"
  if [[ "$COIN_EXISTING_ID" == com.apple.Safari.WebApp.* ]]; then
    COIN_WEB_SHORTCUT="$COIN_TRASH/Coin Safari Shortcut.app"
    if [ -e "$COIN_WEB_SHORTCUT" ]; then
      COIN_WEB_SHORTCUT="$COIN_TRASH/Coin Safari Shortcut $(date +%Y%m%d-%H%M%S).app"
    fi
    mv "$COIN_DEST" "$COIN_WEB_SHORTCUT"
  fi
fi

ditto "$COIN_APP" "$COIN_DEST"
xattr -dr com.apple.FinderInfo "$COIN_DEST" 2>/dev/null || true
xattr -dr com.apple.ResourceFork "$COIN_DEST" 2>/dev/null || true
xattr -cr "$COIN_DEST"
codesign --force --deep --sign - "$COIN_DEST"

echo "Coin is installed at: $COIN_DEST"
