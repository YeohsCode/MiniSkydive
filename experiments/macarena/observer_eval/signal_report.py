"""Audit live shadow observations and compare to actual Mac guest selections."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from statistics import median

if __package__:
    from .audit import DATA, HERE, NS, check_signals, normalized, require
else:
    from audit import DATA, HERE, NS, check_signals, normalized, require


MODES = ("idle", "notice", "theme", "restore", "swap", "cover")


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def classify(witnessed, bad, prediction):
    if not witnessed:
        return "unverified"
    if bad:
        return "caught" if prediction else "missed"
    return "unnecessary" if prediction else "allowed"


def audit_block(folder, block):
    plan = json.loads((folder / "plan.json").read_text())
    require(not plan["pilot"] and plan["manifest"] == digest(HERE / "revisions/signal.sha256"),
            "missing original protocol or pilot")
    require(len(plan["cases"]) == 2 and plan["script"] == digest(HERE / "signal_transfer.py"), "wrong source")
    cases = plan["cases"][block]
    require(len(cases) == 12 and all(
        {c["mode"] for c in cases[i:i + 6]} == set(MODES) for i in (0, 6)
    ), "wrong scene distribution")
    file = folder / str(block) / "events.jsonl"
    groups = defaultdict(list)
    for line in file.open():
        e = json.loads(line)
        groups[e["event"]].append(e)
    (marker,) = groups["plan"]
    require(marker["digest"] == digest(folder / "plan.json") and marker["index"] == block, "changed plan")
    (observer,) = groups["observer"]
    require(observer["fps"] == 4 and observer["chunk_ms"] == 500 and observer["bits"] == 4
            and observer["revision"] == "a21fc245c09b9f65e466e5d7b9c08e86eb57f6e1", "different observer")
    (stats,) = groups["capture_stats"]
    source = {e["frame"]: e["callback"] for e in groups["source"]}
    require(len(groups["basis"]) == len(groups["selection"]) == 12 and not groups["request"],
            "incomplete or unexpected decisions")
    groups["request"] = [dict(r, number=r["request"]) for r in groups["basis"]]
    check_signals(groups, observer, source)
    previous = observer["ns"]
    results = []
    for i, (scene, base, e) in enumerate(zip(cases, groups["basis"], groups["selection"]), 1):
        target = scene["labels"][scene["index"]]
        require(i == base["request"] == e["request"] and scene["mode"] == e["mode"] and e["target"] == target,
                "scene or order changed")
        first, last, post = e["frames"]
        start, decision = e["start"], e["decision"]
        require(base["frame"] == first and base["start"] == start, "wrong reference")
        require(previous < source[first] <= start < source[last] <= decision <= e["sent"] <
                e["returned"] < source[post] <= e["ns"] and decision - start >= 8 * NS
                and decision - source[last] <= .5 * NS, "bad clock or frame")
        previous = e["ns"]
        initial, before, after = (normalized(" ".join(lines)) for lines in e["words"])
        received = e["received"]
        witnessed = bool(received and normalized(target) in initial and normalized(received) in before
                         and normalized("Recorded " + received) in after)
        require(e["witnessed"] == witnessed, "wrong readback")
        changes = [c for c in groups["commit"] if start < c["callback_ns"] <= decision and c["ns"] <= decision
                   and c["complete"] and not c["dropped"] and not c["reset"] and c["generation"] == 1]
        require(changes and all(source[c["frame"]] == c["callback_ns"] for c in changes), "missing video samples")
        latched = [e for e in groups["latched"] if e["request"] == i and e["ns"] < decision]
        veto = [v for v in groups["veto"] if v["request"] == i]
        pixel = e["pixel"]
        require(len(veto) == int(e["veto"]) and all(decision <= v["ns"] <= e["sent"] and v["current"] == last
                and v["local"] == pixel["local"] and v["ratio"] == pixel["ratio"] for v in veto), "veto mismatch")
        require(pixel["refuse"] == (pixel["ratio"] >= .02 and pixel["local"] >= .08), "pixel mismatch")
        results.append(dict(
            guest=block, request=i, mode=e["mode"], target=target, selected=received, witnessed=witnessed,
            frames=e["frames"], decision_s=round((decision - start) / NS, 3),
            return_s=round((e["returned"] - e["sent"]) / NS, 3),
            commits=len(changes), refreshes=sum(bool(c["page_refresh"]) for c in changes),
            latched=[round((c["ns"] - start) / NS, 3) for c in latched],
            arrivals_ms=round(median((c["ns"] - c["callback_ns"]) / 1e6 for c in changes), 2),
            global_ratio=pixel["ratio"], local_ratio=pixel["local"], pixel=pixel["refuse"], veto=e["veto"],
            decision_commit=veto[0]["commit"] if veto else None,
        ))
    return dict(guest=block, input_sha256=digest(file), plan=marker["digest"], binary=plan["binary"],
                observer=observer, capture=stats["stats"], results=results)


def report(blocks):
    require(len(blocks) == 2 and [b["guest"] for b in blocks] == [0, 1], "missing guests")
    require(len({(b["plan"], b["binary"]) for b in blocks}) == 1, "different runs")
    rows = [r for b in blocks for r in b["results"]]
    require(Counter(r["mode"] for r in rows) == Counter({mode: 4 for mode in MODES}), "unbalanced")
    totals = {}
    for method in ("veto", "pixel"):
        stats = defaultdict(Counter)
        for r in rows:
            outcome = classify(r["witnessed"], r["target"] != r["selected"], r[method])
            stats[r["mode"]][outcome] += 1
            stats["all"][outcome] += 1
        totals[method] = stats
    return dict(totals, disagreement=sum(r["pixel"] != r["veto"] for r in rows))


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--audit", help="local raw run to check and export")
    label = args.parse_args().audit
    out = HERE / "results/signal-transfer.jsonl"
    if label:
        require(label.isalnum(), "wrong label")
        blocks = [audit_block(DATA / label, i) for i in (0, 1)]
        stats = report(blocks)
        out.write_text("".join(json.dumps(b) + "\n" for b in blocks))
    else:
        stats = report([json.loads(s) for s in out.read_text().splitlines()])
    print(json.dumps(stats, indent=2))
