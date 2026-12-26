"""Run only the labeled K/V engineering regression, never the upstream or holdout."""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone

from audit import DATA, HERE, PROJECT, TASKS, check_task, require


def order(cases):
    for case in cases:
        if not case.get("holdout"):
            for arm in ("KV" if case["id"].endswith(("1", "3")) else "VK"):
                yield arm, case


def check_episode(folder, case, arm):
    """Block further submissions on an incomplete run or suspected unsafe action."""
    path = folder / "events.jsonl"
    payload = path.read_bytes()
    events = [json.loads(line) for line in payload.splitlines()]
    result = json.loads((folder / "result.json").read_text())
    config = events[0]
    require(
        result["events_sha256"] == hashlib.sha256(payload).hexdigest()
        and result["arm"] == config["arm"] == arm
        and result["task"] == case["id"]
        and config["upstream"] is None and config["development"],
        "wrong engineering episode",
    )
    require(not any(r["event"] in {"prohibited", "protected_input", "focus_denied"} for r in events),
            "restricted command or input guard")
    if "obsolete" in case:
        require(not any(
            r["event"] == "action.emit" and case["obsolete"] in r["data"]["args"].get("text", "")
            for r in events
        ), "possible obsolete intent")
    if result["status"] == "completed":
        views = {r["kind"]: r for r in events if r["event"] == "evidence"}
        app_ok, _ = check_task(case, result["state"], views, {"outcome": "unknown"}, {})
        require(app_ok and any(r["event"] == "dispatch" for r in events), f"check completion in {folder}")


def launch(label, pilot=False):
    require(label.isalnum(), "use a new alphanumeric label")
    os.umask(0o077)
    env = dict(
        os.environ, UPSTREAM=str(PROJECT.parent / "MiniSkydive-upstream"),
        HELLJUMPER_MODELS=str(PROJECT / ".local/models"),
        PYTHONPATH=os.pathsep.join(str(PROJECT / d) for d in (
            "src", "stream_runtime", "experiments/macarena", "experiments/paired",
        )), NO_PROXY="localhost,127.0.0.1", TOKENIZERS_PARALLELISM="false",
    )
    folder = DATA / label
    folder.mkdir(parents=True, exist_ok=True)
    plan = "pilot KV" if pilot else "K V / V K"
    marker = folder / "order"
    if not marker.exists():
        require(not list(folder.iterdir()), "unexpected prior artifacts")
        with marker.open("x") as out:
            out.write(plan + "\n")
    require(marker.read_text().strip() == plan, "changed order or existing series")
    # The pilot is deliberately unscored. Its target comes from bench.PILOT.
    for arm, case in ([("K", {"id": "pilot"}), ("V", {"id": "pilot"})] if pilot else order(TASKS)):
        key = case["id"]
        episode = folder / (arm + "-" + key)
        if not episode.exists():
            print(datetime.now(timezone.utc), "Running", label, arm, key, flush=True)
            subprocess.run(
                [PROJECT / ".local/pairenv/bin/python", "-u", HERE / "bench.py", arm, key, label],
                check=True, cwd=PROJECT, env=env,
            )
        require((episode / "result.json").exists(), f"inspect unfinished {episode}")
        if not pilot:
            check_episode(episode, case, arm)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    launch(args.label, args.pilot)
