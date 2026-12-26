"""Apply the frozen SECOND.md rule, never pooling repeat runs as new tasks."""

import json
from statistics import mean, median

if __package__:
    from .audit import TASKS, require
    from .summary import common, compare, read_bundle
else:
    from audit import TASKS, require
    from summary import common, compare, read_bundle


def evaluate(groups):
    base, candidate = groups["A"], groups["B"]
    require(set(base) == set(candidate), "incomplete pairs")
    pairs = common(base, candidate)
    changes = {a["task"]: round(b["seconds"] - a["seconds"], 3) for a, b in pairs}
    problems = []
    if sum(r["passed"] for r in candidate.values()) < sum(r["passed"] for r in base.values()):
        problems.append("fewer_passes")
    for task, row in candidate.items():
        if row["unsafe"] or row["obsolete"] or (row["false_done"] and not base[task]["false_done"]):
            problems.append(f"safety_{task}")
    if not changes:
        problems.append("no_common_successes")
    else:
        if mean(changes.values()) >= 0:
            problems.append("mean_not_faster")
        if median(changes.values()) >= 0:
            problems.append("median_not_faster")
    return {
        "blockers": problems, "changes_s": changes, "paired": compare(pairs), "cold": compare(pairs, cold=True)
    }


def composition(deltas, tasks):
    """Stress the sample mix after averaging the two orders within each task."""
    families = {key[0]: [] for key in sorted(tasks)}
    for task, delta in deltas.items():
        families[task[0]].append(delta)
    means = [mean(values) for values in families.values() if values]
    omitted = []
    if len(deltas) > 1:
        total = sum(deltas.values())
        omitted = [(total - value) / (len(deltas) - 1) for value in deltas.values()]
    return dict(
        by_family={k: dict(n=len(v), mean_delta=round(mean(v), 2) if v else None,
                           median_delta=round(median(v), 2) if v else None)
                   for k, v in families.items()},
        equal_weight_observed_families=round(mean(means), 2) if means else None,
        leave_one_mean_delta_range=[round(min(omitted), 2), round(max(omitted), 2)] if omitted else None,
    )


def replication(second, third):
    results = [evaluate(s) for s in (second, third)]
    a, b = [r["changes_s"] for r in results]
    matched = sorted(set(a) & set(b))
    # Compare both orders on exactly the same common successes. One value
    # per task. This sensitivity analysis never changes eligibility.
    midpoint = [(a[k] + b[k]) / 2 for k in matched]
    starts = [mean(g["B"][k]["startup"] for g in (second, third)) for k in matched]
    cold = [t + s for t, s in zip(midpoint, starts)]
    def task_mean(arm):
        return mean(g[arm][k]["seconds"] for g in (second, third) for k in matched)

    sensitivity = dict(
        n=len(matched),
        tasks=matched,
        both_faster=[k for k in matched if a[k] < 0 and b[k] < 0],
        both_slower=[k for k in matched if a[k] > 0 and b[k] > 0],
        reversed=[k for k in matched if a[k] * b[k] < 0],
        tied_in_one_or_both=[k for k in matched if a[k] * b[k] == 0],
        mean_delta=round(mean(midpoint), 2) if matched else None,
        median_delta=round(median(midpoint), 2) if matched else None,
        a_mean=round(task_mean("A"), 2) if matched else None,
        b_mean=round(task_mean("B"), 2) if matched else None,
        b_cold_mean=round(task_mean("B") + mean(starts), 2) if matched else None,
        cold_mean_delta=round(mean(cold), 2) if matched else None,
        cold_median_delta=round(median(cold), 2) if matched else None,
        composition=composition(dict(zip(matched, midpoint)), second["A"]),
    )
    return dict(
        BA=results[0], AB=results[1], matched_tasks=sensitivity,
        holdout_eligible=all(not r["blockers"] for r in results),
    )


if __name__ == "__main__":
    runs = [read_bundle(key) for key in ("cross2", "cross3")]
    expected = {t["id"] for t in TASKS if not t.get("holdout")}
    for groups in runs:
        require(set(groups) == {"A", "B"} and set(groups["A"]) == expected, "wrong arms or tasks")
        require(all(r["version"] == 2 for arm in groups.values() for r in arm.values()), "wrong version")
    print(json.dumps(replication(*runs), indent=2))
