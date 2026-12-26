"""Replay only the scheduling window of the historical state reads. No actions."""

import csv
import json
import sys
from collections import Counter
from pathlib import Path
from statistics import median

if __package__:
    from .recheck import index, matched, require, verify
else:
    from recheck import index, matched, require, verify


def opportunities(events):
    """Forecast within a single task, with no task labels or future observations."""
    groups = index(events)
    observations, gaps, registrations = [], [], {}
    for event in events:
        if event["event"] == "candidate_registered":
            registrations[event["candidate_id"]] = event
        if event["event"] != "state_probe":
            continue
        n = event["request"]
        reg = registrations[event["candidate_id"]]
        group = groups[reg["request"]]
        ready = group.get("action.result")
        receipt = group.get("receipt")
        request = groups[n]["request"]
        require(reg["ns"] <= request["ns"] <= event["ns"], n)
        gap = None
        # Precomputation cannot begin until the candidate is known AND
        # there is an affirmative parent receipt with a subsequent frame.
        if n != reg["request"] + 1:
            decision = "later_request"
        elif not (ready and ready["data"]["ok"] and not ready["data"].get("simulated")
                  and receipt and receipt["after"] > receipt["frame"]):
            decision = "no_parent_evidence"
        else:
            start = max(ready["ns"], receipt["ns"], reg["ns"])
            gap = max(0, request["ns"] - start) / 1e6
            if len(gaps) < 3:
                decision = "observe"
            elif median(gaps) < median(observations):
                decision = "insufficient_time"
            else:
                decision = "prepare"
        # The future probe length is used for evaluation only.
        cost = event["probe_ms"]
        require(0 <= cost <= (event["ns"] - request["ns"]) / 1e6 + 1, "invalid probe duration")
        fast = "candidate_fast_dispatch" in groups[n]
        yield dict(
            request=n, decision=decision, gap_ms=None if gap is None else round(gap, 2),
            cost_ms=cost, overlap_ceiling_ms=round(min(cost, gap or 0), 2),
            fits=int(gap is not None and cost <= gap), modal=int(event["modal_visible"]),
            fast_response=int(fast), matched_receipt=int(fast and matched(groups[n])),
        )
        if gap is not None:
            gaps.append(gap)
            observations.append(cost)


def main(root):
    rows = []
    tasks = 0
    for route in range(8, 13):
        expected = (root / f"route{route}-evidence.sha256").read_text().splitlines()
        paths = sorted(root.glob(f"streaming-*-route{route}/events.jsonl"))
        require(len(paths) == 5, route)
        for path in paths:
            verify(path, expected)
            tasks += 1
            with path.open() as stream:
                events = [json.loads(s) for s in stream if '"event": "source"' not in s]
            for row in opportunities(events):
                rows.append(dict(route=route, task=path.parent.name.split("-")[1], **row))
    out = csv.DictWriter(sys.stdout, fieldnames=rows[0].keys(), lineterminator="\n")
    out.writeheader()
    out.writerows(rows)
    print(Counter(r["decision"] for r in rows), file=sys.stderr)
    for strategy in ("eligible", "prepare"):
        eligible = [r for r in rows if r["gap_ms"] is not None
                    and (strategy == "eligible" or r["decision"] == "prepare")]
        print(strategy, len(eligible), "fit", sum(r["fits"] for r in eligible),
              "per_task_ceiling_ms", round(sum(r["overlap_ceiling_ms"] for r in eligible) / tasks, 2),
              "modal", sum(r["modal"] for r in eligible), file=sys.stderr)


if __name__ == "__main__":
    main(Path("runs/macarena"))
