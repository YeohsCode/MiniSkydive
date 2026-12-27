#!/bin/bash
# Native workspace by default. Guest benchmarks must explicitly select --vm.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
root="$PWD"
python="${DESK_PYTHON:-$root/.local/pairenv/bin/python}"
export PYTHONPATH="$root/src:$root/stream_runtime:$root/experiments:$root/experiments/macarena:$root/experiments/macarena/observer_eval"
export NO_PROXY=localhost,127.0.0.1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
if [[ "$(uname -sm)" != "Darwin arm64" || ! -x "$python" ]]; then
    echo "需要 Apple Silicon Mac 和项目 Python 环境，见 DESK.md。未接管个人桌面。" >&2
    exit 2
fi
case "${1:-}" in
    --help|-h)
        echo '启动独立桌面  ./start_app.sh --desk [--hidden] [--model-dir DIR] [--keep-warm]'
        echo '本地打包      ./start_app.sh --desk --package'
        echo '离线核对      ./start_app.sh --desk --verify'
        echo '旧虚拟机实验  ./start_app.sh --vm [--verify-live | --modelbest]'
        echo '个人窗口只读预览选项见 STREAM.md'
        exec "$python" -m skydive_native.session --help ;;
    --service)
        shift
        backend=1 ;;
    *) backend=0 ;;
esac

vm=0
if [[ ${1:-} == --vm ]]; then
    vm=1
    shift
fi
for arg in "$@"; do
    if [[ "$arg" == --vm ]] || [[ $vm == 0 && ( "$arg" == --modelbest || "$arg" == --verify-live ) ]]; then
        echo '本机窗口仅支持本地模型。旧虚拟机实验请使用 ./start_app.sh --vm。' >&2
        exit 2
    fi
done

if [[ $backend == 0 ]]; then
    swift build --package-path app --product MiniSkydiveDesk >&2
    binary="$(swift build --package-path app --show-bin-path)/MiniSkydiveDesk"
    app="$root/app/build/MiniSkydiveDesk.app"
    client="$app/Contents/MacOS/MiniSkydiveDesk"
    if [[ ! -x "$client" || "$binary" -nt "$client" || app/Resources/Desk-Info.plist -nt "$client" || app/Resources/AppIcon.icns -nt "$client" ]]; then
        mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
        cp app/Resources/Desk-Info.plist "$app/Contents/Info.plist"
        cp app/Resources/AppIcon.icns "$app/Contents/Resources/"
        cp "$binary" "$client"
        codesign --force --sign - "$app" >&2
    fi
    codesign --verify --strict "$app"
    case "${1:-}" in
        --package) printf '%s\n' "$app"; exit 0 ;;
        --verify) [[ $# == 1 ]] || exit 2 ;;
        *) if [[ $vm == 1 ]]; then exec "$client" --vm "$@"; fi
           exec /usr/bin/open -g "$app" --args "$@" ;;
    esac
fi

if [[ -z "${VISION_GGUF_HOME:-}" ]]; then
    found=""
    for model in "$HOME"/.lmstudio/models/lmstudio-community/Qwen3.6-35B-A3B-GGUF /Volumes/*/lm-studio/models/lmstudio-community/Qwen3.6-35B-A3B-GGUF; do
        if [[ -f "$model/Qwen3.6-35B-A3B-Q4_K_M.gguf" && -f "$model/mmproj-Qwen3.6-35B-A3B-BF16.gguf" ]]; then
            if [[ -n "$found" ]]; then found=""; break; fi
            found=$model
        fi
    done
    export VISION_GGUF_HOME="$found"
fi
mkdir -p runs/stream-decision
if [[ $vm == 0 ]]; then
    if [[ ! -x runs/stream-decision/worker || experiments/stream_decision/worker.cpp -nt runs/stream-decision/worker ]]; then
        bash experiments/stream_decision/build.sh >&2
    fi
    if [[ $backend == 0 ]]; then
        "$client" --verify-ui "$root/runs/stream-decision/native-shell.png"
        "$python" -c 'from skydive_native import session; print("Checked native panel and local imports without opening a display")'
        exit 0
    fi
    exec "$python" -m skydive_native.session "$@"
fi
mkdir -p .local/macarena-bin
if [[ ! -x .local/macarena-bin/desk-guest || experiments/macarena/guest.swift -nt .local/macarena-bin/desk-guest || start_desk.sh -nt .local/macarena-bin/desk-guest ]]; then
    swiftc -O -DPRIVATE_DESKTOP experiments/macarena/guest.swift -o .local/macarena-bin/desk-guest
    cat > .local/macarena-bin/desk.entitlements <<'ENTITLEMENTS'
<plist version="1.0"><dict><key>com.apple.security.virtualization</key><true/></dict></plist>
ENTITLEMENTS
    codesign -fs - --entitlements .local/macarena-bin/desk.entitlements .local/macarena-bin/desk-guest
fi
codesign --verify --strict .local/macarena-bin/desk-guest
if [[ " $* " != *" --modelbest "* && ( ! -x runs/stream-decision/worker || experiments/stream_decision/worker.cpp -nt runs/stream-decision/worker ) ]]; then
    bash experiments/stream_decision/build.sh >&2
fi
if [[ $backend == 0 ]]; then
    "$client" --vm --verify-ui "$root/runs/stream-decision/desk-shell.png"
    "$python" -c 'from storage import verify,authorized_base; from skydive_desk import session; verify(); authorized_base(); print("Checked UI, runtime and desktop base")'
    exit 0
fi
exec "$python" -m skydive_desk.session "$@"
