#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
export UPSTREAM="$(cd ../MiniSkydive-upstream && pwd)"
export HELLJUMPER_MODELS="$PWD/.local/models"
export PYTHONPATH="$UPSTREAM/src:$PWD/stream_runtime:$PWD/experiments/paired"
export NO_PROXY=localhost,127.0.0.1
export TOKENIZERS_PARALLELISM=false
exec .local/pairenv/bin/python -u experiments/macarena/trial.py "$@"
