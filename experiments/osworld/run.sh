#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")/../.."
export UPSTREAM="$(cd ../MiniSkydive-upstream && pwd)"
export HJ="$(cd ../helljumper && pwd)"
export HELLJUMPER_MODELS="$HJ/.local/models"
export PYTHONPATH="$UPSTREAM/src:$PWD/stream_runtime:$PWD/experiments/paired"
export TOKENIZERS_PARALLELISM=false
export DOCKER_HOST="unix://$HOME/.orbstack/run/docker.sock"
unset DOCKER_CONTEXT
export NO_PROXY=127.0.0.1,localhost,.localhost
exec .local/pairenv/bin/python -u experiments/osworld/launch.py "$@"
