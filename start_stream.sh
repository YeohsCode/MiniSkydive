#!/bin/bash
# Window client over stdio. --visual-terra explicitly opts in to remote window images.
set -euo pipefail
root="$(cd "$(dirname "$0")" && pwd)"
cd "$root"
python="${STREAM_PYTHON:-$root/.venv/bin/python}"
export PYTHONPATH="$root/src:$root/stream_runtime"
export HELLJUMPER_MODELS="${HELLJUMPER_MODELS:-$root/.local/models}"
for arg in "$@"; do
    if [[ "$arg" == "--execute" ]]; then
        echo "个人窗口仅供只读预览。请用 ./start_app.sh --desk 打开独立桌面。" >&2
        exit 2
    fi
done
if [[ ! -x "$python" ]]; then
    echo "Create the Python 3.12 environment first. See STREAM.md." >&2
    exit 2
fi
case "${1:-}" in
    --help|-h)
        exec "$python" -m skydive_agent.stream_session --help ;;
    --windows)
        exec "$python" -c 'from helljumper.platforms.macos.desktop import windows
for window, name in windows(): print(window.number, name, window.bounds)' ;;
    --fetch)
        shift
        exec "$python" -m helljumper.models.fetch "$@" ;;
esac
swift build --package-path app --product MiniSkydiveApp >&2
bin="$(swift build --package-path app --show-bin-path)"
app="$root/app/build/MiniSkydiveStream.app"
client="$app/Contents/MacOS/MiniSkydive"
if [[ ! -x "$client" || "$bin/MiniSkydiveApp" -nt "$client" || app/Resources/MiniSkydive-Info.plist -nt "$client" ]]; then
    mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
    cp app/Resources/MiniSkydive-Info.plist "$app/Contents/Info.plist"
    /usr/libexec/PlistBuddy -c 'Set :CFBundleIdentifier ai.miniskydive.efficientstream' "$app/Contents/Info.plist"
    cp app/Resources/AppIcon.icns "$app/Contents/Resources/"
    cp "$bin/MiniSkydiveApp" "$client"
    codesign --force --sign - "$app" >&2
fi
exec "$python" -m skydive_agent.stream_session --client "$client" "$@"
