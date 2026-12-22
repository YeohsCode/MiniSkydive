"""Fetch the pinned MacArena.utm bundle. Verify range, pinned Xet ETag and local chunk hashes."""

import concurrent.futures
import fcntl
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time

Path = pathlib.Path
BASE = "https://huggingface.co/buckets/macpaw-research/MacArena/resolve/"
ROOT = Path(sys.argv[1]).resolve()
WORK = ROOT / ".transfer"
CHUNK = 16 * 1024**2
MANIFEST = json.loads(Path(__file__).with_name("bucket.json").read_text())
FILES = sorted(
    [x for x in MANIFEST if x["path"].startswith("MacArena.utm/")],
    key=lambda x: x["size"],
)


def log(*args):
    print(time.strftime("%F %T"), *args, flush=True)


def fetch(record, i):
    total, name, version = record["size"], record["path"], record["xetHash"]
    start = i * CHUNK
    end = min(start + CHUNK, total) - 1
    part = WORK / f"{version}-{i:05d}.part"
    header = part.with_suffix(".headers")
    for attempt in range(7):
        if part.exists() and part.stat().st_size >= end - start + 1:
            part.unlink()
        offset = start + (part.stat().st_size if part.exists() else 0)
        # Resume only if the previous HTTP response authenticated this exact range.
        cmd = [
            "/usr/bin/curl",
            "-q",
            "-fsSL",
            "--proto",
            "=https",
            "--connect-timeout",
            "12",
            "--max-time",
            "125",
            "--speed-limit",
            "4096",
            "--speed-time",
            "22",
            "--max-filesize",
            str(end - offset + 1),
            "-D",
            str(header),
            "-r",
            f"{offset}-{end}",
            BASE + name,
        ]
        with part.open("ab") as file:
            proc = subprocess.run(cmd, stdout=file, stderr=subprocess.PIPE, check=False)
            file.flush()
            os.fsync(file.fileno())
        headers = header.read_text(errors="replace").lower().split("http/")[-1]
        valid = (
            f"bytes {offset}-{end}/{total}" in headers
            or (offset == 0 and end + 1 == total and re.match(r"\S+ 200", headers))
        ) and f'etag: "{version}"' in headers
        header.unlink(missing_ok=True)
        if not valid:
            with part.open("rb+") as f:
                f.truncate(offset - start)
        if valid and proc.returncode == 0 and part.stat().st_size == end - start + 1:
            return i, part, hashlib.sha256(part.read_bytes()).hexdigest()
        log(
            "retry",
            i,
            attempt,
            proc.returncode,
            part.stat().st_size,
            valid and "valid" or "header",
            proc.stderr[-130:],
        )
        time.sleep(min(20, 2**attempt))
    raise RuntimeError(f"Persistent transfer error {name} range {start}-{end}")


def get(record):
    name, total, version = record["path"], record["size"], record["xetHash"]
    path = ROOT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    state = WORK / (version + ".jsonl")
    output = WORK / (version + ".assembling")
    if path.exists() and not state.exists():
        raise RuntimeError(f"Unknown existing file {path}")
    if not output.exists() and not path.exists():
        output.touch(exist_ok=False)
    data = path if path.exists() else output
    known = {}
    if state.exists():
        for line in state.read_text().splitlines():
            if line.strip():
                try:
                    idx, sha = json.loads(line)
                except ValueError:
                    continue
                known[idx] = sha
    indices = range((total + CHUNK - 1) // CHUNK)
    with data.open("r+b") as out, state.open("a") as ledger:

        def valid(i):
            if i not in known:
                return False
            out.seek(i * CHUNK)
            return (
                hashlib.sha256(out.read(min(CHUNK, total - i * CHUNK))).hexdigest()
                == known[i]
            )

        needed = [i for i in indices if not valid(i)]
        log(
            "start",
            name,
            "verified",
            len(indices) - len(needed),
            "remaining",
            len(needed),
            "pid",
            os.getpid(),
        )
        if needed and path.exists():
            raise RuntimeError("Final file was modified")
        if needed:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=10)
            try:
                jobs = [pool.submit(fetch, record, i) for i in needed]
                for job in concurrent.futures.as_completed(jobs):
                    i, part, digest = job.result()
                    out.seek(i * CHUNK)
                    out.write(part.read_bytes())
                    out.flush()
                    os.fsync(out.fileno())
                    print("\n" + json.dumps([i, digest]), file=ledger, flush=True)
                    os.fsync(ledger.fileno())
                    known[i] = digest
                    part.unlink()
                    log(
                        "saved",
                        name,
                        i,
                        len(known),
                        sum(min(CHUNK, total - n * CHUNK) for n in known),
                    )
            finally:
                pool.shutdown(cancel_futures=True)
        if data.stat().st_size != total or (needed and not all(map(valid, indices))):
            raise RuntimeError("Incomplete on disk")
    if data == output:
        output.rename(path)
    log("verified", name, total)


def main():
    if not (ROOT.parent.parent.is_mount() and ROOT.is_dir()):
        raise RuntimeError("Expected mounted storage")
    WORK.mkdir(exist_ok=True)
    with (WORK / "transfer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for record in FILES:
            get(record)
        (WORK / "verified").write_text(json.dumps(FILES))
        log("complete")


if __name__ == "__main__":
    main()
