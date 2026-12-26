"""Exercise hide, resume, input, export, removal and cancellation on a private desktop."""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

from machine import guest
from storage import PROJECT, verify
from stream_decision.isolation import Witness, verify_guest
from .device import EDITOR, CALCULATOR, hidden_surface
from .editing import Edit, SourceMismatch
from .session import Desktop


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def until(condition, seconds=20):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.04)


async def check(parts, config):
    report = {}
    inputs = asyncio.Queue()
    previews = []
    exported = []
    actions = []
    booted = asyncio.Event()

    def send(kind, **data):
        if kind == "preview":
            previews.append(data["frame"])
        elif kind == "export":
            exported.append(base64.b64decode(data["data"]))
        elif kind == "action":
            actions.append(data["verb"])
        return True

    panel = Desktop(send, config)
    async with asyncio.TaskGroup() as group:
        service = group.create_task(panel.serve(parts, inputs.get))
        await until(lambda: panel.device and panel.device.ready)
        device = panel.device
        require(hidden_surface(device.pid, device.window), "Unexpected render layer")

        def log(event, **data):
            if event == "engine":
                booted.set()
            panel.log(event, **data)

        device.log = log
        await inputs.put({"op": "visible", "show": True})
        await until(lambda: previews)
        initial = ("Transfer " + secrets.token_hex(4)).encode()
        await inputs.put(dict(op="add", bundle=EDITOR, data=base64.b64encode(initial).decode()))
        await until(lambda: device.app == EDITOR and panel.detail.startswith("已切到"))
        from stream_decision.controls import parse
        from environment import InputDenied
        from .device import VERIFY

        # Only this integration test uses guest window geometry. The planner has video only.
        geometry = json.loads(
            await device.call(
                VERIFY
                + """
import Quartz as q,json,AppKit
pid=AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()
windows=q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly,0)
rect=next(w['kCGWindowBounds'] for w in windows
    if w.get('kCGWindowOwnerPID')==pid and w['kCGWindowLayer']==0)
print(json.dumps({str(k):float(v) for k,v in rect.items()}))
""",
                device.generation,
            )
        )
        x = round((geometry["X"] + geometry["Width"] * 0.5) * 1000 / 1279)
        y = round((geometry["Y"] + geometry["Height"] * 0.5) * 1000 / 799)

        def point(x, y):
            return parse(f"click {x} {y}", {"id": "check", "app": "TextEdit"})

        await device.execute(point(x, y), device.current())
        require(await device.saved(device.generation) is True, "Editor focus lost")
        report["inside_click"] = True
        outside = 5 if geometry["X"] > 20 else 995
        require(
            outside * 1.279 < geometry["X"] or outside * 1.279 > geometry["X"] + geometry["Width"],
            "No free space for boundary test",
        )
        try:
            await device.execute(point(outside, 500), device.current())
        except InputDenied:
            report["outside_click_refused"] = True
        else:
            raise RuntimeError("Intercepted point was not rejected")
        await inputs.put(dict(op="visible", show=False))
        await until(lambda: not panel.visible)
        count = len(previews)
        before = device.current()
        require(await device.saved(device.generation) is True, "Import mismatch")
        updated = "修改 " + secrets.token_hex(5)
        wrong = Edit("field", True, initial.decode() + "?", updated)
        require(not await device.matches(wrong, device.generation), "Mismatch not detected")
        try:
            await device.replace_focused(wrong, device.generation)
        except SourceMismatch:
            require(await device.saved(device.generation) is True, "Changed while rejecting")
            require(base64.b64decode(await device.export()) == initial, "Mismatch overwrote file")
            report["misread_refused"] = True
        else:
            raise RuntimeError("Wrong original accepted")
        edit = Edit("field", False, initial.decode(), updated)
        require(await device.matches(edit, device.generation), "Correct original rejected")
        await device.replace_focused(edit, device.generation)
        require(await device.saved(device.generation) is False, "Saved state was inferred")
        save = parse("press cmd+s", {"id": "check", "app": "TextEdit"})
        await device.execute(save, device.current())
        require(await device.saved(device.generation) is True, "Save not confirmed")
        require(len(previews) == count, "Preview data sent after hiding")
        after = device.current()
        require(after.frame > before.frame and after.pixels != before.pixels, "Stale hidden desktop")
        report.update(
            hidden_callbacks=after.frame - before.frame, hidden_preview_frames=len(previews) - count
        )
        await inputs.put(dict(op="visible", show=True))
        await until(lambda: len(previews) > count)
        require(previews[-1] >= after.frame, "Old frame after reveal")
        await inputs.put(dict(op="export"))
        await until(lambda: exported)
        require(exported[-1] == updated.encode(), "Edited document export mismatch")
        report["saved_copy_matches"] = True
        await inputs.put(dict(op="add", bundle=CALCULATOR))
        await until(lambda: device.app == CALCULATOR and "Calculator" in panel.detail)
        await inputs.put(dict(op="remove", bundle=CALCULATOR))
        await until(lambda: panel.detail.startswith("已移出"))
        require(device.app is None and CALCULATOR not in device.selected, "Still authorized")
        report["removed"] = True
        await inputs.put(dict(op="add", bundle=EDITOR))
        await until(lambda: device.app == EDITOR and panel.detail.startswith("已切到"))
        await inputs.put(dict(op="visible", show=False))
        await until(lambda: not panel.visible)
        previous_count = len(actions)
        await inputs.put(dict(op="submit", text="Add a new blank line to this open note."))
        await asyncio.wait_for(booted.wait(), 90)
        token = device.generation
        start = time.monotonic()
        await inputs.put(dict(op="interrupt"))
        await until(lambda: panel.detail.startswith("已打断"), seconds=20)
        report["interrupt_drain_s"] = round(time.monotonic() - start, 3)
        require(token != device.generation and panel.job is None and device.observer is None, "Still active")
        if device.weights:
            require(device.weights._worker is None, "Cancelled worker retained")
            report["cancelled_worker_released"] = True
        try:
            device.check(token)
        except RuntimeError:
            report["stale_generation_refused"] = True
        else:
            raise RuntimeError("Old intent is still valid")
        await device.after(time.monotonic_ns() + 1_000_000_000)
        require(
            len(actions) == previous_count and base64.b64decode(await device.export()) == updated.encode(),
            "Action from a cancelled job",
        )
        report["posted_after_interrupt"] = len(actions) - previous_count
        # A real first key pair is already on its way. Abort the pending paste,
        # drain the first call and prove the next job sees an unchanged document.
        old = device.generation

        async def sequence():
            await device.execute(parse("press cmd+a", {"id": "check", "app": "TextEdit"}), device.current())
            device.check(old)
            await device.execute(
                parse('type "should not run"', {"id": "check", "app": "TextEdit"}), device.current()
            )

        panel.job = asyncio.create_task(sequence())
        await until(lambda: device.lock.locked() and len(actions) > previous_count)
        start = time.monotonic()
        await inputs.put(dict(op="interrupt"))
        await until(lambda: panel.job is None and not device.lock.locked())
        await device.after(time.monotonic_ns() + 200_000_000)
        report["inflight_drain_upper_s"] = round(time.monotonic() - start, 3)
        report["inflight_actions"] = actions[previous_count:]
        require(
            report["inflight_actions"] == ["press"] and await device.saved(device.generation) is True,
            "Cancelled suffix was posted",
        )
        require(base64.b64decode(await device.export()) == updated.encode(), "Unexpected edit during stop")

        # Exercise a user-selected app outside the three fixed shortcuts. The
        # guest itself must refuse a prepared key when another app has focus.
        extra = "com.apple.FontBook"
        await inputs.put(dict(op="add", bundle=extra))
        await until(lambda: device.app == extra and extra in device.instances)
        nav = parse("press tab", {"id": "check", "app": "Generic"})
        code = device.command_code(nav)
        before = device.current()
        await device.execute(nav, before)
        require(device.current().frame > before.frame, "No fresh frame after navigation")
        await inputs.put(dict(op="add", bundle=CALCULATOR))
        await until(lambda: device.app == CALCULATOR and "Calculator" in panel.detail)
        try:
            await device.call(code, device.generation)
        except InputDenied:
            report["other_focus_refused"] = True
        else:
            raise RuntimeError("Different process received the key")
        await inputs.put(dict(op="remove", bundle=extra))
        await until(lambda: panel.detail.startswith("已移出"))
        require(
            extra not in device.instances and extra not in device.selected and device.app == CALCULATOR,
            "Wrong instance removed",
        )
        report["extra_app_revoked"] = True
        await inputs.put(dict(op="quit"))
        await service
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--keep-warm", action="store_true")
    args = parser.parse_args()
    args.modelbest = False
    verify()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=PROJECT / "runs/stream-decision") as temp:
        host = Witness()
        stats = {}
        with guest(Path(temp), private_desktop=True) as parts:
            verify_guest(parts[0], lambda key, **values: stats.update({key: values}))
            stats.update(asyncio.run(check(parts, args)))
        stats.update(host=host.report())
        print(json.dumps(stats, indent=2))
