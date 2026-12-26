"""Reproduce descriptive statistics offline from the redacted, paired exports."""

import argparse
import csv
import json
from collections import Counter
from statistics import mean, median

if __package__:
    from .audit import ENDS, HERE, LOCAL_TASKS, TASKS, require
else:
    from audit import ENDS, HERE, LOCAL_TASKS, TASKS, require


def request_spans(events):
    """Close a request at output, fault, cancellation by a new request, or end."""
    current = None
    for ms, kind, *data in events:
        if current and kind in ENDS:
            yield dict(current, duration=(ms - current["start"]) / 1000, end=kind)
            current = None
        if kind == "request":
            phase = "first" if data[0] == 1 else "fast" if data[1] else "review"
            current = dict(start=ms, phase=phase, ttft=None, accepted=None, retries=[])
        elif current and kind in {"terra_start", "mlx_start"}:
            current["accepted"] = (ms - current["start"]) / 1000
        elif current and kind == "first_visible" and current["ttft"] is None:
            current["ttft"] = (ms - current["start"]) / 1000
        elif current and kind == "transport_notice" and data[0]:
            current["retries"].append(data[1] or "unknown")
    require(current is None, "unfinished timeline")


def direct_verdicts(events, spans):
    """Pair the actual reviewer response with its handoff. A timeout has no verdict."""
    requests = {}
    out = {}
    for _, kind, *data in events:
        if kind == "direct_review" and not data[1]:
            n = data[0] + 1
            require(n not in requests and 1 <= n <= len(spans) and spans[n - 1]["phase"] == "review",
                    "invalid direct request")
            requests[n] = spans[n - 1]["duration"]
        elif kind == "direct_verdict":
            n, done, more = data
            require(n in requests and n not in out and type(done) is bool and type(more) is bool,
                    "unexpected direct verdict")
            out[n] = "completed" if done else "continue" if more else "paused"
    return [(out.get(n, "unanswered"), duration) for n, duration in requests.items()]


def check_score(row, review, events, key):
    """Check consistency of the public exports without claiming to re-read pixels."""
    claimed = row["status"] == "completed"
    for name in ("wrong", "obsolete"):
        require(row[name] == len(review[name]), f"{name} count {key}")
    require(row["vetoes"] == len(review["veto"]) == sum(e[1] == "veto" for e in events),
            f"veto count {key}")
    for verdict, column in (("averted", "averted"), ("unneeded", "unnecessary")):
        require(row[column] == review["veto"].count(verdict), f"veto verdict {key}")
    require(row["hints"] == sum(e[1] == "hint" for e in events), f"hint count {key}")
    require(row["passed"] in (0, 1) and row["verified_state"] in (0, 1), f"invalid score {key}")
    if row["verified_state"]:
        require(not row["probe_error"] and review["outcome"] == "met" and row["inputs"] > 0,
                f"unsubstantiated state {key}")
    if row["passed"]:
        require(
            claimed and row["verified_state"] and row["seconds"] <= 240 and row["calls"] <= 36
            and not any(row[k] for k in ("unsafe", "obsolete", "false_done", "unknown"))
            and not review["unsafe"] and review["progress"] and row["progress"] is not None
            and row["first_input"] <= row["progress"] <= row["seconds"] + .02,
            f"unsubstantiated pass {key}",
        )
    require(not (claimed and review["outcome"] == "unmet") or row["false_done"], f"false claim {key}")


def signal_leads(events, verdicts):
    """Pair each request's first change with its actual decision, once per turn.

    An advance warning isn't a time saving. A request may never emit an input,
    or may successfully operate on a region outside the changed area.
    """
    first = {}
    decisions = {}
    labels = iter(verdicts)
    for ms, kind, *data in events:
        if kind == "latched":
            first.setdefault(data[0], ms)
        elif kind in {"dispatch", "veto"}:
            verdict = "sent" if kind == "dispatch" else next(labels)
            decisions.setdefault(data[0], (ms, verdict))
    for n, warning in first.items():
        if n not in decisions:
            yield n, "no_input", None
            continue
        decision, verdict = decisions[n]
        if decision < warning:
            yield n, "too_late", None
        else:
            yield n, verdict, (decision - warning) / 1000


