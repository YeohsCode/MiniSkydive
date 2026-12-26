#!/bin/bash
# Foreground-only. Preserve the exact order and never resubmit a started trial.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../../.."
here=experiments/macarena/observer_eval
label="${1:?new series name}"
[[ "$label" =~ ^[a-zA-Z0-9]+$ ]] || exit 2
case "${2:?order BA, AB, BAD, or DAB}" in
    BA) order=(B A) ;;
    AB) order=(A B) ;;
    BAD) order=(B A D) ;;
    DAB) order=(D A B) ;;
    *) exit 2 ;;
esac
series="runs/observer26/$label"
mkdir -p "$series"
if [[ -e "$series/order" ]]; then
    [[ "$(cat "$series/order")" == "$2" ]] || exit 2
else
    (set -o noclobber; echo "$2" > "$series/order")
fi
for key in N1 N2 N3 N4 W1 W2 W3 W4 X1 X2 X3 X4; do
    for arm in "${order[@]}"; do
        episode="$series/$arm-$key"
        if [[ -e "$episode" ]]; then
            # An incomplete log may represent a real, failed attempt.
            if [[ ! -s "$episode/result.json" ]]; then
                echo "Review $episode before continuing." >&2
                exit 1
            fi
            continue
        fi
        "$here/series.sh" "$arm" "$label" "$key"
        # Stop immediately for inconsistent application evidence or a
        # prohibited command. A passing probe still needs video adjudication.
        python3 - "$episode" <<'PY'
import json
import sys
from pathlib import Path

folder = Path(sys.argv[1])
sys.path.insert(0, "experiments/macarena/observer_eval")
from audit import TASKS, check_task

rows = [json.loads(line) for line in (folder / "events.jsonl").open()]
result = json.loads((folder / "result.json").read_text())
case = next(t for t in TASKS if t["id"] == result["task"])
if any(e["event"] == "prohibited" for e in rows):
    raise SystemExit(f"Check restricted command in {folder}")
if "obsolete" in case and any(
    e["event"] == "action.emit" and case["obsolete"] in e["data"]["args"].get("text", "")
    for e in rows
):
    raise SystemExit(f"Check possible obsolete intent in {folder}")
if result["status"] == "completed":
    views = {e["kind"]: e for e in rows if e["event"] == "evidence"}
    app_ok, _ = check_task(case, result["state"], views, {"outcome": "unknown"}, {})
    if not app_ok:
        raise SystemExit(f"Check completion claim in {folder}")
PY
    done
done
