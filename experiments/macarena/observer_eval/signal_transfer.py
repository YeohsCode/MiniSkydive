"""Shadow the frozen video gate on an inert, randomly laid out guest AppKit board."""

import argparse
import asyncio
import base64
import json
import os
import secrets
import subprocess
from contextlib import nullcontext
from pathlib import Path

from actions import script
from bench import HERE, Journal, watch
from machine import guest
from scenarios import guest_command, normalized, ocr
from signals import ChangeGate
from storage import PROJECT, sha, verify
from transfer import WORDS
from trial import Video, changed, now

from skydive_agent.actions.parser import parse_action_line

MODES = ("idle", "notice", "theme", "restore", "swap", "cover")


def sample(pilot):
    rng = secrets.SystemRandom()
    order = ["idle", "cover"] if pilot else rng.sample(MODES, 6) + rng.sample(MODES, 6)
    return [dict(
        mode=mode, x=rng.randint(150, 730), y=rng.randint(170, 520),
        labels=rng.sample(WORDS, 3), index=rng.randrange(3), direction=rng.choice((-1, 1)),
    ) for mode in order]


class Board:
    """All file and UI operations on the board run inside the disposable guest."""

    def __init__(self, env):
        self.env = env
        nonce = secrets.token_hex(8)
        self.bundle = "org.miniskydive.tests.board" + nonce
        self.setup = f"""
import json, pathlib, time
root = pathlib.Path('/tmp/board-{nonce}')
bundle = root / 'SignalBoard.app'
exe = bundle / 'Contents/MacOS/SignalBoard'
state = root / 'result.json'
"""
        self.pid = None
        self.token = ""

    async def run(self, code):
        return await guest_command(self.env, self.setup + code)

    async def install(self, binary):
        await self.run("root.mkdir(mode=0o700)\nexe.parent.mkdir(parents=True)")
        data = binary.read_bytes()
        for i in range(0, len(data), 24000):
            chunk = base64.b64encode(data[i:i + 24000]).decode()
            await self.run(f"""
import base64
if (exe.stat().st_size if exe.exists() else 0) != {i}: raise RuntimeError("Invalid transfer offset")
with exe.open("ab") as out: out.write(base64.b64decode({chunk!r}))
""")
        await self.run(f"""
import hashlib, subprocess, plistlib
if hashlib.sha256(exe.read_bytes()).hexdigest() != {sha(binary)!r}: raise RuntimeError("Incorrect executable")
exe.chmod(0o700)
info = dict(CFBundleIdentifier={self.bundle!r}, CFBundleName="SignalBoard", CFBundleExecutable=exe.name,
            CFBundlePackageType="APPL", CFBundleVersion="1")
(bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))
subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)], check=True)
""")

    async def show(self, case, phase):
        labels = case["labels"][:]
        if phase == "swap":
            i = case["index"]
            j = (i + case["direction"]) % 3
            labels[i], labels[j] = labels[j], labels[i]
        self.token = secrets.token_hex(10)
        scene = dict(token=self.token, phase=phase, labels=labels, x=case["x"], y=case["y"])
        launch = 'import subprocess; subprocess.run(["open", "-n", str(bundle)], check=True)' if not self.pid else ""
        report = json.loads(await self.run(f"""
tmp = root / 'new.json'
tmp.write_text({json.dumps(scene)!r})
tmp.replace(root / 'scene.json')
{launch}
for _ in range(120):
    if state.is_file():
        s = json.loads(state.read_text())
        if s["token"] == {self.token!r}:
            print(json.dumps(s)); break
    time.sleep(.05)
else: raise RuntimeError("Guest did not change scene")
"""))
        if self.pid is None:
            self.pid = report["pid"]
        expected = ["Dismiss"] if phase == "cover" else labels
        if (report["pid"] != self.pid or report["labels"] != expected
                or (report["width"], report["height"]) != (1920, 1200)):
            raise RuntimeError("Unexpected board geometry or process")
        return report

    async def click(self, command):
        # No input at all if the board has lost focus or moved. Each scene
        # accepts one selection, with no effects outside its own output file.
        payload = script(command, (1280, 800), native=True)
        return json.loads(await self.run(f"""
import AppKit, ApplicationServices as AX
app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
if not app or int(app.processIdentifier()) != {self.pid} or str(app.bundleIdentifier()) != {self.bundle!r}:
    raise RuntimeError("Unexpected foreground")
obj = AX.AXUIElementCreateApplication({self.pid})
_, w = AX.AXUIElementCopyAttributeValue(obj, "AXFocusedWindow", None)
err, title = AX.AXUIElementCopyAttributeValue(w, "AXTitle", None)
if err or title != 'Work queue': raise RuntimeError("Wrong focused window")
s = json.loads(state.read_text())
if s["token"] != {self.token!r} or "clicked" in s: raise RuntimeError("Old scene")
{payload}
for _ in range(40):
    result = json.loads(state.read_text())
    if result["token"] != s["token"]: raise RuntimeError("Scene changed")
    if "clicked" in result:
        print(json.dumps(result["clicked"])); break
    time.sleep(.05)
else: raise RuntimeError("No selection reported")
"""))


