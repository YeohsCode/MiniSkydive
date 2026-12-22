"""Read-only inventory of the pinned local Helljumper OSWorld installation."""

import json
import sys
from pathlib import Path

from launch import HJ, SECOND, SITES

sys.path.insert(0, str(HJ))
from benchmarks.osworld.prepare import (
    DEFAULT,
    RELEASE,
    digest,
    inputs,
    verify_streaming_assets,
    verify_tasks,
)


def inspect(task=None):
    if task in SECOND:
        key = task
        from heldout import select, verify

        _, tasks = select(DEFAULT, "all")
        one = {key: tasks[key]}
        verify_tasks(DEFAULT, one)
        verify(DEFAULT, one)
        yield {
            "task": key,
            "release": RELEASE,
            "task_sha256": tasks[key],
            "assets": "verified",
        }
        return
    _, tasks = inputs(DEFAULT, "streaming")
    verify_tasks(DEFAULT, tasks)
    for key, sha in tasks.items():
        row = {
            "task": key,
            "release": RELEASE,
            "task_sha256": sha,
            "assets": "verified",
        }
        try:
            verify_streaming_assets(DEFAULT, {key: sha})
        except FileNotFoundError as e:
            row["assets"] = "missing " + Path(e.filename).name
        if key in SITES:
            name, port = SITES[key]
            site = HJ / f".local/osworld/sites/{name}-runtime/.next/standalone"
            row.update(
                port=port,
                site=name,
                build=(site / ".next/BUILD_ID").read_text().strip(),
                server_sha256=digest(site / "server.js"),
            )
        if key == "033":
            row["network"] = "pip install, GitHub clone, LIBERO tutorial"
        yield row


if __name__ == "__main__":
    for row in inspect():
        print(json.dumps(row))
