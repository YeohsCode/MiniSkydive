"""Sample counters during a real hidden panel run. Never read host clipboard data."""

import json
from pathlib import Path
import subprocess
import sys
import time

from stream_decision.isolation import Witness


def verify():
    root = Path(__file__).resolve().parents[2]
    binary = root / "app/build/MiniSkydiveDesk.app/Contents/MacOS/MiniSkydiveDesk"
    probe = Witness()
    start = time.monotonic()
    with subprocess.Popen([binary, "--vm", "--verify-live"], stdout=sys.stderr) as child:
        while child.poll() is None:
            probe.check()
            time.sleep(1 / 60)
        report = probe.report()
        print(
            json.dumps(
                dict(ok=child.returncode == 0, seconds=round(time.monotonic() - start, 3), host=report),
                indent=2,
            )
        )
        if child.returncode:
            raise SystemExit(child.returncode)


if __name__ == "__main__":
    verify()