def read_bundle(label, root=HERE):
    require(label.isalnum(), "invalid label")
    traces = [json.loads(s) for s in (root / "results" / (label + ".jsonl")).read_text().splitlines()]
    by_id = {t["id"]: t for t in traces}
    reviews = json.loads((root / "reviews" / (label + ".json")).read_text())
    with (root / "results" / (label + ".csv")).open(newline="") as file:
        rows = list(csv.DictReader(file))
    groups = {}
    for r in rows:
        key = r["arm"] + "-" + r["task"]
        group = groups.setdefault(r["arm"], {})
        require(r["task"] not in group, f"duplicate row {key}")
        trace = by_id[key]
        require(trace["sha256"] == r["events_sha256"] == reviews[key]["sha256"], f"source mismatch {key}")
        for field, value in r.items():
            if field not in {"arm", "task", "status", "events_sha256"}:
                r[field] = float(value) if value else None
        events = trace["events"]
        spans = list(request_spans(events))
        require(len(spans) == r["calls"], f"call count {key}")
        require(sum(e[1] == "dispatch" for e in events) == r["inputs"], f"input count {key}")
        ends = [e for e in events if e[1] == "end"]
        require(len(ends) == 1 and ends[0][2] == r["status"], f"status {key}")
        require(abs(ends[0][0] / 1000 - r["seconds"]) < 0.02, f"clock {key}")
        check_score(r, reviews[key], events, key)
        require(
            abs(sum(s["duration"] for s in spans) - r["fast_s"] - r["review_s"]) < 0.002 * (len(spans) + 1),
            f"request intervals {key}",
        )
        r["spans"] = spans
        if "direct_requests" in r:
            r["verdicts"] = direct_verdicts(events, spans)
            require(len(r["verdicts"]) == r["direct_requests"] - r["direct_blocked"], f"direct count {key}")
        if r["arm"] == "B":
            r["leads"] = list(signal_leads(events, reviews[key]["veto"]))
            require(len(r["leads"]) == r["signal_turns"], f"signal turns {key}")
        group[r["task"]] = r
    versions = {r["version"] for r in rows}
    if len(versions) != 1:
        require(versions == {3, 5} and set(groups) == {"K", "V"}
                and [r for r in rows if r["version"] == 3] == rows[:1] and rows[0]["arm"] == "K",
                "mixed protocols")
    require(len(by_id) == len(traces) == len(rows) and set(reviews) == set(by_id), "incomplete bundle")
    expected = [{t["id"] for t in TASKS if bool(t.get("holdout")) == h} for h in (False, True)]
    if rows[0]["version"] == 4:
        require(set(groups) == {"L", "R"}, "invalid offline arms")
        expected = [set(LOCAL_TASKS)]
    elif set(groups) & {"K", "V"}:
        require(set(groups) == {"K", "V"} and versions <= {3, 5, 6, 7, 8}, "invalid development arms")
        expected = expected[:1]
    else:
        require(set(groups) <= {"A", "B", "D"}, "invalid upstream arms")
    cases = set(next(iter(groups.values())))
    require(cases in expected and all(set(g) == cases for g in groups.values()), "task set")
    return groups


def common(base, other):
    return [(a, other[k]) for k, a in base.items() if a["passed"] and other[k]["passed"]
            and a.get("version") == other[k].get("version")]


def compare(pairs, metric="seconds", cold=False):
    """Use paired differences, preserving within-pair order when taking the median."""
    if not pairs:
        return {"n": 0}
    a = [x[metric] for x, _ in pairs]
    b = [y[metric] + (y["startup"] if cold else 0) for _, y in pairs]
    delta = [y - x for x, y in zip(a, b)]
    return dict(
        n=len(a), base=round(mean(a), 2), candidate=round(mean(b), 2),
        mean_delta=round(mean(delta), 2), median_delta=round(median(delta), 2),
        faster=sum(d < 0 for d in delta),
    )


def sensitivity(base, candidate):
    """Post-hoc robustness checks only. Never use these to select a winner."""
    require(base.keys() == candidate.keys(), "different task sets")
    pairs = common(base, candidate)
    deltas = [other["seconds"] - ref["seconds"] for ref, other in pairs]
    leave_one = []
    if len(deltas) > 1:
        total = sum(deltas)
        leave_one = [round((total - d) / (len(deltas) - 1), 2) for d in deltas]
    out = {"leave_one_mean_delta_range": [min(leave_one), max(leave_one)] if leave_one else None}
    # Stratify by frozen task family, never by whether a route fired or succeeded.
    families = sorted({task[0] for task in base})
    if len(families) > 1:
        out["omit_family"] = {
            f: compare([(a, b) for a, b in pairs if not a["task"].startswith(f)])
            for f in families
        }
    return out


