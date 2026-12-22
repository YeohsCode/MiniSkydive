"""Select one frozen offline task for Helljumper's existing host.run()."""

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

from benchmarks.osworld import prepare
from launch import SECOND as IDS

HERE = Path(__file__).resolve().parent


def select(root, suite):
    release, tasks = prepare.inputs(root, "all")
    raw = (root / "evaluation_examples/test_v2_offline_no_internet.json").read_bytes()
    if git_blob(raw) != prepare.PIN["groups"]["test_v2_offline_no_internet"]:
        raise ValueError("Upstream offline list changed")
    if not set(IDS) <= set(json.loads(raw)["tasks"]):
        raise ValueError("Expected only offline tasks")
    return release, {k: tasks[k] for k in IDS}


def git_blob(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def verify(root, tasks):
    ledger = json.loads((HERE / "heldout-assets.json").read_text())
    for key in tasks:
        names = [k for k in ledger if k.startswith(f"task_{key}/")]
        if key not in IDS or not names:
            raise ValueError(f"Missing asset manifest for {key}")
        for name in names:
            path = prepare.assets_dir(root) / name
            want = ledger[name]
            if (
                prepare.digest(path) if len(want) == 64 else git_blob(path.read_bytes())
            ) != want:
                raise ValueError(f"Wrong asset {name}")


def check():
    root = prepare.DEFAULT
    _, tasks = select(root, "all")
    prepare.verify_tasks(root, tasks)
    verify(root, tasks)
    sys.path[:0] = [str(root.parent / "runtime"), str(root)]
    os.environ["OSWORLD_FILE_BASE_URL"] = str(prepare.assets_dir(root))
    os.chdir(root)
    from task_loader import load_task_from_file

    for key in tasks:
        task = load_task_from_file(f"evaluation_examples/task_class/task_{key}.py")
        if task.get("user_simulator") or callable(getattr(task, "get_phases", None)):
            raise ValueError(f"Additional protocol needed for {key}")
        print(key, "verified", tasks[key])


def main():
    from benchmarks.osworld import host

    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True, choices=IDS)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--capture", required=True, choices=["display"])
    parser.add_argument("--out", required=True, type=Path)
    parser.set_defaults(
        root=prepare.DEFAULT,
        provider="docker",
        steps=200,
        seconds=900,
        local_site_port=None,
        record_frames=False,
        memory_settle_seconds=0,
    )
    args = parser.parse_args()
    # Confined to this host process. Same reset, stream, guest input and evaluator.
    host.inputs = select
    host.verify_streaming_assets = verify
    with os.fdopen(os.dup(1), "wb") as pipe:
        os.dup2(2, 1)
        asyncio.run(host.run(args, pipe))


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        check()
    else:
        main()
