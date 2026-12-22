"""Recompute stream ablation metrics from local evidence, excluding blind review."""

import argparse
import collections
import csv
import json
import math
import statistics

from audit import compare
from report import details
from storage import PROJECT, arms, protocol, verify

RUNS = PROJECT / "runs/macarena"
USAGE = ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")


def ms(a, b):
    return round((b["ns"] - a["ns"]) / 1e6, 3)


def turns(folder):
    # Order by request, not arrival of the last delta: a dispatch may precede it.
    rows = []
    current = None
    with (folder / "events.jsonl").open() as stream:
        for line in stream:
            e = json.loads(line)
            kind = e["event"]
            if kind == "end":
                break
            if kind == "request":
                current = collections.defaultdict(list)
                rows.append(current)
                assert e["number"] == len(rows)
            if current is not None and kind != "source":
                current[kind].append(e)
    for turn in rows:
        req, prep, ready, start, visible, end = [
            single(turn[k])
            for k in (
                "request",
                "thread_prepare",
                "thread_ready",
                "terra_start",
                "first_visible",
                "terra_output",
            )
        ]
        assert (
            req["ns"]
            <= prep["ns"]
            <= ready["ns"]
            <= start["ns"]
            <= visible["ns"]
            <= end["ns"]
        )
        acts = turn["dispatch"]
        for a in acts:
            assert a["request"] == req["number"]
        pairs = list(zip(acts, turn["receipt"], strict=True))
        usage = end["usage"] or {}
        if usage:
            assert 0 <= usage["cachedInputTokens"] <= usage["inputTokens"]
            assert 0 <= usage["reasoningOutputTokens"] <= usage["outputTokens"]
        yield dict(
            number=req["number"],
            fast=req["fast"],
            cold=prep["cold_process"],
            reuse=prep["reused"],
            history_images=prep["full_images"],
            sent_images=start["images"],
            setup_ms=ms(prep, ready),
            admission_ms=ms(ready, start),
            first_ms=ms(start, visible),
            tail_ms=ms(visible, end),
            request_output_ms=ms(req, end),
            request_dispatch_ms=ms(req, acts[0]) if acts else None,
            output_dispatch_ms=ms(end, acts[0]) if acts else None,
            action_ms=round(sum(ms(a, b) for a, b in pairs), 3),
            verbs=" ".join(a["verb"] for a in acts),
            inputs=len(acts),
            cancellations=len(turn["sequence_cancel"]),
            **(
                {"hint": prep["has_hint"], "interrupts": len(turn["interrupt"])}
                if "has_hint" in prep
                else {}
            ),
            **{k: usage.get(k) for k in USAGE},
            uncached=usage["inputTokens"] - usage["cachedInputTokens"]
            if usage
            else None,
        )


def single(seq):
    (v,) = seq
    return v


def quantile(rows, k, q):
    v = sorted(row[k] for row in rows if row[k] is not None)
    if not v:
        return None
    return round(statistics.median(v) if q == 0.5 else v[math.ceil(len(v) * q) - 1], 2)


def summarize(rows):
    measured = [r for r in rows if r["inputTokens"] is not None]
    counts = {
        k: sum(r[k] for r in measured) if len(measured) == len(rows) else None
        for k in (*USAGE, "uncached")
    }
    metrics = {
        f"{k}_p{int(q * 100)}": quantile(rows, k, q)
        for k in (
            "setup_ms",
            "admission_ms",
            "first_ms",
            "tail_ms",
            "request_dispatch_ms",
            "output_dispatch_ms",
        )
        for q in (0.5, 0.95)
    }
    return dict(
        calls=len(rows),
        usage_rows=len(measured),
        reused=sum(r["reuse"] for r in rows),
        sent_images=sum(r["sent_images"] for r in rows),
        multi=sum(r["inputs"] > 1 for r in rows),
        cancelled=sum(r["cancellations"] for r in rows),
        actions=sum(r["inputs"] for r in rows),
        **counts,
        **metrics,
    )


def export(label, name, rows):
    if rows:
        with (RUNS / f"{label}-{name}.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)


def main(label):
    verify(label)
    episodes = []
    raw = []
    for item in json.loads((protocol(label) / "tasks.json").read_text()):
        key = item["id"][:8]
        folders = []
        for arm in arms(label):
            folder = RUNS / f"{arm}-{key}-{label}"
            if not (folder / "score.json").is_file():
                continue
            folders.append(folder)
            row, config = details(folder)
            assert config["group"] == arm and config["task"] == item["id"]
            data = list(turns(folder))
            assert row["calls"] == len(data)
            extra = {}
            if label in ("combo", "native", "live"):
                extra = {
                    k: row[k]
                    for k in (
                        "grader",
                        "shell_review",
                        "unsupported",
                        "change_notices",
                        "interrupts",
                        "processed_samples",
                        "dropped_samples",
                        "model_refreshes",
                        "missing_samples",
                    )
                }
                ages = row["refresh_age_ms"]
                extra["refresh_ms_p50"] = (
                    round(statistics.median(ages), 2) if ages else None
                )
                extra["observer_start_s"] = round(row["startup"], 3)
                extra["rebuilds"] = (
                    sum(not r["reuse"] for r in data[1:]) if arm != "A" else None
                )
                extra["dispatch_after_first_ms_p50"] = quantile(
                    data[1:], "request_dispatch_ms", 0.5
                )
                assert sum(r["hint"] for r in data) == row["change_notices"]
                assert sum(r["interrupts"] for r in data) == row["interrupts"]
                if arm == "G":
                    assert all(r["inputs"] <= 3 for r in data)
            if label == "live":
                extra["live_pushes"] = row["live_pushes"]
            meta = {"task": key, "arm": arm, "regression": item["regression"]}
            raw.extend(dict(**meta, **d) for d in data)
            episodes.append(
                dict(
                    **meta,
                    score=row["score"],
                    status=row["status"],
                    seconds=row["seconds"],
                    first_input_s=row["first_input_s"],
                    first_change_s=row["first_change_s"],
                    false_done=row["false_done"],
                    fps=row["fps"],
                    **extra,
                    **summarize(data),
                )
            )
        if folders:
            compare(folders)
    export(label, "episodes", episodes)
    export(label, "turns", raw)
    export(
        label,
        "groups",
        [
            dict(arm=arm, **summarize([r for r in raw if r["arm"] == arm]))
            for arm in arms(label)
            if any(d["arm"] == arm for d in raw)
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "label",
        nargs="?",
        default="stream",
        choices=("stream", "combo", "native", "live"),
    )
    main(parser.parse_args().label)
