"""Verify frozen source snapshots by undoing the recorded deltas in a temporary copy."""

import argparse
import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
HISTORY = HERE / "revisions"


def read_manifest(name):
    return {
        Path(rel): digest
        for digest, rel in (line.split("  ", 1) for line in (HISTORY / (name + ".sha256")).read_text().splitlines())
    }


def verify(root, name, *, weights=False):
    count = skipped = 0
    for path, expected in read_manifest(name).items():
        local = path.parts[0] == ".local"
        if local and not weights:
            skipped += 1
            continue
        with ((PROJECT if local else root) / path).open("rb") as f:
            h = hashlib.sha256()
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != expected:
            raise ValueError(f"Snapshot {name} differs at {path}")
        count += 1
    print(f"{name} verified {count} files, skipped {skipped} local weight files")


def check(weights=False):
    versions = [
        ("safe", ["safe", "development"]),
        ("third", ["third", "development", "transfer", "signal", "slides"]),
        ("second", ["second", "local"]),
        ("calculator", ["scoring"]),
        (None, ["initial"]),
    ]
    if (HISTORY / "fourth.sha256").exists():
        versions.insert(0, ("fourth", ["fourth", "development6", "slides6"]))
    if (HISTORY / "stream.sha256").exists():
        versions.insert(0, ("stream", ["stream", "development7", "slides7", "gguf"]))
    if (HISTORY / "type.sha256").exists():
        versions.insert(0, ("type", ["type", "development8", "slides8", "gguf8", "local-slides"]))
    if (HISTORY / "desk.sha256").exists():
        versions.insert(0, ("desk", ["desk"]))
    if (HISTORY / "native_size.sha256").exists():
        versions.insert(0, ("native_size", ["native_size"]))
    if (HISTORY / "private_input.sha256").exists():
        versions.insert(0, ("private_input", ["private_input"]))
    latest = versions[0][1][0]
    if (HERE / "frozen.sha256").read_bytes() != (HISTORY / (latest + ".sha256")).read_bytes():
        raise ValueError(f"Expected {latest} protocol")
    paths = {p for _, group in versions for name in group for p in read_manifest(name)}
    with tempfile.TemporaryDirectory(prefix="skydive-check-") as tmp:
        root = Path(tmp)
        for path in paths:
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Invalid snapshot path")
            if path.parts[0] == ".local":
                continue
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PROJECT / path, root / path)
        for delta, group in versions:
            protocol = HISTORY / (group[0] + ".sha256")
            shutil.copyfile(protocol, root / HERE.relative_to(PROJECT) / "frozen.sha256")
            for name in group:
                verify(root, name, weights=weights)
            if delta:
                patch = HISTORY / (delta + ".patch")
                # Some historical patches also contain tests outside the measured file sets.
                included = [f"--include={p}" for p in sorted(paths) if p.parts[0] != ".local"]
                subprocess.run(["git", "apply", "--reverse", "--whitespace=error", *included, str(patch)],
                               cwd=root, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", action="store_true", help="also hash local model files (several GB)")
    check(parser.parse_args().weights)