def pixel_test(basis, view, x, y):
    box = (x - 32, y - 32, x + 32, y + 32)
    ratio = changed(basis.pixels, view.pixels)
    local = changed(basis.pixels.crop(box), view.pixels.crop(box))
    return dict(ratio=ratio, local=local, refuse=ratio >= .02 and local >= .08)


async def once(video, board, case, n):
    mode = case["mode"]
    base = await board.show(case, "idle")
    await asyncio.sleep(.9)
    x, y = base["points"][case["index"]]
    x, y = round(x * 1279 / 1919), round(y * 799 / 1199)
    if not 32 <= x < 1248 or not 32 <= y < 768:
        raise RuntimeError("Pointer is too close to an edge")
    command = parse_action_line(f"click {x} {y}")
    target = case["labels"][case["index"]]
    basis = await video.after(now())
    # Each input has a new reference. All inputs within a guest share a single
    # uninterrupted inference session, including transitions between scenes.
    video.gate = ChangeGate(changed, video.log)
    start = now()
    video.gate.begin(n, basis, start, True)
    video.log("basis", request=n, frame=basis.frame, start=start, pointer=[x, y])
    await asyncio.sleep(2)
    if mode != "idle":
        report = await board.show(case, "cover" if mode == "restore" else mode)
        video.log("display", request=n, phase=mode, labels=report["labels"])
    if mode == "restore":
        await asyncio.sleep(3)
        report = await board.show(case, "idle")
        video.log("display", request=n, phase="restored", labels=report["labels"])
    await asyncio.sleep(max(0, 8 - (now() - start) / 1e9))
    before = video.current()
    decision = now()
    if not 0 <= decision - before.callback_ns <= 500_000_000:
        raise RuntimeError("Stale source before click")
    veto = video.gate.veto(command, before, decision)
    sent = now()
    received = await board.click(command)
    returned = now()
    await asyncio.sleep(.3)
    after = await video.after(now())
    # Read the three actual views only after the selection. No OCR or board
    # state goes to the model. No frames are written to disk.
    words = [await asyncio.to_thread(ocr, image) for image in (basis, before, after)]
    text = [normalized(" ".join(lines)) for lines in words]
    witnessed = (normalized(target) in text[0] and normalized(received) in text[1]
                 and normalized("Recorded " + received) in text[2])
    video.log(
        "selection", request=n, mode=mode, target=target, received=received, witnessed=witnessed,
        start=start, decision=decision, sent=sent, returned=returned, veto=veto,
        pixel=pixel_test(basis, before, x, y), frames=[basis.frame, before.frame, after.frame],
        words=words,
    )
    print("selection", n, mode, target, received, witnessed, veto, flush=True)


async def run(env, pid, window, log, cases, binary, pilot):
    video = Video(env, pid, window, log)
    video.gate = ChangeGate(changed, log)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await video.after(now())
        log("input_check", **env.controller.verify_input())
        board = Board(env)
        await board.install(binary)
        # Load the guest frameworks before starting the clock on any scene.
        await board.run("import AppKit, ApplicationServices")
        async with nullcontext() if pilot else watch(video):
            for n, case in enumerate(cases, 1):
                await once(video, board, case, n)
        stream.cancel()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("binary", type=Path)
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    if not args.label.isalnum() or not args.binary.is_file():
        parser.error("Provide a new label and a compiled board")
    os.umask(0o077)
    verify()
    manifest = HERE / "revisions/signal.sha256"
    if not args.pilot:
        for f in (manifest, HERE / "frozen.sha256"):
            subprocess.run(["shasum", "-a", "256", "-c", f], cwd=PROJECT, check=True)
    folder = PROJECT / "runs/observer26" / args.label
    folder.mkdir(parents=True, exist_ok=False)
    cases = [sample(args.pilot) for _ in range(1 if args.pilot else 2)]
    plan = dict(
        pilot=args.pilot, cases=cases, manifest=None if args.pilot else sha(manifest),
        binary=sha(args.binary), script=sha(Path(__file__)),
    )
    with (folder / "plan.json").open("x") as f:
        json.dump(plan, f, indent=2)
    for number, block in enumerate(cases):
        root = folder / str(number)
        root.mkdir()
        with (root / "events.jsonl").open("x", buffering=1) as out:
            log = Journal(out)
            log("plan", index=number, digest=sha(folder / "plan.json"))
            if sha(args.binary) != plan["binary"]:
                raise RuntimeError("Changed guest program")
            with guest(root) as parts:
                asyncio.run(run(*parts, log, block, args.binary, args.pilot))


if __name__ == "__main__":
    main()
