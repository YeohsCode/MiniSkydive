#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
export UPSTREAM="$(cd ../MiniSkydive-upstream && pwd)"
export HELLJUMPER_MODELS="$PWD/.local/models"
export PYTHONPATH="$UPSTREAM/src:$PWD/stream_runtime:$PWD/experiments/paired"
export TOKENIZERS_PARALLELISM=false
exec .local/pairenv/bin/python experiments/macarena/check.py
