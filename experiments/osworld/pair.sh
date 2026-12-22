#!/bin/bash
# Sequential only. A host/setup failure or missing audit evidence must stop the pair.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
task=${1:?OSWorld task number}
label=${2:?New alphanumeric run label}
here=experiments/osworld
dir=runs/osworld
shasum -a 256 -c "$here/protocol.sha256"
a="$dir/A-$task-$label"
b="$dir/B-$task-$label"
test ! -e "$a" && test ! -e "$b" || exit 2
"$here/run.sh" A "$task" "$label"
.local/pairenv/bin/python "$here/audit.py" "$a" | tee "$a/audit.log"
"$here/run.sh" B "$task" "$label"
.local/pairenv/bin/python "$here/audit.py" "$a" "$b" | tee "$b/audit.log"
.local/pairenv/bin/python ../helljumper/benchmarks/osworld/compare.py "$a/score/run.json" "$b/score/run.json" --suite all --task "$task" | tee "$b/comparison.json"
.local/pairenv/bin/python "$here/archive.py" "$task" "$label"
