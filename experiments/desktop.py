"""Run isolated native tests. A -click suffix opts in to one click in the disposable document."""

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from helljumper.platforms.macos.desktop import windows


def trial(case, model, output, click=False):
    app = case["app"]
    bundle = f"/System/Applications/{app}.app"
    if (
        subprocess.run(
            ["pgrep", "-x", app], stdout=subprocess.DEVNULL, check=False
        ).returncode
        != 1
    ):
        raise RuntimeError("Test app already running")
    with tempfile.TemporaryDirectory() as tmp:
        args = ["open", "-n", "-a", bundle]
        if app == "TextEdit":
            doc = Path(tmp) / "Schedule.rtf"
            doc.write_text(
                r"{\rtf1\ansi\fs36 Afternoon schedule\par Design review at three.}"
            )
            args.append(str(doc))
        subprocess.run(
            [*args, "--args", "-ApplePersistenceIgnoreState", "YES"], check=True
        )
        time.sleep(0.6)
        pid = int(subprocess.check_output(["pgrep", "-x", app]).strip())
        try:
            for _ in range(100):
                matches = [
                    w for w, _ in windows() if w.pid == pid and min(w.bounds[2:]) > 180
                ]
                if len(matches) == 1:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("No unique test window")
            time.sleep(1)
            (w,) = [w for w, _ in windows() if w.pid == pid and min(w.bounds[2:]) > 180]
            print(app, w, model, flush=True)
            with output.open("x") as log:
                cmd = (
                    [
                        sys.executable,
                        "experiments/official_duplex.py",
                        str(w.number),
                        case["goal"],
                    ]
                    if model == "official"
                    else [
                        "./start_app.sh",
                        "--window",
                        str(w.number),
                        "--observer",
                        model,
                        "--once",
                        "--instruction",
                        case["goal"],
                        "--max-calls",
                        "3",
                        "--seconds",
                        "65",
                        "--record-model-text",
                    ]
                )
                if click:
                    if app != "TextEdit" or model == "official":
                        raise ValueError(
                            "Click trial only supports the temporary document"
                        )
                    cmd.extend(["--execute", "--one-click"])
                result = subprocess.run(cmd, stdout=log, check=False)
            print("exit", result.returncode, flush=True)
            if result.returncode not in (0, 2):
                raise RuntimeError("Session error")
        finally:
            import AppKit

            AppKit.NSRunLoop.currentRunLoop().runUntilDate_(
                AppKit.NSDate.dateWithTimeIntervalSinceNow_(0.1)
            )
            target = (
                AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(
                    pid
                )
            )
            if target is None or target.bundleURL().path() != bundle:
                if (
                    subprocess.run(
                        ["ps", "-p", str(pid)], stdout=subprocess.DEVNULL, check=False
                    ).returncode
                    == 0
                ):
                    raise RuntimeError(
                        "Could not confirm ownership to close the test application"
                    )
            else:
                if not target.terminate():
                    raise RuntimeError("Could not request test window close")
                for _ in range(50):
                    if subprocess.run(
                        ["ps", "-p", str(pid)], stdout=subprocess.DEVNULL, check=False
                    ).returncode:
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("Test application is still open")


if __name__ == "__main__":
    cases = json.loads(Path("experiments/desktop-tasks.json").read_text())
    directory = Path(sys.argv[2])
    directory.mkdir(exist_ok=True, parents=True)
    for idx in sys.argv[3:]:
        case = cases[int(idx.removesuffix("-click"))]
        if len(sys.argv) > 4:
            subprocess.run(
                [sys.executable, __file__, sys.argv[1], sys.argv[2], idx], check=True
            )
        else:
            trial(
                case,
                sys.argv[1],
                directory / (case["app"] + ".jsonl"),
                idx.endswith("-click"),
            )
