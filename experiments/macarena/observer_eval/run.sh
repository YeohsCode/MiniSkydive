#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/../../.."
export UPSTREAM="$(cd ../MiniSkydive-upstream && pwd)"
export HELLJUMPER_MODELS="$PWD/.local/models"
export PYTHONPATH="$UPSTREAM/src:$PWD/stream_runtime:$PWD/experiments/macarena:$PWD/experiments/paired:$PWD/experiments/macarena/observer_eval"
export NO_PROXY=localhost,127.0.0.1 TOKENIZERS_PARALLELISM=false
exec .local/pairenv/bin/python -u "$@"
