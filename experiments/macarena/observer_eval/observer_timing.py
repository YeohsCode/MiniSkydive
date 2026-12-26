"""Estimate *upper bounds* for B from capture/commit timestamps, with no pixels."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from statistics import median, quantiles

if __package__:
    from .audit import DATA, NS, require
    from .summary import read_bundle
else:
    from audit import DATA, NS, require
    from summary import read_bundle


def opportunity(previous, current, seen, source):
    """Could any refresh fall between two consecutive model views and be fresh?

    Ignore resets after publication, queue cancellations and pixel thresholds.
    This *overestimates* the number of possible hints. Local timestamps are
    logged just before the hint check. Never infer an action from a refresh.
    """
    if current["frame"] is None:
        return "no_attachment"
    if previous is None or previous["frame"] is None:
        return "no_prior_attachment"
    start, end = source[previous["frame"]], source[current["frame"]]
    if start >= end:
        return "no_new_view"
    if current["ns"] - end > 0.5 * NS:
        return "old_view"
    changes = [t for t in seen if start < t <= end]
    if not changes:
        return "no_refresh_in_interval"
    if current["ns"] - max(changes) > 2.5 * NS:
        return "refresh_expired"
    return "possible_before_pixel_check"


def measure(series):
    results = read_bundle(series)["B"]
    spans = defaultdict(list)
    groups = Counter()
    turns = {}
    for key, row in results.items():
        payload = (DATA / series / ("B-" + key) / "events.jsonl").read_bytes()
        require(hashlib.sha256(payload).hexdigest() == row["events_sha256"], "source mismatch")
        raw = [json.loads(s) for s in payload.splitlines()]
        source = {r["frame"]: r["callback"] for r in raw if r["event"] == "source"}
        begin = next(r["ns"] for r in raw if r["event"] == "begin")
        seen, hints, windows = [], [], {}
        previous = None
        for r in raw:
            event = r["event"]
            if event == "end":
                break
            if event == "commit" and r["commit"] is not None:
                if r["page_refresh"] and r["complete"] and not r["dropped"] and not r["reset"]:
                    seen.append(r["callback_ns"])
                if r["ns"] >= begin:
                    spans["seal"].append((r["sealed_ns"] - r["callback_ns"]) / 1e6)
                    spans["arrival"].append((r["ns"] - r["callback_ns"]) / 1e6)
                    for name in ("queue", "encode", "comparison", "commit", "update"):
                        spans[name].append(r[name + "_ms"])
            elif event == "request":
                windows[r["number"]] = opportunity(previous, r, seen, source)
                previous = r
            elif event == "hint":
                hints.append(r["request"])
        require(len(hints) == row["hints"], "hint count mismatch")
        require(all(windows[n] == "possible_before_pixel_check" for n in hints), "unexplained hint")
        groups.update(windows.values())
        turns[key] = {"windows": list(windows.values()), "hints": hints}
    require(len(spans["arrival"]) == sum(r["commits"] for r in results.values()), "commit count mismatch")
    return {
        "series": series,
        "commits": len(spans["arrival"]),
        "ms": {k: {"p50": round(median(v), 1), "p95": round(quantiles(v, n=20, method="inclusive")[-1], 1)}
               for k, v in spans.items()},
        "at_request": dict(groups),
        "by_task": turns,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series")
    print(json.dumps(measure(parser.parse_args().series), indent=2))
