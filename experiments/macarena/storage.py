"""Materialize the pinned ASIF disk as a sparse raw file for macOS 15."""

import fcntl
import hashlib
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager

Path = pathlib.Path
HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
ARENA = PROJECT / ".local/MacArena"
REVISION = "dcdc7d366da12641578ab90f085d69db91651c58"
UP = PROJECT.parent / "MiniSkydive-upstream"
UP_REV = "19013b5915ab38c379f2b08d48a160fa17e654bd"
ROOT = Path(
    os.environ.get("ARENA_STORAGE", "/Volumes/Andrew ek 4T/MiniSkydive/MacArena")
).resolve()
BUNDLE = ROOT / "MacArena.utm"
RAW = ROOT / "base.raw"
PROOF = ROOT / "base.json"

# Same bytes, different Xet chunk boundaries. For each pair the legacy
# chunker reproduced the pinned bucket hash and hf-xet 1.8.2 produced the
# second digest. Only map those exact, independently verified objects.
XET_182 = {
    "04109bf6c352e4eecbbcaae9cbf728f8936c7e9292581b01141ebf52ddfd24f3": "a2b21f7b9fdcfed3633ecbfeb5ddd7ea0563580476dce9c9d417e4beb60c2d83",
    "7b33e73333f32edc415798b9391bba873a8b5e01ccfde70c3175c8451c821717": "4ef0871bcb19f8c60ace72bf51654eb267274ae8d48ea4de57843b821c5abdf8",
    "305b06c8fb122906cc3499aca7b3a2eea70077f584b0a25b440496b7f5bdfa52": "de74c88697e91e3444da1e858faf168806b6d1346dbce6305c55b385f72a8b95",
}


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def protocol(label):
    if label in ("stream", "combo", "native", "live", "route7", "route8", "route9", "route10", "route11", "route12"):
        return HERE / label
    return HERE / "second" if label == "changes" else HERE


def arms(label):
    if label in ("route7", "route8", "route9", "route10", "route11", "route12"):
        return ("baseline", "streaming")
    return {"stream": "ADE", "combo": "ADFG", "native": "ADF", "live": "ADH"}.get(
        label, "ABC"
    )


def verify(label="authorized"):
    folder = protocol(label)
    if folder != HERE:
        subprocess.run(
            ["shasum", "-a", "256", "-c", folder / "frozen.sha256"],
            cwd=PROJECT,
            check=True,
            stdout=subprocess.DEVNULL,
        )
    subprocess.run(
        ["shasum", "-a", "256", "-c", HERE / "frozen.sha256"],
        cwd=PROJECT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    for folder, wanted in ((ARENA, REVISION), (UP, UP_REV)):
        rev = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=folder, text=True
        ).strip()
        if rev != wanted or subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=folder
        ):
            raise RuntimeError(f"Need a clean pinned tree: {folder}")
    rows = json.loads((protocol(label) / "tasks.json").read_text())
    tasks = {}
    suite = "macosworld" if label in ("live", "route7", "route8", "route9", "route10", "route11", "route12") else "macarena"
    for item in rows:
        file = ARENA / "evaluation_examples" / suite / item["path"]
        t = json.loads(file.read_text())
        if (
            t["id"] != item["id"]
            or sha(file) != item["sha256"]
            or type(t["evaluator"]) != list
            or not any(n == 100 for _, n in t["evaluator"])
            or t.get("pre_upload_files")
            or (
                label in ("live", "route7", "route8", "route9", "route10", "route11", "route12")
                and (t["source"] != suite or t.get("config"))
            )
        ):
            raise ValueError(item)
        tasks[t["id"][:8]] = t
    if len(tasks) != 5:
        raise ValueError("Five distinct tasks required")
    return tasks


def metadata():
    records = [
        x
        for x in json.loads((HERE / "bucket.json").read_text())
        if x["path"].startswith("MacArena.utm/")
    ]
    if sorted(json.loads((ROOT / ".transfer/verified").read_text()), key=str) != sorted(
        records, key=str
    ):
        raise RuntimeError("Incomplete or different bundle")
    for row in records:
        if (ROOT / row["path"]).stat().st_size != row["size"]:
            raise RuntimeError(row["path"])
    config = plistlib.loads((BUNDLE / "config.plist").read_bytes())
    image = BUNDLE / "Data" / config["Drive"][0]["ImageName"]
    return image, {
        "bundle": sha(HERE / "bucket.json"),
        "config": sha(BUNDLE / "config.plist"),
        "aux": sha(BUNDLE / "Data/AuxiliaryStorage"),
    }


