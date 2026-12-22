"""Export paired metrics and local file hashes without redistributing OSWorld tasks."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from audit import lines
from launch import HJ

HERE = Path(__file__).resolve().parent


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export(task, label):
    folders = [Path("runs/osworld", f"{g}-{task}-{label}") for g in "AB"]
    audit = subprocess.check_output(
        [sys.executable, HERE / "audit.py", *folders], text=True
    ).splitlines()
    scores = [folder / "score/run.json" for folder in folders]
    compared = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                HJ / "benchmarks/osworld/compare.py",
                *scores,
                "--suite",
                "all",
                "--task",
                task,
            ]
        )
    )
    if compared["status"] != "paired":
        raise ValueError("Unpaired runs")
    arms = {}
    for folder, score, row in zip(folders, scores, audit[:2], strict=True):
        summary = json.loads(row)
        history = lines(folder / "events.jsonl")
        host = json.loads(score.read_text())
        episode = host["episodes"][0]
        evidence = folder / "score" / task
        end = next(t["ns"] for t in history if t["event"] == "end")
        hashes = {
            str(p.relative_to(folder)): sha(p)
            for p in (
                score,
                evidence / "result.txt",
                evidence / "actions.jsonl",
                folder / "events.jsonl",
            )
        }
        arms[summary["group"]] = {
            "directory": str(folder),
            "file_sha256": hashes,
            "metrics": summary,
            "model_image_counts": [
                e["images"]
                for e in history
                if e["event"] == "terra_start" and e["ns"] < end
            ],
            "signals": [
                e
                for e in history
                if e["event"] in ("interrupt", "used")
                or (e["event"] == "refresh" and e["invalidated"])
            ],
            "host_actions": [
                e
                for e in lines(evidence / "actions.jsonl")
                if "action" in e or "rejected" in e
            ],
        }
    result = {
        "release": host["release"],
        "task": task,
        "task_sha256": host["task_sha256"][task],
        "host_commit": host["host_provenance"]["git_commit"],
        "host_dirty": host["host_provenance"]["git_worktree_dirty"],
        "host_sha256": host["host_provenance"]["source_sha256"][
            "benchmarks/osworld/host.py"
        ],
        "environment": episode["environment"],
        "budget": episode["budget"],
        "snapshot": episode["snapshot"],
        "comparison": compared,
        "arms": arms,
    }
    target = HERE / "results" / f"{task}-{label}.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(target)


if __name__ == "__main__":
    export(*sys.argv[1:])
