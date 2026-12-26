#!/bin/bash
# The existing text channel stays separate. Only --visual-terra opts in to
# sending selected window images to the visual main model.
set -euo pipefail
exec "$(dirname "$0")/start_stream.sh" "$@"