def validate():
    _, expected = metadata()
    receipt = json.loads(PROOF.read_text())
    if (
        receipt["sources"] != expected
        or RAW.stat().st_size != receipt["size"]
        or RAW.stat().st_mtime_ns != receipt["mtime_ns"]
        or RAW.stat().st_mode & 0o222
    ):
        raise RuntimeError("Base disk changed")
    return receipt


def convert():
    from dissect.hypervisor.disk.asif import ASIF

    image, sources = metadata()
    if PROOF.exists():
        return validate()
    from hf_xet import hash_files

    for record in json.loads((HERE / "bucket.json").read_text()):
        if record["path"].startswith("MacArena.utm/"):
            (item,) = hash_files([str(ROOT / record["path"])])
            pinned = record["xetHash"]
            if (
                item.hash != XET_182.get(pinned, pinned)
                or item.filesize != record["size"]
            ):
                raise RuntimeError("Whole file Xet mismatch: " + record["path"])
            print("Verified Xet", record["path"], item.hash, flush=True)
    temp = ROOT / "base.raw.partial"
    if RAW.exists():
        raise RuntimeError("Unverified base present")
    with image.open("rb") as f:
        disk = ASIF(f)
        digest = hashlib.sha256()
        with disk.open() as stream, temp.open("wb") as out:
            empty = bytes(disk.chunk_size)
            for index in range(0, disk.size, disk.chunk_size):
                block = stream.read(min(disk.size - index, disk.chunk_size))
                if len(block) != min(disk.size - index, disk.chunk_size):
                    raise OSError("Short ASIF read")
                if index == 0 and block[512:520] != b"EFI PART":
                    raise ValueError("Missing partition map")
                digest.update(block)
                if block == empty:
                    out.seek(len(block), 1)
                else:
                    out.write(block)
                if index % (4 * 1024**3) == 0:
                    print("Converted", index, flush=True)
            out.truncate(disk.size)
            out.flush()
            os.fsync(out.fileno())
    if sha(temp) != digest.hexdigest():
        raise OSError("Expanded image hash mismatch")
    temp.chmod(0o400)
    temp.rename(RAW)
    PROOF.write_text(
        json.dumps(
            {
                "sources": sources,
                "size": disk.size,
                "mtime_ns": RAW.stat().st_mtime_ns,
                "sha256": digest.hexdigest(),
            },
            indent=2,
        )
        + "\n"
    )
    return validate()


def authorized_base():
    original = validate()
    directory = ROOT / "authorized"
    receipt = json.loads((directory / "receipt.json").read_text())
    if receipt["from"] != original["sha256"]:
        raise RuntimeError("Wrong MacArena source")
    for name in ("config.plist", "AuxiliaryStorage", "guest.raw"):
        file = directory / name
        info = receipt["files"][name]
        stat = file.stat()
        if (
            stat.st_mode & 0o222
            or stat.st_size != info["size"]
            or stat.st_mtime_ns != info["mtime_ns"]
            or (name != "guest.raw" and sha(file) != info["sha256"])
        ):
            raise RuntimeError(f"Permission image changed: {name}")
    if receipt["files"]["config.plist"]["sha256"] != original["sources"]["config"]:
        raise RuntimeError("Guest configuration changed")
    return directory, receipt


@contextmanager
def clone():
    with (ROOT / "guest.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        directory, _ = authorized_base()
        with tempfile.TemporaryDirectory(dir=ROOT, prefix="guest-") as folder:
            path = Path(folder)
            shutil.copyfile(directory / "config.plist", path / "config.plist")
            shutil.copyfile(directory / "AuxiliaryStorage", path / "AuxiliaryStorage")
            subprocess.run(
                ["/bin/cp", "-c", directory / "guest.raw", path / "guest.raw"],
                check=True,
            )
            (path / "guest.raw").chmod(0o600)
            yield path


if __name__ == "__main__":
    print(list(verify()))
    if sys.argv[1:] == ["--convert"]:
        print(convert())
