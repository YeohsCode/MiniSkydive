#!/bin/bash
# A desktop is independent by default. Existing window previews remain available.
set -euo pipefail
if [[ "${SKIP_APP:-0}" == 1 && $# == 0 ]]; then
    exit 0
fi
if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
    exec "$(dirname "$0")/start_desk.sh" --help
fi
if [[ $# == 0 || "${1:-}" == "--desk" ]]; then
    if [[ $# -gt 0 ]]; then shift; fi
    exec "$(dirname "$0")/start_desk.sh" "$@"
fi
exec "$(dirname "$0")/start_stream.sh" "$@"
