#!/bin/bash
# Exactly the frozen five, in order. No retries of scored episodes.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
here=experiments/macarena
dir=runs/macarena
label=${1:?Unique batch label}
[[ "$label" =~ ^(authorized|first|changes|stream|combo|native|live|route7|route8|route9|route10|route11|route12)$ ]]
[[ $# == 1 || ( $# == 2 && "$label" == changes && "$2" == --supplement-c ) ]]
mkdir -p "$dir"
shasum -a 256 -c "$here/frozen.sha256"
manifest=$here/tasks.json
arms=(A B C)
if [[ "$label" == stream || "$label" == combo || "$label" == native || "$label" == live || "$label" == route7 || "$label" == route8 || "$label" == route9 || "$label" == route10 || "$label" == route11 || "$label" == route12 ]]; then
    manifest=$here/$label/tasks.json
    shasum -a 256 -c "$here/$label/frozen.sha256"
fi
if [[ "$label" == changes ]]; then
    shasum -a 256 -c "$here/second/frozen.sha256"
    manifest=$here/second/tasks.json
    arms=(A B)
    if [[ ${2:-} == --supplement-c ]]; then
        shasum -a 256 -c "$here/second/supplement.sha256"
        arms=(C)
    fi
fi
ARENA_BATCH="$label" CHECK_WEIGHTS=1 "$here/preflight.sh"
root="${ARENA_STORAGE:-/Volumes/Andrew ek 4T/MiniSkydive/MacArena}"
while [ ! -s "$root/.transfer/verified" ];do sleep 15;done
.local/arenaenv/bin/python -u "$here/storage.py" --convert
"$here/build.sh"
index=0
for k in $(.local/arenaenv/bin/python -c 'import json,sys;print(" ".join(x["id"][:8] for x in json.load(open(sys.argv[1]))))' "$manifest"); do
    if [[ "$label" == route7 || "$label" == route8 || "$label" == route9 || "$label" == route10 || "$label" == route11 || "$label" == route12 ]]; then
        arms=(baseline streaming)
    elif [[ "$label" == live ]]; then
        arms=(A D H)
    elif [[ "$label" == native ]]; then
        arms=(A D F)
    elif [[ "$label" == combo ]]; then
        arms=(A D F G)
        if ((index % 2)); then arms=(A D G F); fi
        index=$((index + 1))
    elif [[ "$label" == stream ]]; then
        arms=(A D E)
        if ((index % 2)); then arms=(A E D); fi
        index=$((index + 1))
    fi
    folders=()
    if [[ ${2:-} == --supplement-c ]]; then
        folders=("$dir/A-$k-$label" "$dir/B-$k-$label")
        .local/arenaenv/bin/python "$here/audit.py" "${folders[@]}" >/dev/null
    fi
    for arm in "${arms[@]}";do
        folder="$dir/$arm-$k-$label"
        echo "$(date) $folder"
        if [ ! -s "$folder/score.json" ]; then
            if [ -e "$folder" ]; then
                echo "Inspect incomplete episode $folder"
                exit 1
            fi
            "$here/run.sh" "$arm" "$k" "$label"
        fi
        folders+=("$folder")
        .local/arenaenv/bin/python "$here/audit.py" "${folders[@]}" >"$folder/audit.jsonl"
    done
done
date
