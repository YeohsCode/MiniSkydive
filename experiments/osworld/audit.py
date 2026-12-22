"""Check real OSWorld results against the host's dispatch and observer records."""

import argparse
import itertools
import json
from pathlib import Path

from launch import PIN
from preflight import inspect


def lines(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def audit(folder):
    report = json.loads((folder / "score/run.json").read_text())
    (row,) = report["episodes"]
    key = row["task_id"]
    task = next(item for item in inspect(key) if item["task"] == key)
    assert task["assets"] == "verified"
    assert report["release"] == task["release"]
    assert report["task_sha256"][key] == task["task_sha256"]
    evidence = folder / "score" / key
    assert (
        row["score"] is not None
        and float((evidence / "result.txt").read_text()) == row["score"]
    )
    assert row["completed"] == (row["termination"] == "done" and row["score"] == 1)
    assert row["budget"] == {"seconds": 900, "steps": 200, "decision_calls": 16}
    events = lines(folder / "events.jsonl")

    def all_of(event):
        return [r for r in events if r["event"] == event]

    def one(event):
        (result,) = all_of(event)
        return result

    cfg = one("config")
    assert (
        cfg["group"] in ("A", "B") and report["system"] == "MiniSkydive-" + cfg["group"]
    )
    assert cfg["revision"] == PIN and cfg["task"] == key
    assert cfg["model"] == "gpt-6.1-terra"
    begin, end = one("begin"), one("end")
    source = all_of("source")
    assert [s["frame"] for s in source] == list(range(1, row["frames"] + 1))
    assert all(b["callback"] > a["callback"] for a, b in itertools.pairwise(source))
    assert not all_of("terra_failure") and not all_of("error")
    calls = [c for c in all_of("terra_start") if c["ns"] < end["ns"]]
    assert len(calls) == end["calls"] <= 16 and calls[0]["images"] > 0
    assert all(c["model"] == cfg["model"] for c in calls)
    assert one("blind_read")["answer"] and one("review_begin")["ns"] > end["ns"]
    actions = lines(evidence / "actions.jsonl")
    issued = [r for r in actions if "action" in r and r["action"] != "DONE"]
    executed = [r for r in all_of("receipt") if r["status"] == "executed"]
    assert [r["frame"] for r in issued] == [r["frame"] for r in executed]
    for r, a in zip(executed, issued, strict=True):
        after = source[r["after"] - 1]
        assert after["ack"] == a["frame"] and after["callback"] > a["step_returned_ns"]
    if cfg["group"] == "A":
        assert not any(
            all_of(k)
            for k in ("observer", "observer_commit", "used", "interrupt", "observation")
        )
    else:
        observer = one("observer")
        assert (
            observer["bits"] == 4
            and observer["checkpoint"]["revision"]
            == "a21fc245c09b9f65e466e5d7b9c08e86eb57f6e1"
        )
        commits = all_of("observer_commit")
        assert commits and all_of("observation")
        assert all(o["additional_vision_calls"] == 0 for o in all_of("observation"))
        for u in all_of("used"):
            assert any(
                o["commit"] == u["commit"]
                and o["frame"] == u["frame"]
                and o["finish_reason"] == "eos"
                and o["ns"] <= u["ns"]
                for o in all_of("observation")
            )
        for flag in all_of("refresh"):
            assert flag["source"] < flag["frame"] <= flag["latest"]
            assert any(
                c["commit"] == flag["commit"]
                and c["refresh"]
                and c["frame"] == flag["frame"]
                for c in commits
            )
        for veto in all_of("interrupt"):
            assert any(
                flag["request"] == veto["request"]
                and flag["invalidated"]
                and flag["ns"] < veto["ns"]
                for flag in all_of("refresh")
            )
    summary = {
        "group": cfg["group"],
        "task": key,
        "score": row["score"],
        "termination": row["termination"],
        "status": end["status"],
        "host_seconds": round(row["elapsed_s"], 3),
        "runtime_seconds": round((end["ns"] - begin["ns"]) / 1e9, 3),
        "first_guest_input_seconds": round(issued[0]["issued_s"], 3)
        if issued
        else None,
        "actions": len(issued),
        "host_target_changed": sum(
            r.get("rejected") == "target_changed" for r in actions
        ),
        "guest_step_seconds": round(
            sum(a["returned_s"] - a["issued_s"] for a in issued), 3
        ),
        "fps": round(
            (len(source) - 1) * 1000 / (source[-1]["pts"] - source[0]["pts"]), 3
        ),
        "max_frame_gap_ms": max(
            b["pts"] - a["pts"] for a, b in itertools.pairwise(source)
        ),
        "waits": sum(r["data"]["verb"] == "wait" for r in all_of("action.result")),
        "observer_startup_s": round(one("observer")["startup"], 3)
        if cfg["group"] == "B"
        else None,
        "refreshes": sum(bool(c["refresh"]) for c in all_of("observer_commit")),
        "invalidated": sum(r["invalidated"] for r in all_of("refresh")),
        "review_logged_ns": one("blind_read")["ns"],
        "begin_ns": begin["ns"],
        "ack_with_change": sum(r["visible_change"] for r in executed),
        "frames": len(source),
        "model_calls": len(calls),
        "hints": len(all_of("used")),
        "interrupts": len(all_of("interrupt")),
        "gaps_over_1_5s": sum(
            b["pts"] - a["pts"] > 1500 for a, b in itertools.pairwise(source)
        ),
        "dropped": sum(x["dropped"] for x in all_of("observer_commit")),
        "initial": source[0]["digest"],
        "review": one("blind_read")["answer"],
    }
    return summary, row, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("a", type=Path)
    parser.add_argument("b", type=Path, nargs="?")
    args = parser.parse_args()
    a, ra, ha = audit(args.a)
    assert a["group"] == "A"
    print(json.dumps(a, ensure_ascii=False))
    if args.b:
        b, rb, hb = audit(args.b)
        assert b["group"] == "B"
        assert a["review_logged_ns"] < b["begin_ns"]
        for filename in ("host.py", "docker_boot.py", "local_site.py", "display.py"):
            rel = f"benchmarks/osworld/{filename}"
            assert (
                ha["host_provenance"]["source_sha256"][rel]
                == hb["host_provenance"]["source_sha256"][rel]
            )
        for k in (
            "task_id",
            "snapshot",
            "instruction_sha256",
            "environment",
            "permissions",
            "budget",
        ):
            assert ra[k] == rb[k], k
        for k in ("task_sha256", "runtime_code_sha256", "evaluator_sha256"):
            assert ha[k] == hb[k], k
        print(json.dumps(b, ensure_ascii=False))
        print("Matching initial frame:", a["initial"] == b["initial"])
