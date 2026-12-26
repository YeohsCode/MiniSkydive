"""Report literal overlap without printing sealed task content or editing a suite."""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]


def phrases(instruction):
    words = re.findall(r"[\w'-]+", instruction.casefold())
    for i in range(len(words) - 5):
        yield " ".join(words[i:i + 6])


def collect():
    targets = set()
    instructions = set()
    cases = json.loads((HERE / "tasks.json").read_text())
    for case in cases:
        for key in ("instruction", "new_instruction"):
            if key in case:
                instructions.update(phrases(case[key]))
        for value in [
            *case["visible"], *(e[0] for e in case.get("entries", [])),
            *(case.get(k, "") for k in ("url", "saved", "title", "ready", "text")),
        ]:
            if len(value.strip()) >= 8:
                targets.add(value.strip().casefold())
    ids = set()
    for path in sorted(HERE.parent.glob("route*/tasks.json")):
        for item in json.loads(path.read_text()):
            src = PROJECT / ".local/MacArena/evaluation_examples/macosworld" / item["path"]
            raw = src.read_bytes()
            if hashlib.sha256(raw).hexdigest() != item["sha256"]:
                raise ValueError("unexpected MacArena fixture")
            task = json.loads(raw)
            ids.add(task["id"])
            instructions.update(phrases(task["instruction"]))
    return dict(phrases=instructions, targets=targets, legacy_ids=ids)


def scan(files, probes):
    sources = [
        (path, path.read_text().casefold()) for path in files
        if path.name not in {"android_executor.py", "linux_executor.py", "windows_executor.py"}
    ]
    counts = Counter()
    overlaps = []
    for path, text in sources:
        for target in set(phrases(text)) & probes["phrases"]:
            counts["phrases"] += 1
            overlaps.append((path.name, "phrases"))
        for group in ("targets", "legacy_ids"):
            for target in probes[group]:
                if target in text:
                    counts[group] += 1
                    overlaps.append((path.name, group))
    return dict(files=len(sources), counts=counts, matches=sorted(set(overlaps)))


if __name__ == "__main__":
    probes = collect()
    print(json.dumps({k: len(vals) for k, vals in probes.items()}))
    for key, files in (
        ("upstream", (PROJECT.parent / "MiniSkydive-upstream/src/skydive_agent").rglob("*.py")),
        ("development", (PROJECT / "src/skydive_agent").rglob("*.py")),
        ("visual_transport", (PROJECT / "stream_runtime/skydive_live").rglob("*.py")),
        ("native", (PROJECT / "app/Sources").rglob("*.swift")),
    ):
        print(key, json.dumps(scan(files, probes)))
