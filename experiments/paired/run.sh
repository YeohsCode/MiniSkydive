#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
export UPSTREAM="$(cd "${UPSTREAM:-../MiniSkydive-upstream}" && pwd)"
export PYTHONPATH="$UPSTREAM/src:$PWD/stream_runtime"
export HELLJUMPER_MODELS="${HELLJUMPER_MODELS:-$PWD/.local/models}"
export TOKENIZERS_PARALLELISM=false
if [[ "${1:-}" == reset-calculator ]]; then
  exec .local/pairenv/bin/python -u experiments/paired/reset_calculator.py
fi
exec .local/pairenv/bin/python -u experiments/paired/trial.py "$@"
