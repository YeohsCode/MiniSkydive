#!/bin/bash
# Never run on the host. Runs only in the disposable guest over SSH.
set -eu
test "$(id -un)" = admin
test "$(sysctl -n kern.hv_vmm_present)" = 1
test "$(sysctl -n hw.model | cut -c1-14)" = 'VirtualMac' || [[ "$(sysctl -n hw.model)" = VirtualMac* ]]
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$HOME/vm_files"
for candidate in /opt/homebrew/Caskroom/miniconda/base/envs/server/bin/python "$HOME/miniconda3/envs/server/bin/python" /opt/homebrew/bin/python3 /opt/homebrew/Caskroom/miniconda/base/bin/python; do
    if test -x "$candidate" && "$candidate" -c 'import flask,pyautogui;print(pyautogui.size())'; then
        py="$candidate"; break
    fi
done
if [ -z "${py:-}" ]; then
    /opt/homebrew/bin/python3 -m venv --system-site-packages "$HOME/.arena"
    py="$HOME/.arena/bin/python"
    "$py" -m pip install --disable-pip-version-check flask==3.1.2 pyautogui==0.9.54
fi
export PATH="$(dirname "$py"):$PATH"
if ! test -x "$(dirname "$py")/python"; then
    mkdir -p "$HOME/vm_files/tools"
    ln -sf "$py" "$HOME/vm_files/tools/python"
    export PATH="$HOME/vm_files/tools:$PATH"
fi
export ARENA_GUEST=1
cd "$HOME/vm_files/server"
exec "$py" -u service.py "$1"
