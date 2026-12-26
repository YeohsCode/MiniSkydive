#!/bin/bash
# Separate engineering diagnostic. One guest and one local model per invocation.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../../.."
d=experiments/macarena/observer_eval
export UPSTREAM="$(cd ../MiniSkydive-upstream && pwd)"
export HELLJUMPER_MODELS="$PWD/.local/models"
export PYTHONPATH="$PWD/src:$PWD/stream_runtime:$PWD/experiments/macarena:$PWD/experiments/paired"
export NO_PROXY=localhost,127.0.0.1 TOKENIZERS_PARALLELISM=false
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
exec .local/pairenv/bin/python -u "$d/local_eval.py" "$@"
