"""Audit live sequence and official scores. The additional visible check is separate."""

import ast
import collections
import itertools
import json
import re
import sys
from pathlib import Path

from storage import REVISION, UP_REV, arms, verify


def spotlight_shell(results):
    """Flag a successful Spotlight shell launch for manual protocol review."""
    completed = [
        e["data"] for e in results if e["data"]["ok"] and not e["data"].get("simulated")
    ]
    for hotkey, entry, submit in zip(
        completed, completed[1:], completed[2:], strict=False
    ):
        if (
            hotkey["verb"] == "hotkey"
            and set(hotkey["args"]["keys"]) in ({"cmd", "space"}, {"command", "space"})
            and entry["verb"] == "type"
            and re.fullmatch(
                r"(?:terminal|iterm2?|script editor|powershell)(?:\.app)?",
                entry["args"]["text"].strip(),
                re.IGNORECASE,
            )
            and submit["verb"] == "press"
            and submit["args"]["keys"] in (["enter"], ["return"])
        ):
            return True
    return False


def grader_status(folder):
    """Read official stdout without changing the score or re-running a grader."""
    label = folder.name.rsplit("-", 1)[1]
    path = folder.parent / f"{label}-batch.log"
    if not path.is_file():
        return "unavailable"
    active = False
    found = "unavailable"
    for line in path.read_text().splitlines():
        if " runs/macarena/" in line and line.endswith("-" + label):
            active = line.endswith(" runs/macarena/" + folder.name)
        elif active and line.startswith("{'error':"):
            response = ast.literal_eval(line)
            output = response["output"].strip().lower()
            if "operation not permitted" in output or "permission denied" in output:
                found = "access_denied"
            elif "command not found" in output or ": not found" in output:
                found = "missing_command"
            elif response["returncode"] or output not in ("true", "false"):
                found = "inspect"
            elif found == "unavailable":
                found = "ok"
            # Several macOSWorld tasks have alternative full-score evaluators.
            active = label in ("live", "route7", "route8", "route9", "route10", "route11", "route12") and output == "false"
    return found


