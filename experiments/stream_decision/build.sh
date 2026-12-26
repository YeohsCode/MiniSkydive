#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
out=runs/stream-decision
mkdir -p "$out"
clang++ -std=c++17 -Wall -Wextra -Werror -O3 experiments/stream_decision/worker.cpp \
    $(pkg-config --cflags --libs llama ggml) -lmtmd -o "$out/worker"
