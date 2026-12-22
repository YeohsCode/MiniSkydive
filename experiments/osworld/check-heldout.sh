#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
hj="$(cd ../helljumper && pwd)"
export PYTHONPATH="$PWD/.local/osworld-extra:$hj:$hj/src"
exec "$hj/.local/all/bin/python" experiments/osworld/heldout.py --check
