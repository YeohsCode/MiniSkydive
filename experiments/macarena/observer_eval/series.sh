#!/bin/bash
# A foreground test process. Each episode gets its own interpreter and VM clone.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../../.."
here=experiments/macarena/observer_eval
arm="${1:?arm A, B or D}"
label="${2:?a unique alphanumeric series name}"
shift 2
[[ "$arm" =~ ^[ABD]$ && "$label" =~ ^[a-zA-Z0-9]+$ && $# -ge 1 ]]
shasum -a 256 -c "$here"/frozen.sha256 >/dev/null
for key in "$@"; do
    [[ "$key" =~ ^[NWXH][1-6]$ ]]
    echo "$(date -u) Running $label $arm $key"
    "$here"/run.sh "$here"/bench.py "$arm" "$key" "$label"
done
