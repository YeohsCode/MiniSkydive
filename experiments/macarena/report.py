"""Summarize independently audited guest episodes, including incomplete batches."""

import collections
import json
import sys

from audit import check
from storage import PROJECT, arms, protocol


def details(folder):
    row, config = check(folder)
    data = collections.defaultdict(list)
    with (folder / "events.jsonl").open() as file:
        for line in file:
            item = json.loads(line)
            data[item["event"]].append(item)
    start = data["clock"][0]["ns"]
    finish = data["end"][0]["ns"]
    sources = [e for e in data["source"] if start <= e["ns"] <= finish]
    row["fps"] = round(len(sources) * 1e9 / (finish - start), 2)
    row["first_change_s"] = next(
        (round((e["ns"] - start) / 1e9, 2) for e in data["receipt"] if e["change"] > 0),
        None,
    )
    notes = {o["commit"]: o["text"] for o in data["observation"]}
    row["used_notes"] = [notes[u["commit"]] for u in data["used"] if "ratio" not in u]
    row["change_notices"] = sum("ratio" in u for u in data["used"])
    row["elapsed"] = data["end"][0]["seconds"]
    row["terra_s"] = sum(
        (end["ns"] - begin["ns"]) / 1e9
        for begin, end in zip(
            data["terra_start"][: len(data["terra_output"]) - 1],
            data["terra_output"][: len(data["terra_output"]) - 1],
            strict=True,
        )
    )
    row["startup"] = data["observer"][0]["startup"] if data["observer"] else 0
    # Count queued samples, including idle spans. An observer gap records a
    # dropped count but no frames. These aren't lost host capture callbacks.
    commits = data["observer_commit"]
    row["processed_samples"] = sum(len(c["frames"] or []) for c in commits)
    accounted = row["processed_samples"] + row["dropped_samples"]
    row["queue_drop_fraction"] = (
        row["dropped_samples"] / accounted if accounted else None
    )
    callbacks = {e["frame"]: e["callback"] for e in data["source"]}
    ages = [(c["ns"] - callbacks[c["frame"]]) / 1e6 for c in commits if c["refresh"]]
    row["model_refreshes"] = len(ages)
    row["refresh_age_ms"] = ages
    row["over_2500_ms_at_commit"] = sum(ms > 2500 for ms in ages)
    row["refreshes"] = len(data["refresh"])
    row["observation_timeouts"] = len(data["observation_timeout"])
    row["observations"] = len(data["observation"])
    row["recorded_resets"] = dict(
        collections.Counter(e["reset"] for e in data["observer_commit"] if e["reset"])
    )
    row["steps"] = [e["data"]["raw"] for e in data["action.emit"]]
    return row, config


def report(label, directory):
    if not label.isalnum():
        raise ValueError("Invalid batch")
    common = None
    for task in json.loads((protocol(label) / "tasks.json").read_text()):
        key = task["id"][:8]
        for arm in arms(label):
            folder = directory / f"{arm}-{key}-{label}"
            audit = folder / "audit.jsonl"
            if not audit.exists() or not audit.stat().st_size:
                continue
            row, config = details(folder)
            if task["id"] != config["task"] or arm != config["group"]:
                raise ValueError(folder)
            comparable = {
                k: v
                for k, v in config.items()
                if k not in ("task", "group", "observer", "scheduler")
            }
            if common is not None and common != comparable:
                raise ValueError("Inconsistent batch configuration")
            common = comparable
            yield row


if __name__ == "__main__":
    for result in report(sys.argv[1], PROJECT / "runs/macarena"):
        print(json.dumps(result, ensure_ascii=False))
