"""Independent guest-only control diagnostics. Never included in model scores."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
from pathlib import Path

from actions import script
from guest_keys import guest_script
from machine import guest
from scenarios import guest_command, normalized, ocr
from storage import PROJECT, verify
from trial import Video, now

from skydive_agent.actions.parser import parse_action_line

HERE = Path(__file__).resolve().parent
FACTS = PROJECT / "src/skydive_agent/actions/desktop_facts.py"
WORDS = "Lemon Pearl Garden Sunset Copper Winter Silver Summer October Mango Cloud".split()
HAN = "蓝天 青山 新月 大海 春风 飞鸟 小岛 初雪 白云 山谷 秋叶".split()

# All AppKit and input code in this file runs inside the disposable guest.
ALERT = """
ObjC.import("AppKit")
const info = INPUT
function write(path, text) {
  $(text).writeToFileAtomicallyEncodingError(path, true, $.NSUTF8StringEncoding, null)
}
const panel = $.NSAlert.alloc.init
panel.messageText = info.title
const field = $.NSTextField.alloc.initWithFrame($.NSMakeRect(0, 0, 650, 50))
field.font = $.NSFont.systemFontOfSize(31)
panel.accessoryView = field
for (let name of info.labels) {
  const button = panel.addButtonWithTitle(name)
  button.enabled = name !== info.disabled
}
panel.layout
panel.window.initialFirstResponder = field
write(info.output + ".pid", String($.NSProcessInfo.processInfo.processIdentifier))
const index = panel.runModal - 1000
write(info.output, JSON.stringify({index: index, name: info.labels[index], value: ObjC.unwrap(field.stringValue)}))
"""

CHECK = """
import AppKit, json
front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
if front is None or int(front.processIdentifier()) != PID:
    raise RuntimeError("Unexpected guest focus")
"""

FIELD = """
import ApplicationServices as A, Quartz
app = A.AXUIElementCreateApplication(PID)
_, e = A.AXUIElementCopyAttributeValue(app, "AXFocusedUIElement", None)
def read(key):
    return A.AXUIElementCopyAttributeValue(e, key, None)[1]
print(json.dumps(dict(role=read("AXRole"), selected=read("AXSelectedText"), value=read("AXValue"),
    modifiers=hex(Quartz.CGEventSourceFlagsState(0)))))
"""


def sample(index):
    rng = secrets.SystemRandom()
    prefix, duplicate, disabled, destination, left, replacement = rng.sample(WORDS, 6)
    suffix = rng.choice(HAN if index % 2 else WORDS)
    unique = prefix + " " + suffix
    options = [unique, duplicate, disabled, duplicate]
    rng.shuffle(options)
    tail = "".join(rng.sample("ABCDEFGHJKLMNPRSTUVWXYZ", 3))
    base = left + (" " + rng.choice(HAN) if index % 2 else "") + " "
    text = base + tail if index < 2 else tail + " " + base.strip()
    return dict(
        title="Check " + destination, labels=options, disabled=disabled, duplicate=duplicate,
        prefix=prefix, unique=unique, text=text, selection=tail, new=replacement,
        expected=text.replace(tail, replacement), backwards=index < 2,
    )


async def run_one(env, video, case, mode, log):
    params = dict(case, output="/tmp/transfer-" + secrets.token_hex(12))
    code = ALERT.replace("INPUT", json.dumps(params, ensure_ascii=False))
    await guest_command(env, f"""
import subprocess, pathlib, plistlib
path = {params['output']!r}
bundle = path + ".app"
with open(path + ".err", "x") as output:
    subprocess.run(["/usr/bin/osacompile", "-l", "JavaScript", "-o", bundle, "-e", {code!r}], check=True)
    info = pathlib.Path(bundle, "Contents/Info.plist")
    data = plistlib.loads(info.read_bytes())
    data["CFBundleIdentifier"] = "org.miniskydive.tests." + pathlib.Path(path).name
    info.write_bytes(plistlib.dumps(data))
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", bundle], check=True, stderr=output)
    subprocess.run(["/usr/bin/open", "-n", bundle], stderr=output, check=True)
""")

    async def read():
        return json.loads(await guest_command(env, guard + FIELD))

    async def dispatch(line):
        mapper = script if mode == "legacy" else guest_script
        body = mapper(parse_action_line(line), (1280, 800), native=True)
        await guest_command(env, guard + body)
        await asyncio.sleep(0.15)

    async def evidence():
        view = await video.after(now())
        lines = await asyncio.to_thread(ocr, view)
        return dict(frame=view.frame, ocr=lines)

    async def press(name):
        response = await guest_command(env, guard + f"""
ns = {{}}
exec({FACTS.read_text()!r}, ns)
print(json.dumps(ns["click_ax_control"]({name!r})))
""")
        return json.loads(response)

    for _ in range(12):
        await asyncio.sleep(0.4)
        status = json.loads(await guest_command(env, f"""