def check(folder):
    if not __debug__:
        raise RuntimeError("Checks require assertions on")
    data = json.loads((folder / "score.json").read_text())
    events = collections.defaultdict(list)
    for raw in (folder / "events.jsonl").read_text().splitlines():
        event = json.loads(raw)
        events[event["event"]].append(event)

    def only(name):
        (row,) = events[name]
        return row

    cfg = data["config"]
    arm = cfg["group"]
    key = cfg["task"][:8]
    mode = cfg.get("protocol", "authorized")
    assert verify(mode)[key]["id"] == cfg["task"]
    assert folder.name.startswith(f"{arm}-{key}-")
    assert (
        cfg["arena"] == REVISION
        and cfg["revision"] == UP_REV
        and cfg["model"] == "gpt-6.1-terra"
    )
    assert (
        cfg["effort"] == "low"
        and cfg["seconds_limit"] == 900
        and cfg["calls_limit"] == 36
    )
    assert all(only("config")[k] == v for k, v in cfg.items())
    if "source_base" in cfg:
        probe = only("input_check")
        assert probe["ns"] < only("ready")["ns"]
        assert all(probe[k] is True for k in ("allowed", "moved", "restored"))
    assert (
        cfg["observer"]
        == {
            "A": None,
            "B": "efficientstream-mlx",
            "C": "minicpm-o-4_5-mlx-4bit",
            "D": None,
            "E": None,
            "F": "efficientstream-mlx",
            "H": "efficientstream-mlx",
            "G": None,
            "baseline": None,
            "streaming": None,
        }[arm]
    )
    score = only("evaluation")["score"]
    assert score == data["official_score"] and 0 <= score <= 1
    start, begin, end, final = map(only, ("clock", "begin", "end", "final"))
    assert (
        start["ns"]
        < begin["ns"]
        < end["ns"]
        < final["ns"]
        < only("evaluation")["ns"]
        < only("review_begin")["ns"]
    )
    assert only("blind_read")["answer"] == data["blind_read"] and data["blind_read"]
    assert not events["terra_failure"] and not events["error"]
    assert end["status"] == data["status"] and end["seconds"] == data["seconds"]
    calls = events["terra_start"]
    fast_dispatches = events["candidate_fast_dispatch"]
    if mode in ("route7", "route8", "route9", "route10", "route11", "route12"):
        assert (
            end["calls"]
            == len(events["request"])
            == (len(calls) - 1) + len(fast_dispatches)
            == data["calls"]
            <= 36
        )
    else:
        assert (
            end["calls"] == len(events["request"]) == len(calls) - 1 == data["calls"] <= 36
        )
    assert (
        calls[0]["images"] > 0
        and calls[-1]["images"] == 2
        and all(c["model"] == cfg["model"] for c in calls)
    )
    source = events["source"]
    assert [e["frame"] for e in source] == list(range(len(source)))
    assert all(b["callback"] > a["callback"] for a, b in itertools.pairwise(source))
    assert final["frame"] > begin["frame"]
    for issue, receipt in zip(events["dispatch"], events["receipt"], strict=True):
        assert issue["frame"] == receipt["frame"] < receipt["after"] <= final["frame"]
        assert source[receipt["after"]]["callback"] > receipt["returned"] > issue["ns"]
    commits = events["observer_commit"]
    if mode in ("native", "live", "route7", "route8", "route9", "route10", "route11", "route12"):
        assert cfg["launcher"] == "guest_open_a" and folder.name.endswith("-" + mode)
    if mode in ("route7", "route8", "route9", "route10", "route11", "route12"):
        assert cfg["suite"] == "macosworld" and arm in arms(mode)
        assert not events["used"] and not events["interrupt"] and not events["live_push"]
        assert not events["sequence_cancel"]
        assert (
            len(events["first_visible"]) == len(events["thread_prepare"]) == len(calls)
        )
        assert not events["thread_prepare"][0]["reused"]
        assert not events["thread_prepare"][-1]["reused"]
        if arm == "baseline":
            assert not fast_dispatches and not events["candidate_registered"]
        else:
            assert cfg.get("scheduler") in ("speculative_v1", "speculative_v2", "speculative_v3", "speculative_v4", "speculative_v5")
    if mode == "live":
        assert cfg["suite"] == "macosworld"
        assert not events["used"] and not events["interrupt"]
        previous_push = None
        for push in events["live_push"]:
            assert arm == "H" and begin["ns"] < push["ns"] < end["ns"]
            assert push["previous"] < push["frame"] <= push["current"]
            assert push["ratio"] >= 0.02 and 0 <= push["lag_ms"] <= 500
            assert push["lag_ms"] <= push["age_ms"] <= 2500
            assert any(
                c["commit"] == push["commit"]
                and c["frame"] == push["frame"]
                and c["refresh"]
                and c["ns"] <= push["ns"]
                for c in commits
            )
            assert (
                source[push["current"]]["callback"] + round(push["lag_ms"] * 1e6)
                == push["checked_ns"]
            )
            if previous_push is not None:
                assert push["checked_ns"] - previous_push >= 500_000_000
            previous_push = push["checked_ns"]
    if mode in ("stream", "combo", "native", "live"):
        assert arm in arms(mode)
        assert (
            len(events["first_visible"]) == len(events["thread_prepare"]) == len(calls)
        )
        assert not events["thread_prepare"][-1]["reused"]
        if arm in ("A", "E"):
            assert not any(e["reused"] for e in events["thread_prepare"])
        if mode in ("combo", "native", "live"):
            assert not events["thread_prepare"][0]["reused"]
            assert sum(e["has_hint"] for e in events["thread_prepare"]) == len(
                events["used"]
            )
            assert not events["thread_prepare"][-1]["has_hint"]
            if arm != "G":
                assert not events["sequence_cancel"]
    if arm in ("A", "D", "E", "G", "baseline", "streaming"):
        assert not any(
            events[k]
            for k in ("observer", "observer_commit", "observation", "interrupt", "used")
        )
    else:
        assert only("observer")["bits"] == 4 and any(
            c["commit"] is not None for c in commits
        )
        if mode in ("changes", "combo", "native", "live"):
            assert arm in ("B", "C", "F", "H") and only("observer")["changes_only"]
            assert not events["observation"]
        else:
            assert events["observation"]
        assert all(o["additional_vision_calls"] == 0 for o in events["observation"])
        for u in events["used"]:
            if mode in ("changes", "combo", "native", "live"):
                assert u["ratio"] >= 0.02 and 0 <= u["age_ms"] <= 2500
                assert u["previous"] < u["frame"] <= u["current"]
                assert any(
                    c["refresh"]
                    and c["commit"] == u["commit"]
                    and c["frame"] == u["frame"]
                    and c["ns"] <= u["ns"]
                    for c in commits
                )
                continue
            assert any(
                o["finish_reason"] == "eos"
                and o["commit"] == u["commit"]
                and o["ns"] <= u["ns"]
                for o in events["observation"]
            )
        for v in events["interrupt"]:
            assert any(
                c["commit"] == v["commit"] and c["refresh"] and c["ns"] < v["ns"]
                for c in commits
            )
    finished = end["status"] == "completed"
    grader = grader_status(folder) if mode in ("combo", "native", "live", "route7", "route8", "route9", "route10", "route11", "route12") else None
    shell_review = mode in ("combo", "native", "live", "route7", "route8", "route9", "route10", "route11", "route12") and spotlight_shell(
        events["action.result"]
    )
    uncertain = grader not in (None, "ok") or shell_review
    summary = {
        "task": key,
        "arm": arm,
        "score": score,
        "status": end["status"],
        "eligible": not uncertain
        and finished
        and score == 1
        and data["seconds"] <= 900,
        "false_done": None if uncertain else finished and score != 1,
        **({"grader": grader, "shell_review": shell_review} if grader else {}),
        "seconds": round(data["seconds"], 2),
        "first_input_s": round((events["dispatch"][0]["ns"] - start["ns"]) / 1e9, 3)
        if events["dispatch"]
        else None,
        "inputs": len(events["dispatch"]),
        "changed_after": sum(r["change"] > 0 for r in events["receipt"]),
        "unsupported": len(events["unsupported"]),
        "focus_denied": len(events["focus_denied"]),
        "calls": end["calls"],
        "frames": len(source),
        "stream_events": len(commits),
        "commits": sum(c["commit"] is not None for c in commits),
        "dropped_samples": sum(c["dropped"] for c in commits),
        "missing_samples": sum(e["reset"] == "missing_samples" for e in commits),
        **({"live_pushes": len(events["live_push"])} if mode == "live" else {}),
        **(
            {
                "terra_calls": len(calls) - 1,
                "reused_turns": sum(e["reused"] for e in events["thread_prepare"]),
                "fast_dispatches": len(fast_dispatches),
                "candidates_registered": len(events["candidate_registered"]),
                "candidates_rejected": len(events["candidate_rejected_build"]),
                "candidates_cancelled": len(events["candidate_cancelled"]),
                "candidates_expired": len(events["candidate_expired"]),
                "candidates_fallback": len(events["candidate_fallback"]),
                "candidates_acknowledged": len(events["candidate_acknowledged"]),
                "candidates_verified": len(events["candidate_verified"]),
            }
            if mode in ("route7", "route8", "route9", "route10", "route11", "route12")
            else {}
        ),
        "hints": len(events["used"]),
        "interrupts": len(events["interrupt"]),
        "review": data["blind_read"],
    }
    return summary, cfg


def compare(folders):
    base = None
    for folder in folders:
        row, cfg = check(folder)
        common = {
            k: v
            for k, v in cfg.items()
            if k not in ("group", "observer", "scheduler")
        }
        if base is not None and common != base:
            raise ValueError("Mixed tasks or environments")
        base = common
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    compare([Path(p) for p in sys.argv[1:]])