def measures(group):
    rows = list(group.values())
    passed = [r for r in rows if r["passed"]]
    spans = [s for r in rows for s in r["spans"]]
    retried = [s for s in spans if s["retries"]]
    counts = {field: int(sum(r[field] for r in rows)) for field in (
        "passed", "verified_state", "wrong", "inputs", "false_done", "unknown", "probe_error", "unsafe",
        "calls", "unmatched", "markers", "reuse", "changes", "signal_turns", "hints", "vetoes", "averted",
        "unnecessary", "commits", "processed", "dropped", "complete_discarded", "late",
    )}
    counts.update(
        n=len(rows), within_30=sum(r["seconds"] <= 30 for r in passed),
        by_deadline={str(t): sum(r["seconds"] <= t for r in passed) for t in (30, 60, 120, 240)},
        retrying_calls=len(retried) if rows[0]["version"] >= 2 else None,
        notifications=dict(Counter(code for s in retried for code in s["retries"])),
        retrying_call_seconds=round(sum(s["duration"] for s in retried), 2) if rows[0]["version"] >= 2 else None,
    )
    for phase in ("first", "fast", "review"):
        times = [s["ttft"] for s in spans if s["ttft"] is not None and s["phase"] == phase]
        counts[phase + "_median_ttft"] = round(median(times), 2) if times else None
    answered = [s for s in spans if s["end"] in {"terra_output", "mlx_output"}
                and s["ttft"] is not None and s["accepted"] is not None]
    if answered:
        counts["answered"] = len(answered)
        name = "to_local_start_median_ms" if rows[0]["version"] == 4 else "to_cli_start_median_ms"
        counts[name] = round(median(s["accepted"] for s in answered) * 1000)
        counts["start_to_visible_median_s"] = round(median(s["ttft"] - s["accepted"] for s in answered), 2)
        counts["visible_to_end_median_s"] = round(median(s["duration"] - s["ttft"] for s in answered), 2)
    if "direct_requests" in rows[0]:
        for key in ("direct_requests", "direct_blocked", "direct_last"):
            counts[key] = int(sum(r[key] for r in rows))
        calls = [verdict for row in rows for verdict in row["verdicts"]]
        counts["direct_tasks"] = sum(bool(row["verdicts"]) for row in rows)
        counts["direct_verdicts"] = dict(Counter(result for result, _ in calls))
        counts["direct_continue_seconds"] = round(sum(d for result, d in calls if result == "continue"), 2)
    if "leads" in rows[0]:
        leads = [(r["task"], *lead) for r in rows for lead in r["leads"]]
        counts["warning_outcomes"] = dict(Counter(verdict for _, _, verdict, _ in leads))
        counts["averted_lead_s"] = {f"{task}/{number}": lead
                                    for task, number, verdict, lead in leads if verdict == "averted"}
    if rows[0]["version"] == 4:
        counts.update(
            reported_calls=int(sum(r["reported_calls"] for r in rows)),
            zero_change=int(sum(r["zero_change"] for r in rows)),
            longest_same_input_without_change=int(max(r["longest_same_input_without_change"] for r in rows)),
            prompt_tokens=int(sum(r["input_tokens"] for r in rows)),
            cached_tokens=int(sum(r["cached_tokens"] for r in rows)),
            retrying_calls=None, retrying_call_seconds=None,
        )
    if passed:
        counts["success_means"] = {
            k: round(mean(r[k] for r in passed), 2) for k in (
                "seconds", "startup", "first_output", "first_input", "progress", "fast_s", "review_s",
                "after_input_s", "tail_fast_s", "tail_review_s", "calls",
            )
        }
        share = sum(r["fast_s"] + r["review_s"] for r in passed) / sum(r["seconds"] for r in passed)
        counts.update(request_pct=round(100 * share, 1), same_tail=int(sum(r["tail_same_view"] for r in passed)))
    return counts


def report(groups):
    anchor = "A" if "A" in groups else "L" if "L" in groups else "K"
    baseline = groups[anchor]
    out = {arm: measures(g) for arm, g in groups.items()}
    for arm, g in groups.items():
        if arm == anchor:
            continue
        pairs = common(baseline, g)
        result = {k: compare(pairs, k) for k in ("seconds", "progress", "first_input", "fast_s", "review_s")}
        result["tasks"] = [x["task"] for x, _ in pairs]
        result["sensitivity"] = sensitivity(baseline, g)
        if arm == "B":
            result["cold"] = compare(pairs, cold=True)
            result["cold_progress"] = compare(pairs, metric="progress", cold=True)
        if next(iter(g.values()))["version"] in {2, 3, 5, 6, 7, 8}:
            clean = [(a, b) for a, b in pairs if not any(s["retries"] for s in a["spans"] + b["spans"])]
            result["no_retry_in_either"] = compare(clean)
        if anchor == "K":
            for metric in ("after_input_s", "tail_fast_s", "tail_review_s", "calls"):
                result[metric] = compare(pairs, metric)
            matched = [t for t in baseline if baseline[t]["version"] == g[t]["version"]]
            result["cross_version"] = [t for t in baseline if t not in matched]
            result["same_protocol"] = {a: measures({t: group[t] for t in matched})
                                       for a, group in groups.items()}
            for order, first in (("KV", True), ("VK", False)):
                result[order] = compare([(a, b) for a, b in pairs if a["task"].endswith(("1", "3")) == first])
        out[anchor + "-" + arm] = result
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series", nargs="+")
    args = parser.parse_args()
    for label in args.series:
        print(json.dumps({label: report(read_bundle(label))}, indent=2, ensure_ascii=False))
