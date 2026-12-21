"""Audit archived measurements. Visual success is reviewed separately in RESULTS.md."""

import json
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).parent
TASKS = json.loads((ROOT / "tasks.json").read_text())
PIN = "19013b5915ab38c379f2b08d48a160fa17e654bd"
REV = "a21fc245c09b9f65e466e5d7b9c08e86eb57f6e1"


def measure(group, case):
    rows = [
        json.loads(line)
        for line in (ROOT / "results" / f"{group}-{case['id']}.jsonl")
        .read_text()
        .splitlines()
    ]

    def events(name):
        return [row for row in rows if row["event"] == name]

    (config,) = events("config")
    assert (
        config["revision"] == PIN
        and config["group"] == group
        and config["case"] == case["id"]
    )
    (begin,) = events("begin")
    (end,) = events("end")
    (review,) = events("blind_read")
    assert review["answer"] and review["ns"] > end["ns"] > begin["ns"]
    assert not any(
        events(k) for k in ("error", "interference", "terra_failure", "blocked")
    )
    assert all(
        r["data"]["simulated"] is False and r["data"]["ok"]
        for r in events("action.result")
    )
    dispatches = events("dispatch")
    assert dispatches and not end["failed"] and end["callback"] > dispatches[-1]["ns"]
    assert end["changed_after"] and end["change"] > dispatches[-1]["ns"]
    assert events("source") and all(
        s["front"] and not s["discontinuity"] for s in events("source")
    )
    assert events("input.accepted")[0]["data"]["text"] == case["task"]
    calls = [r for r in events("terra_start") if r["ns"] < end["ns"]]
    assert (
        calls
        and any(r["images"] > 0 for r in calls)
        and all(r["model"] == config["model"] for r in calls)
    )
    assert config["model"] == "gpt-6.1-terra"
    timings = []
    observations = events("observation")
    if group == "A":
        assert not events("used") and not events("observer") and not observations
    else:
        (observer,) = events("observer")
        assert observer["checkpoint"]["revision"] == REV and observer["bits"] == 4
        assert observations and not events("observation_timeout")
        assert all(q["additional_vision_calls"] == 0 for q in observations)
        assert all(not c["dropped"] for c in events("observer_commit"))
        decisions = [r for r in rows if r["event"] in {"used", "no_note"}]
        assert len(decisions) == len(calls)
        for decision, call in zip(decisions, calls, strict=True):
            assert decision["ns"] <= call["ns"]
        for u in events("used"):
            assert any(
                q["ns"] <= u["ns"]
                and q["finish_reason"] == "eos"
                and all(
                    q[k] == u[k] for k in ("frame", "commit", "generation", "pts_ms")
                )
                for q in observations
            )
        for d in dispatches:
            start = d["ns"]
            req = next(r for r in decisions if r["ns"] > start)
            # Earliest reply tied to a post-dispatch frame, even if incomplete.
            obs = next(o for o in observations if o["callback_ns"] > start)
            timings.append(
                ((req["ns"] - start) / 1e6, (obs["ns"] - start) / 1e6, req["event"])
            )
    return {
        "group": group,
        "task": case["id"],
        "bounds": events("window")[0]["bounds"],
        "initial": begin["initial_digest"],
        "final": end["final_digest"],
        "calls": len(calls),
        "notes": len(events("used")),
        "actions": [r["data"]["raw"] for r in events("action.result")],
        "first": end["first_input"],
        "seconds": end["duration"],
        "status": end["status"],
        "read": review["answer"],
        "timings": timings,
        "start_ns": begin["ns"],
        "review_ns": review["ns"],
    }


if __name__ == "__main__":
    pairs = []
    for task in TASKS:
        a, b = [measure(group, task) for group in ("A", "B")]
        assert a["bounds"] == b["bounds"]
        assert a["final"] == b["final"]
        if a["initial"] != b["initial"]:
            print("Review initial state difference:", task["id"])
        pairs.append((a, b))
        print(json.dumps([a, b], ensure_ascii=False))
    assert max(a["review_ns"] for a, b in pairs) < min(b["start_ns"] for a, b in pairs)
    completed = [
        pair for pair in pairs if all(r["status"] == "completed" for r in pair)
    ]
    for arm in range(2):
        print(
            "AB"[arm],
            "mean seconds on jointly reported completions",
            mean(pair[arm]["seconds"] for pair in completed),
            "mean first input across all",
            mean(pair[arm]["first"] for pair in pairs),
        )
    samples = [t for a, b in pairs for t in b["timings"]]
    print(
        "B hints / requests",
        sum(b["notes"] for a, b in pairs),
        sum(b["calls"] for a, b in pairs),
    )
    print(
        "B hints on next request after dispatch / dispatches",
        sum(t[2] == "used" for t in samples),
        len(samples),
    )
    print(
        "Median request and observation times (ms)",
        *[median(t[i] for t in samples) for i in (0, 1)],
    )
