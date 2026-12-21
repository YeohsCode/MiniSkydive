"""Resume model downloads by byte range and verify the assembled files."""

import argparse
import fcntl
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from .weights import MANIFEST, directory, valid

BLOCK = 64 * 1024**2


def transfer(url, path, start, end):
    failures = 0
    while failures < 8:
        offset = start + (path.stat().st_size if path.exists() else 0)
        if offset == end:
            return path
        if offset > end:
            raise OSError(f"Invalid range size for {path}")
        print(path.name, offset, end, flush=True)
        with path.open("ab") as out:
            subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--proto",
                    "=https",
                    "--connect-timeout",
                    "15",
                    "--speed-limit",
                    "4096",
                    "--speed-time",
                    "25",
                    "--range",
                    f"{offset}-{end - 1}",
                    "--max-filesize",
                    # curl also checks the intermediate redirect's Content-Length,
                    # which can exceed a tiny config or the last bytes of a range.
                    str(max(4096, end - offset)),
                    url,
                ],
                stdout=out,
                check=False,
            )
        if path.stat().st_size + start <= offset:
            failures += 1
            time.sleep(min(10, 2**failures))
        else:
            failures = 0
    raise OSError(f"No progress: {path}")


def fetch(name):
    spec = MANIFEST[name]
    root = directory(name)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("w") as lock, ThreadPoolExecutor(16) as pool:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for file, (size, digest) in spec["files"].items():
            dst = root / file
            if valid(dst, size, digest):
                continue
            url = f"https://huggingface.co/{spec['repo']}/resolve/{spec['revision']}/{file}"

            def part(index, file=file, size=size, url=url):
                # A completed shard can leave ranges behind if interrupted
                # between the atomic rename and cleanup. Never mix shards.
                path = root / (f"{file}.part{index}" if index else file + ".part")
                return transfer(
                    url, path, index * BLOCK, min(size, (index + 1) * BLOCK)
                )

            files = list(pool.map(part, range((size + BLOCK - 1) // BLOCK)))
            tmp = root / (file + ".tmp")
            with tmp.open("wb") as out:
                for path in files:
                    with path.open("rb") as src:
                        shutil.copyfileobj(src, out)
            if not valid(tmp, size, digest):
                tmp.unlink()
                raise OSError(
                    f"Hash mismatch for {file}. Inspect downloaded parts in {root}"
                )
            tmp.replace(dst)
            for path in files:
                path.unlink()
            print(name, file, "verified", size, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("models", choices=list(MANIFEST), nargs="+")
    for model in parser.parse_args().models:
        fetch(model)
