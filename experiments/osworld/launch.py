"""Launch Helljumper's local site and unmodified OSWorld host in separate processes."""

import asyncio
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

HJ = Path(os.environ.get("HJ", "../helljumper")).resolve()
UP = Path(os.environ.get("UPSTREAM", "../MiniSkydive-upstream")).resolve()
PIN = "19013b5915ab38c379f2b08d48a160fa17e654bd"
HERE = Path(__file__).resolve().parent
FIRST = ("052", "101", "068", "048", "047")
SECOND = ("044", "045", "049", "080", "088")
SITES = {"052": ("travel", 18521), "068": ("dino", 18522), "101": ("glb", 18523)}


def check_inputs(group, task, label):
    if group not in ("A", "B") or task not in FIRST + SECOND or not label.isalnum():
        raise ValueError("Use A or B, a frozen task ID and a new alphanumeric label")
    subprocess.run(["shasum", "-a", "256", "-c", HERE / "batches.sha256"], check=True)
    if task in SECOND:
        for name in ("batch1", "optimized"):
            subprocess.run(
                ["shasum", "-a", "256", "-c", HERE / f"{name}.sha256"], check=True
            )
    if group == "B":
        a = Path("runs/osworld", f"A-{task}-{label}")
        subprocess.run(
            [sys.executable, HERE / "audit.py", a],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    if (
        not Path("/Volumes/SkyPairRAM").is_mount()
        or subprocess.check_output(
            ["git", "-C", UP, "rev-parse", "HEAD"], text=True
        ).strip()
        != PIN
        or subprocess.check_output(["git", "-C", UP, "status", "--porcelain"])
    ):
        raise RuntimeError("Need the RAM volume and clean pinned upstream")


def check_site(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=15) as r:
        if r.status != 200:
            raise RuntimeError("Site unavailable")


async def start(group, task, label):
    check_inputs(group, task, label)
    out = Path("runs/osworld", f"{group}-{task}-{label}").resolve()
    out.mkdir(parents=True)
    args = [
        HJ / ".local/all/bin/python",
        "-u",
        "-m",
        "benchmarks.osworld.host",
        "--task",
        task,
        "--environment",
        "mac-orbstack-tcg-local",
        "--capture",
        "display",
        "--runtime",
        ".local/osworld/runtime",
        "--out",
        out / "score",
    ]
    env = dict(os.environ, PYTHONPATH=f"{HJ}:{HJ}/src")
    if task in SECOND:
        args[2:4] = [HERE / "heldout.py"]
        env["PYTHONPATH"] += os.pathsep + str(Path(".local/osworld-extra").resolve())
    site = None
    with (out / "site.log").open("w") as site_log, (out / "host.log").open("w") as log:
        try:
            if task in SITES:
                name, port = SITES[task]
                folder = HJ / f".local/osworld/sites/{name}-runtime/.next/standalone"
                site = await asyncio.create_subprocess_exec(
                    "node",
                    "server.js",
                    cwd=folder,
                    env=dict(
                        env,
                        HOSTNAME="127.0.0.1",
                        PORT=str(port),
                        COOKIE_NAME="user_id",
                        COOKIE_MAX_AGE="2592000",
                        NODE_ENV="production",
                        NEXT_TELEMETRY_DISABLED="1",
                    ),
                    stdout=site_log,
                    stderr=subprocess.STDOUT,
                )
                await asyncio.sleep(1)
                if site.returncode is not None:
                    raise RuntimeError("Local site exited")
                await asyncio.to_thread(check_site, port)
                args += ["--local-site-port", str(port)]
            p = await asyncio.create_subprocess_exec(
                *args,
                cwd=HJ,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=log,
            )
            try:
                if json.loads(await p.stdout.readline()) != {
                    "kind": "hello",
                    "protocol": 1,
                }:
                    raise RuntimeError("Unexpected host protocol")
                p.stdin.write(
                    json.dumps(
                        {
                            "system": "MiniSkydive-" + group,
                            "interface": "upstream-runtime-osworld",
                            "decision_calls": 16,
                        }
                    ).encode()
                    + b"\n"
                )
                await p.stdin.drain()
                print("Host started", out)
                line = await p.stdout.readline()
                if not line:
                    raise RuntimeError(
                        f"Host exited before task start. See {out}/host.log"
                    )
                begin = json.loads(line)
                if begin["kind"] != "begin":
                    raise RuntimeError("Missing task")
                from bridge import episode

                await episode(p, begin, group, task, out)
            finally:
                p.stdin.close()
                code = await p.wait()
            if code:
                raise RuntimeError(f"OSWorld host exited {code}")
            print(json.loads((out / "score/run.json").read_text())["episodes"])
        finally:
            if site is not None and site.returncode is None:
                site.terminate()
                await asyncio.wait_for(site.wait(), 15)


if __name__ == "__main__":
    asyncio.run(start(*sys.argv[1:]))
