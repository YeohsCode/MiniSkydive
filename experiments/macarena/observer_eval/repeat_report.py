"""Audit identical consecutive inputs without estimating hypothetical time savings."""

import csv
import hashlib
import json
from itertools import groupby

if __package__:
    from .audit import HERE, DATA, PROJECT, require
else:
    from audit import HERE, DATA, PROJECT, require


def runs(events):
    """Use actual dispatch and receipt pairs, even if review occurred in between."""
    candidate = pending = None
    observed = []
    reviews = 0
    for row in events:
        kind = row["event"]
        if kind == "action.emit":
            candidate = row["data"]
        if kind == "reflection.json":
            reviews += 1
        if kind == "dispatch":
            require(candidate and row["verb"] == candidate["verb"] and pending is None, "unmatched dispatch")
            pending = (candidate["verb"], candidate["args"], reviews)
            candidate = None
        if kind == "receipt":
            require(pending and 0 <= row["change"] <= 1, "unmatched receipt")
            observed.append((*pending, row["change"] == 0))
            pending = None
    require(pending is None, "missing receipt")
    for key, items in groupby(observed, lambda x: x[:2]):
        sequence = list(items)
        if len(sequence) > 1:
            yield dict(verb=key[0], consecutive=len(sequence), zero_change=sum(x[-1] for x in sequence),
                       across_review=sequence[0][2] != sequence[-1][2])


def episodes(series):
    with (HERE / "results" / (series + ".csv")).open() as table:
        for row in csv.DictReader(table):
            name = row["arm"] + "-" + row["task"]
            path = DATA / series.removesuffix("-partial") / name / "events.jsonl"
            raw = path.read_bytes()
            require(hashlib.sha256(raw).hexdigest() == row["events_sha256"], "evidence changed")
            events = (json.loads(s) for s in raw.splitlines() if b'"event": "source"' not in s)
            yield dict(series=series, run=name, sequences=list(runs(events)))


def legacy():
    for path in sorted((PROJECT / "runs").glob("local_qwen3vl4b*ppt_20261225_*/events.jsonl")):
        raw = path.read_bytes()
        events = list(map(json.loads, raw.splitlines()))
        clicks = [(item["args"], item["error"].split(":")[0], e["ts"])
                  for e in events if e["kind"] == "fast_action" for item in e["results"]
                  if item["verb"] == "click_ax" and not item["ok"]]
        spans = []
        for key, group in groupby(clicks, lambda x: x[:2]):
            items = list(group)
            if len(items) >= 2:
                spans.append(dict(same_failed_target=len(items), reason=key[1],
                                  first=round(items[0][2] - events[0]["ts"], 3),
                                  last=round(items[-1][2] - events[0]["ts"], 3)))
        yield dict(run=path.parent.name, failed_ax=len(clicks), sequences=spans,
                   sha256=hashlib.sha256(raw).hexdigest())


if __name__ == "__main__":
    summary = {}
    for series in ("main1", "cross2", "cross3", "offline-partial"):
        all_rows = list(episodes(series))
        summary[series] = dict(episodes=len(all_rows), repeated=[e for e in all_rows if e["sequences"]])
    summary["legacy_local_slides"] = list(legacy())
    print(json.dumps(summary, indent=2))