import AppKit, json, pathlib
path = pathlib.Path({params['output']!r} + ".pid")
proc = int(path.read_text()) if path.exists() else -1
front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
active = bool(front and int(front.processIdentifier()) == proc)
target = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(proc)
if not active and target and path.exists():
    target.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
print(json.dumps(dict(active=active, pid=proc, app=str(front.localizedName()) if front else None,
    target=str(target.bundleIdentifier()) if target else None,
    error=pathlib.Path({params['output']!r} + ".err").read_text()[-480:])))
"""))
        if status["active"] and status["target"] not in (None, "", "None"):
            guard = f"PID={status['pid']}\n" + CHECK
            break
    else:
        log("not_ready", **status, **(await evidence()))
        raise RuntimeError("Dialog not active")
    await asyncio.sleep(0.45)
    field = await read()
    first = await evidence()
    log("ready", mode=mode, field=field, **first)
    if field["role"] != "AXTextField" or field["value"] or not first["ocr"]:
        raise RuntimeError("Check guest fixture before input")
    def line(text):
        return 'type ' + json.dumps(text, ensure_ascii=False)

    log("begin", mode=mode)
    await dispatch(line(case["text"]))
    before = await read()
    direction = "LEFT" if case["backwards"] else "RIGHT"
    await dispatch("hotkey CMD+" + ("RIGHT" if case["backwards"] else "LEFT"))
    for _ in case["selection"]:
        await dispatch("hotkey SHIFT+" + direction)
    selected = await read()
    await dispatch(line(case["new"]))
    edited = await read()
    screen = await evidence()
    log("edited", before=before, selected=selected, edited=edited, **screen)
    denied = []
    for k in ("prefix", "duplicate", "disabled"):
        ok, reason = await press(case[k])
        if ok:
            raise RuntimeError("Ambiguous or unavailable control pressed")
        remains = await read()
        proof = await evidence()
        denied.append(reason.split(":")[0])
        log("declined", probe=k, reason=reason, unchanged=edited == remains, **proof)
        if edited != remains:
            raise RuntimeError("Unexpected edit during AX refusal")
    ok, reason = await press(case["unique"])
    if not ok:
        raise RuntimeError(reason)
    await asyncio.sleep(0.55)
    received = json.loads(await guest_command(env, f"import pathlib; print(pathlib.Path({params['output']!r}).read_text())"))
    final = await evidence()
    typed = (
        before["value"] == case["text"] and selected["selected"] == case["selection"]
        and edited["value"] == received["value"] == case["expected"]
    )
    visible = normalized(case["expected"]) in normalized(" ".join(screen["ocr"]))
    controls = (
        denied == ["ax_control_not_found", "ax_control_ambiguous", "ax_control_not_found"]
        and received["name"] == case["unique"]
        and normalized(case["title"]) in normalized(" ".join(first["ocr"]))
        and normalized(case["title"]) not in normalized(" ".join(final["ocr"]))
        and first["frame"] < screen["frame"] < final["frame"]
    )
    log("end", mode=mode, received=received, typed=typed, visible=visible, controls=controls, **final)


async def run(env, pid, window, case, mode, log):
    video = Video(env, pid, window, lambda *a, **kw: None)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await video.after(now())
        env.controller.verify_input()
        await run_one(env, video, case, mode, log)
        stream.cancel()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    if not args.label.isalnum():
        parser.error("expected new alphanumeric label")
    os.umask(0o077)
    verify()
    folder = PROJECT / "runs/observer26" / args.label
    folder.mkdir(parents=True, exist_ok=False)
    paths = [FACTS, Path(__file__), HERE / "guest_keys.py", HERE.parent / "actions.py", HERE / "revisions/TRANSFER.md"]
    cases = [sample(i) for i in range(1 if args.pilot else 4)]
    with (folder / "events.jsonl").open("x", buffering=1) as f:
        def log(kind, **data):
            f.write(json.dumps(dict(event=kind, **data), ensure_ascii=False) + "\n")
            print(kind, {k: v for k, v in data.items() if k in {"mode", "index", "typed", "visible", "controls"}})

        log("plan", pilot=args.pilot, cases=cases, code={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
        # Arrow keys can leave flags in the guest session after an app exits.
        # Every method gets a new guest, even within a pair.
        for i, case in enumerate(cases):
            order = ("legacy", "explicit") if i % 2 == 0 else ("explicit", "legacy")
            log("pair", index=i, order=order)
            for mode in order:
                root = folder / f"{i}-{mode}"
                root.mkdir()
                with guest(root) as parts:
                    asyncio.run(run(*parts, case, mode, log))


if __name__ == "__main__":
    main()
