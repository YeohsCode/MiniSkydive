"""Recheck the original route 8–12 event streams without reinterpreting receipts as effects."""

import csv
import hashlib
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path


def require(ok, key):
    if not ok:
        raise ValueError(f"Missing or ambiguous event evidence for {key}")


def index(events):
    # A request can finish after a GUI dispatch. Associate by request number,
    # never by the most recent receipt (which may belong to a previous turn).
    groups = defaultdict(dict)
    current = None
    for e in events:
        kind = e["event"]
        if kind in {"action.emit", "action.result"} and e["data"]["verb"] == "say":
            continue
        if kind == "request":
            current = e["number"]
        if kind in {
            "request",
            "action.emit",
            "dispatch",
            "receipt",
            "action.result",
            "candidate_registered",
            "candidate_fast_dispatch",
            "candidate_verified",
        }:
            key = e.get("request", current)
            require(key and kind not in groups[key], (kind, key))
            groups[key][kind] = e
    return groups


def matched(g):
    """Conservative equivalence for historical single-action episodes."""
    c = g["candidate_fast_dispatch"]
    a = g.get("action.emit", {}).get("data", {})
    d = g.get("dispatch")
    r = g.get("receipt")
    z = g.get("action.result", {}).get("data", {})
    return bool(
        d
        and r
        and z.get("ok")
        and not z.get("simulated")
        and c["request"] == d["request"] == g["request"]["number"]
        and c["candidate_id"] == d["fast_candidate"]
        and c["action_raw"] == a["raw"] == z["raw"]
        and d["verb"] == a["verb"] == z["verb"]
        and a["args"] == z["args"]
        and c["ns"]
        <= g["action.emit"]["ns"]
        <= d["ns"]
        < r["returned"]
        <= r["ns"]
        <= g["action.result"]["ns"]
        and d["frame"] == r["frame"] < r["after"]
    )


def summarize(rows):
    groups = index(rows)
    delays, mismatches = [], []
    proposals = accepted = missing = 0
    for n, g in groups.items():
        if "candidate_registered" in g:
            if "receipt" in g:
                delays.append(
                    (g["candidate_registered"]["ns"] - g["receipt"]["ns"]) / 1e6
                )
            else:
                missing += 1
        if "candidate_fast_dispatch" in g:
            proposals += 1
            if matched(g):
                accepted += 1
            else:
                mismatches.append(n)
    probes = [e["probe_ms"] for e in rows if e["event"] == "state_probe"]
    cancels = Counter(e["reason"] for e in rows if e["event"] == "candidate_cancelled")
    pending = Counter()
    for event in rows:
        if event["event"] == "candidate_registered":
            pending[event["candidate_id"]] += 1
        if event["event"] in {
            "candidate_fast_dispatch",
            "candidate_cancelled",
            "candidate_expired",
        }:
            key = event["candidate_id"]
            require(pending[key] == 1, key)
            pending[key] -= 1
    return (
        dict(
            registered=len(delays) + missing,
            no_parent_receipt=missing,
            registered_by_receipt=sum(d <= 0 for d in delays),
            registered_after_receipt=sum(d > 0 for d in delays),
            fast_responses=proposals,
            matched_receipts=accepted,
            legacy_verified=sum("candidate_verified" in g for g in groups.values()),
            mismatched_requests=" ".join(map(str, mismatches)),
            modal_cancel=cancels["modal_intercepted"],
            superseded=cancels["superseded"],
            other_cancel=sum(cancels.values())
            - cancels["modal_intercepted"]
            - cancels["superseded"],
            expired=sum(e["event"] == "candidate_expired" for e in rows),
            no_terminal_event=sum(pending.values()),
            probes=len(probes),
            probe_ms=round(sum(probes), 2),
        ),
        probes,
        delays,
    )


def verify(path, expected):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    require(f"{digest}  {path}" in expected, path)
    return digest


def prompt_matches(rows):
    """Count the three specific open_app → hotkey examples in 10be027, offline only."""
    examples = {"safari": ["cmd", "shift", "n"], "maps": ["cmd", "f"], "reminders": ["cmd", "n"]}
    groups = index(rows)
    parents = {}
    count = 0
    for group in groups.values():
        command = group.get("action.emit", {}).get("data", {})
        if registered := group.get("candidate_registered"):
            app = command.get("args", {}).get("text", "").casefold()
            parents[registered["candidate_id"]] = examples.get(app) if command.get("verb") == "open_app" else None
        if "candidate_fast_dispatch" in group and matched(group):
            keys = parents.get(group["candidate_fast_dispatch"]["candidate_id"])
            if keys and command["verb"] == "hotkey" and command["args"]["keys"] == keys:
                count += 1
    return count


def historical(root):
    stats, probes, delays = [], [], []
    for route in range(8, 13):
        expected = (root / f"route{route}-evidence.sha256").read_text().splitlines()
        manifest = Path(__file__).resolve().parent.parent / f"route{route}/tasks.json"
        apps = {task["id"][:8]: task["app"] for task in json.loads(manifest.read_text())}
        paths = sorted(root.glob(f"streaming-*-route{route}/events.jsonl"))
        require(len(paths) == 5, route)
        for path in paths:
            digest = verify(path, expected)
            with path.open() as stream:
                events = [
                    json.loads(line)
                    for line in stream
                    if '"event": "source"' not in line
                ]
            summary, times, offsets = summarize(events)
            task = path.parent.name.split("-")[1]
            pair = {}
            for arm in ("baseline", "streaming"):
                score = root / f"{arm}-{task}-route{route}" / "score.json"
                verify(score, expected)
                data = json.loads(score.read_text())
                require(
                    data["config"]["group"] == arm
                    and data["config"]["task"].startswith(task + "-"),
                    score,
                )
                pair[arm + "_s"] = data["seconds"]
                pair[arm + "_score"] = data["official_score"]
            stats.append(dict(route=route, task=task, **pair, **summary, app=apps[task],
                              example_actions=prompt_matches(events), sha256=digest))
            probes.extend(times)
            delays.extend(offsets)
    writer = csv.DictWriter(sys.stdout, fieldnames=list(stats[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(stats)
    for name, values in (("probe_ms", probes), ("registered_minus_receipt_ms", delays)):
        print(name, len(values), statistics.median(values), file=sys.stderr)
    full = [r for r in stats if r["baseline_score"] == r["streaming_score"] == 1]
    # Sensitivity analysis, not a newly selected primary metric. Use frozen
    # task labels rather than inferring application exposure from success.
    named = [r for r in full if any(s in r["app"] for s in ("Safari", "Maps", "Reminders"))]
    for label, group in [
        ("full", full),
        ("matched", [r for r in full if r["matched_receipts"]]),
        ("other", [r for r in full if not r["matched_receipts"]]),
        ("example_apps", named),
        ("exclude_example_apps", [r for r in full if r not in named]),
        ("exclude_example_apps_and_web", [r for r in full if r not in named and "Web" not in r["app"]]),
        ("exclude_direct_repeats", [r for r in full if not r["example_actions"]]),
    ]:
        deltas = [r["streaming_s"] - r["baseline_s"] for r in group]
        print(
            label,
            len(group),
            sum(x < 0 for x in deltas),
            statistics.mean(r["baseline_s"] for r in group),
            statistics.mean(r["streaming_s"] for r in group),
            statistics.median(deltas),
            sum(r["example_actions"] for r in group),
            file=sys.stderr,
        )


if __name__ == "__main__":
    historical(Path("runs/macarena"))
