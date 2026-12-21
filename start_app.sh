#!/bin/bash
# Local stream fork. No server, tunnel, saved API token or remote screenshot mode.
set -euo pipefail
exec "$(dirname "$0")/start_stream.sh" "$@"
