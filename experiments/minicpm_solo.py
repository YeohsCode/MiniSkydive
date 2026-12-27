"""Billable MiniCPM-only diagnostic. No desktop event injection or external action targets."""
import argparse
import asyncio
import base64
import io
import json
import random
import subprocess
import tempfile
import time
import wave
from contextlib import aclosing
from pathlib import Path

import AppKit
import numpy as np
import websockets
from PIL import ImageChops

from helljumper.platforms.macos.capture import capture
from skydive_agent.llm.minicpm_observer import ENDPOINT, SILENCE, _encode, _key


def session_init(sequence):
    spec = {"type": "integer", "enum": [1, 2, 3, 4]}
    field = "ids" if sequence else "id"
    instruction = ("读出目标旁边的数字编号。只调用一次 toggle，按任务顺序给出全部目标编号数组。执行器逐项核实。"
                   if sequence else "读出目标旁边的数字编号，调用一次 toggle。每次只操作一项。等待新画面确认结果后，再操作下一项。")
    if sequence:
        spec = {"type": "array", "items": spec, "minItems": 1, "maxItems": 4, "uniqueItems": True}
    return {"type": "session.init", "payload": {
        "fc_duplex": True, "generate_audio": False,
        "system": {
            "segments": [{"kind": "text", "text": (
                "你是界面操作助手。请看实时窗口视频。无需等待语音，立即操作。"
                "先勾选 PHOTO，再勾选 NOTES，其他选项不要改动。"
                f"{instruction}完成后不再调用工具。不要讲话。"
            )}],
            "tools": [{"type": "function", "function": {
                "name": "toggle", "description": "切换界面中指定编号的复选框",
                "parameters": {"type": "object", "properties": {field: spec},
                               "required": [field], "additionalProperties": False},
            }}],
        },
    }}


OPTIONS = ("PHOTO", "TITLE", "NOTES", "VIDEO")


def spoken_instruction():
    with tempfile.TemporaryDirectory() as directory:
        filename = Path(directory) / "task.wav"
        subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(filename), "--file-format=WAVE",
                        "--data-format=LEI16@16000", "请先勾选 PHOTO，再勾选 NOTES。"], check=True)
        with wave.open(str(filename)) as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                raise ValueError("Unexpected audio format")
            samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype("<f4") / 32768
    return [base64.b64encode(samples[start:start + 16000].tobytes().ljust(64000, b"\0")).decode("ascii")
            for start in range(0, len(samples), 16000)]


def create_panel(names):
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
    app.finishLaunching()
    panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        ((80, 100), (640, 360)), AppKit.NSWindowStyleMaskNonactivatingPanel | AppKit.NSWindowStyleMaskBorderless,
        AppKit.NSBackingStoreBuffered, False,
    )
    panel.setReleasedWhenClosed_(False)
    panel.setHidesOnDeactivate_(False)
    panel.setIgnoresMouseEvents_(True)
    controls = {}
    for number, name in enumerate(names, 1):
        button = AppKit.NSButton.checkboxWithTitle_target_action_(f"{number}     {name}", None, None)
        button.setControlSize_(AppKit.NSControlSizeLarge)
        button.setFont_(AppKit.NSFont.boldSystemFontOfSize_(30))
        button.setFrame_(((125, 360 - number * 80), (400, 54)))
        panel.contentView().addSubview_(button)
        controls[number] = button
    panel.orderBack_(None)
    panel.display()
    AppKit.NSRunLoop.currentRunLoop().runUntilDate_(AppKit.NSDate.dateWithTimeIntervalSinceNow_(0.2))
    if panel.windowNumber() <= 0 or not panel.isVisible():
        raise RuntimeError("Private panel not available")
    return panel, controls


