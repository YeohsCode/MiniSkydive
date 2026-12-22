"""Audit completed waits against the upstream runtime's action timestamps."""

import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = HERE.parents[2] / "runs/macarena"


def waits(events):
    previous_request = None
    last_push = None
    start = None
    for event in events:
        kind, ns = event["event"], event["ns"]
        if kind == "request":
            previous_request = ns
        elif kind == "live_push":
            last_push = ns
        elif kind == "action.emit" and event["data"]["verb"] == "wait":
            start = event
        elif kind == "action.result" and event["data"]["verb"] == "wait":
            data = event["data"]
            if (
                start is None
                or data["step"] != start["data"]["step"]
                or previous_request is None
            ):
                raise ValueError("Unmatched wait result")
            duration = data["elapsed_ms"]
            requested = max(50, min(2500, int(data["args"].get("ms", 500))))
            yield {
                "step": data["step"],
                "requested_ms": requested,
                "elapsed_ms": duration,
                "push_before": last_push is not None
                and previous_request <= last_push < start["ns"],
                "push_during": last_push is not None and start["ns"] <= last_push <= ns,
                "delta_ms": round(requested - duration, 2),
            }
            start = None


def main():
    writer = None
    for task in json.loads((HERE / "tasks.json").read_text()):
        key = task["id"][:8]
        for arm in "ADH":
            directory = RUNS / f"{arm}-{key}-live"
            if not (directory / "score.json").exists():
                continue
            with (directory / "events.jsonl").open() as log:
                for wait in waits(map(json.loads, log)):
                    row = dict(task=key, arm=arm, **wait)
                    if writer is None:
                        writer = csv.DictWriter(
                            sys.stdout, fieldnames=list(row), lineterminator="\n"
                        )
                        writer.writeheader()
                    writer.writerow(row)


if __name__ == "__main__":
    main()
