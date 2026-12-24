#!/bin/bash
# Build MiniSkydive.app into app/build/ and register the local Python brain path.
set -eu
cd "$(dirname "$0")/.."
ROOT="$(cd .. && pwd)"

CONFIG="${SKYDIVE_CONFIG:-release}"
SIGN_ID="${SKYDIVE_SIGN_ID:-}"
OUT="${SKYDIVE_BUNDLE_OUT:-build}"
if [[ -f "$OUT/.miniskydive-pinned" ]]; then
  echo "Refusing to replace a pinned local client. Use its signed build or set SKYDIVE_BUNDLE_OUT to a separate directory." >&2
  exit 1
fi

mkdir -p "$OUT"
stage="$(mktemp -d "$PWD/$OUT/.bundle.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
build_with_swiftpm() {
  echo "==> Building MiniSkydiveApp with SwiftPM ($CONFIG)"
  swift build -c "$CONFIG" --product MiniSkydiveApp &&
    BIN="$(swift build -c "$CONFIG" --show-bin-path)"
}

if [[ ${SKYDIVE_USE_SWIFTC:-0} != 1 ]] && build_with_swiftpm 2>"$stage/swiftpm.log"; then
  cat "$stage/swiftpm.log" >&2
else
  if [[ -s "$stage/swiftpm.log" ]]; then
    if grep -q '^dyld\[' "$stage/swiftpm.log"; then
      echo "==> SwiftPM failed to load (dyld). Falling back to the Swift compiler." >&2
    else
      cat "$stage/swiftpm.log" >&2
    fi
  fi
  echo "==> Building MiniSkydiveApp with swiftc ($CONFIG)"
  BIN="$stage"
  target="$(uname -m)-apple-macosx14.0"
  SDKROOT="$(xcrun --show-sdk-path)"
  # CLT can have a newer, incompatible beta SDK next to its supported SDK.
  # Use the toolchain's default symlink if xcrun selected that newer SDK.
  default_sdk="$(dirname "$SDKROOT")/MacOSX.sdk"
  if [[ -d "$default_sdk" && ! "$SDKROOT" -ef "$default_sdk" ]] &&
     ! swiftc -sdk "$SDKROOT" -target "$target" -typecheck - </dev/null >/dev/null 2>&1; then
    SDKROOT="$default_sdk"
  fi
  export SDKROOT
  flags=(-sdk "$SDKROOT" -target "$target" -swift-version 5 -I "$BIN")
  if [[ "$CONFIG" == debug ]]; then
    flags+=(-Onone -g -D DEBUG)
  else
    flags+=(-O)
  fi
  shopt -s nullglob
  for module in MiniSkydiveKit; do
    echo "==> Compiling $module"
    swiftc "${flags[@]}" -module-name "$module" -parse-as-library \
      -emit-module -emit-module-path "$BIN/$module.swiftmodule" \
      -emit-library -static -o "$BIN/lib$module.a" Sources/"$module"/*/*.swift
  done
  swiftc "${flags[@]}" -module-name MiniSkydiveApp Sources/MiniSkydiveApp/*.swift \
    -L "$BIN" -lMiniSkydiveKit -framework ScreenCaptureKit \
    -framework AVFoundation -framework ApplicationServices -framework AppKit \
    -framework Carbon -framework Security -framework Metal -framework MetalKit \
    -framework QuartzCore -framework CoreText -framework NaturalLanguage -o "$BIN/MiniSkydiveApp"
fi

APP="$OUT/MiniSkydive.app"
rm -rf "$APP" "$OUT/Skydive-Agent.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN/MiniSkydiveApp" "$APP/Contents/MacOS/MiniSkydive"
cp "Resources/MiniSkydive-Info.plist" "$APP/Contents/Info.plist"
if [ ! -f "Resources/AppIcon.icns" ] && [ -x "$ROOT/.venv/bin/python" ]; then
  "$ROOT/.venv/bin/python" "scripts/make_icon.py"
fi
if [ -f "Resources/AppIcon.icns" ]; then
  cp "Resources/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
fi
if [ -f "Resources/BrandMark.png" ]; then
  cp "Resources/BrandMark.png" "$APP/Contents/Resources/BrandMark.png"
fi
printf 'APPL????' > "$APP/Contents/PkgInfo"

case "$SIGN_ID" in
  ""|"-"|"Skydive-Agent Dev") timestamp=--timestamp=none ;;
  *) timestamp=--timestamp ;;
esac
codesign --force --options runtime "$timestamp" --entitlements "Resources/MiniSkydive.entitlements" --sign "${SIGN_ID:--}" "$APP"
codesign --verify --strict "$APP"
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# Register the project root & venv Python so MiniSkydive.app always finds its brain
SUPPORT_DIR="${SKYDIVE_SUPPORT_DIR:-$HOME/Library/Application Support/Skydive-Agent}"
mkdir -p "$SUPPORT_DIR"
cat > "$SUPPORT_DIR/brain.json" <<JSON
{
  "python": "$ROOT/.venv/bin/python",
  "root": "$ROOT"
}
JSON

echo "==> done: $ROOT/app/$APP"
echo "    registered brain: $ROOT/.venv/bin/python"