async def diagnostic(names, spoken, sequence):
    audio = spoken_instruction() if spoken else []
    panel, controls = create_panel(names)
    latest = None
    changes = []
    rejected = []
    sent = committed = 0
    started = time.monotonic()

    async def watch():
        nonlocal latest
        async with aclosing(capture(8, window=panel.windowNumber(), max_width=640, capture_fps=8)) as stream:
            async for sample in stream:
                if sample.discontinuity or sample.pixels.size != (640, 360):
                    raise RuntimeError("Invalid test-window stream")
                latest = time.monotonic(), sample.pixels
        raise RuntimeError("Test-window stream stopped")

    async def send_video(socket):
        nonlocal sent
        while True:
            if latest is None:
                await asyncio.sleep(0.02)
                continue
            stamp, image = latest
            if time.monotonic() - stamp > 2:
                raise RuntimeError("Stale test-window stream")
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=88)
            await socket.send(json.dumps({"type": "input.append", "input": {
                "input_id": f"frame_{sent}", "video_frames": [_encode(buffer.getvalue())],
                "audio_base64": audio[sent] if sent < len(audio) else SILENCE,
            }}))
            sent += 1
            await asyncio.sleep(1)

    async def apply_plan(numbers):
        basis = latest[1]
        original = {number: controls[number].state() for number in numbers}
        for number in numbers:
            stamp, before = latest
            button = controls[number]
            region = (110, number * 80 - 54, 525, number * 80)
            if (time.monotonic() - stamp >= 1 or not button.isEnabled() or button.state() != original[number]
                    or ImageChops.difference(basis.crop(region), before.crop(region)).getbbox()):
                return "target changed; stopped"
            button.performClick_(None)
            panel.display()
            acted = time.monotonic()
            row = (110, number * 80 - 54, 168, number * 80)
            verified = False
            while time.monotonic() - acted < 2:
                await asyncio.sleep(0.04)
                stamp, after = latest
                if stamp > acted + 0.15 and button.state() != original[number]:
                    diff = ImageChops.difference(before.crop(row), after.crop(row)).convert("L")
                    if sum(diff.histogram()[30:]) > 30:
                        verified = True
                        break
            changes.append({"seconds": round(time.monotonic() - started, 3), "id": number,
                            "label": names[number - 1], "video_verified": verified})
            if not verified:
                return "effect unverified; stopped"
        return "executed"

    async def operate(socket):
        nonlocal committed
        inputs, calls, seen = {}, {}, set()
        next_input = 0
        async for raw in socket:
            event = json.loads(raw)
            kind = event["type"]
            index = event.get("unit_index")
            call_id = event.get("tool_call_id")
            if kind in {"error", "session.closed"}:
                raise RuntimeError("Realtime session unavailable")
            if kind == "response.unit.started":
                inputs[index] = int(event["input_id"].removeprefix("frame_"))
            elif kind == "response.unit.committed":
                committed += 1
            elif kind == "response.tool_call.begin":
                calls[call_id] = inputs.get(index, -1)
            elif kind == "response.tool_call.done" and isinstance(call_id, str) and call_id not in seen:
                seen.add(call_id)
                call = event.get("call") if isinstance(event.get("call"), dict) else {}
                args = call.get("arguments") or {}
                numbers = (args.get("ids") if sequence else [args.get("id")]) if isinstance(args, dict) else None
                source = calls.pop(call_id, -1)
                valid = (not event.get("error") and call.get("name") == "toggle" and isinstance(numbers, list)
                         and 0 < len(numbers) <= 4 - len(changes) and set(args) == {"ids" if sequence else "id"}
                         and all(type(number) is int and number in controls for number in numbers)
                         and len(set(numbers)) == len(numbers))
                fresh = next_input <= source < sent and latest is not None and time.monotonic() - latest[0] < 1
                if valid and fresh:
                    feedback = await apply_plan(numbers)
                    next_input = sent
                else:
                    feedback = ("stale observation; not executed. Check the latest video and decide again."
                                if valid else "invalid tool call; not executed")
                    rejected.append({"seconds": round(time.monotonic() - started, 3), "source": source,
                                     "minimum": next_input, "ids": numbers if valid else None, "reason": feedback})
                await socket.send(json.dumps({"type": "input.tool_result", "tool_call_id": call_id,
                                              "content": feedback}))
                if len(changes) >= 4:
                    return

    workers = []
    try:
        header = "additional_headers" if int(websockets.__version__.split('.')[0]) >= 14 else "extra_headers"
        async with websockets.connect(ENDPOINT, **{header: {"Authorization": f"Bearer {_key()}"}},
                                      open_timeout=10, close_timeout=1) as socket:
            await socket.send(json.dumps(session_init(sequence), ensure_ascii=False))
            async with asyncio.timeout(15):
                while True:
                    event = json.loads(await socket.recv())
                    if event["type"] == "session.created":
                        break
                    if event["type"] != "session.queue_done":
                        raise RuntimeError("Realtime session init failed")
            workers = [asyncio.create_task(job) for job in (watch(), send_video(socket), operate(socket))]
            finished, _ = await asyncio.wait(workers, timeout=18, return_when=asyncio.FIRST_COMPLETED)
            for worker in finished:
                worker.result()
            await socket.send(json.dumps({"type": "session.close"}))
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        selected = [names[number - 1] for number, button in controls.items() if button.state()]
        panel.close()
    success = (committed >= 2 and [item["label"] for item in changes] == ["PHOTO", "NOTES"]
               and all(item["video_verified"] for item in changes) and set(selected) == {"PHOTO", "NOTES"})
    print(json.dumps({"model": "MiniCPM-o-5.5", "spoken": spoken, "sequence": sequence, "layout": names, "sent": sent, "committed": committed,
                      "changes": changes, "rejected": rejected, "selected": selected, "passed": success}), flush=True)
    return success


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--spoken", action="store_true")
    parser.add_argument("--sequence", action="store_true")
    parser.add_argument("--layout", nargs=4, choices=OPTIONS)
    args = parser.parse_args()
    if args.layout and set(args.layout) != set(OPTIONS):
        parser.error("Use each option once")
    layout = args.layout or random.SystemRandom().sample(OPTIONS, 4)
    raise SystemExit(0 if asyncio.run(diagnostic(layout, args.spoken, args.sequence)) else 1)
