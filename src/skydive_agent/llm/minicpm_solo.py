"""Independent ModelBest duplex controller, without a chat model or fallback."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import numpy as np
import websockets
from PIL import Image

from .minicpm_observer import ENDPOINT, SILENCE, _encode, _key

TOOLS = {
    "open_app": ("name", "启动或切换独立窗口，name 为 Chrome 或 PowerPoint"),
    "search_images": ("query", "在独立 Chrome 窗口检索图片，query 为公开的检索词"),
    "click_ax": ("label", "按下当前窗口中唯一可见的同名控件"),
    "key": ("key", "向独立演示窗口发送一个允许的键或组合键"),
    "type": ("text", "在当前演示文稿编辑位置输入文本"),
    "write_fields": ("text", "按顺序填写当前页的空占位符，用 | 分隔标题和正文"),
    "save": (None, "打开新文稿保存界面"),
    "done": (None, "报告已核对保存结果"),
    "blocked": (None, "报告无法继续"),
}


def speech(text: str) -> list[str]:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "instruction.wav"
        subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(path), "--file-format=WAVE",
                        "--data-format=LEI16@16000"], input=text, text=True, timeout=20, check=True)
        with wave.open(str(path)) as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                raise ValueError("Unexpected speech format")
            samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").astype("<f4") / 32768
    return [base64.b64encode(samples[start:start + 16000].tobytes().ljust(64000, b"\0")).decode("ascii")
            for start in range(0, len(samples), 16000)]


def session_init(instructions: str, tools=None) -> dict:
    single = [{"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {field: {"type": "string"}} if field else {},
                       "required": [field] if field else [], "additionalProperties": False},
    }} for name, (field, description) in (TOOLS if tools is None else tools).items()]
    return {"type": "session.init", "payload": {
        "fc_duplex": True, "generate_audio": False,
        "system": {
            "segments": [{"kind": "text", "text": instructions}],
            "tools": single if tools is not None else [{"type": "function", "function": {
                "name": "desktop", "description": "按顺序执行一组当前界面可用的桌面操作，每个字符串是一条命令。",
                "parameters": {"type": "object", "properties": {
                    "actions": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 6},
                }, "required": ["actions"], "additionalProperties": False},
            }}, *single],
        },
    }}


def parse_plan(event: dict, tools=None) -> list[str] | None:
    call = event.get("call")
    if event.get("error") or not isinstance(call, dict) or not isinstance(call.get("name"), str):
        return None
    args = call.get("arguments")
    name = call["name"]
    if not isinstance(args, dict):
        return None
    definitions = TOOLS if tools is None else tools
    if name in definitions:
        field = definitions[name][0]
        if field is None:
            return [name] if not args else None
        value = args.get(field)
        if set(args) != {field} or not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 480:
            return None
        return [f"{name} {value.strip()}"]
    if tools is not None or name != "desktop" or set(args) != {"actions"}:
        return None
    actions = args["actions"]
    if not isinstance(actions, list) or not 1 <= len(actions) <= 6:
        return None
    if not all(isinstance(item, str) and item.strip() and len(item) <= 500 and item.isprintable() for item in actions):
        return None
    return [item.strip() for item in actions]


@dataclass(frozen=True)
class View:
    image: Image.Image
    epoch: int
    captured: float


@dataclass(frozen=True)
class PendingCall:
    event: dict
    source: int | None
    received: float


class SoloController:
    tools = None

    def __init__(self, instructions: str, view: Callable[[], View],
                 dispatch: Callable[[list[str], int], Awaitable[str]], log: Callable):
        self.instructions = instructions
        self.view = view
        self.dispatch = dispatch
        self.log = log
        self.sent = self.committed = self.calls = 0
        self.sources: dict[str, int] = {}
        self.progress = 0.0
        self.last_commit = 0.0
        self.busy = False
        self.cue = []

    async def send(self, socket, audio: list[str]) -> None:
        while True:
            started = time.monotonic()
            view = self.view()
            if started - view.captured > 3:
                raise RuntimeError("video_stalled")
            if started - self.last_commit > 12:
                raise RuntimeError("no_video_commits")
            buffer = io.BytesIO()
            view.image.save(buffer, "JPEG", quality=85)
            ident = f"frame_{self.sent}"
            self.sources[ident] = view.epoch
            await socket.send(json.dumps({"type": "input.append", "input": {
                "input_id": ident, "video_frames": [_encode(buffer.getvalue())],
                "audio_base64": audio[self.sent] if self.sent < len(audio) else self.cue.pop(0) if self.cue else SILENCE,
            }}))
            self.sent += 1
            await asyncio.sleep(max(0.1, 1 - (time.monotonic() - started)))

    async def receive(self, socket) -> str:
        pending = asyncio.Queue[PendingCall](maxsize=8)
        reader = asyncio.create_task(self._read_events(socket, pending))
        worker = asyncio.create_task(self._execute_calls(socket, pending, reader))
        try:
            finished, _ = await asyncio.wait((reader, worker), return_when=asyncio.FIRST_COMPLETED)
            if reader in finished:
                reader.result()
                raise RuntimeError("connection_lost")
            return worker.result()
        finally:
            reader.cancel()
            worker.cancel()
            await asyncio.gather(reader, worker, return_exceptions=True)

    async def _read_events(self, socket, pending: asyncio.Queue[PendingCall]) -> None:
        units, calls, seen = {}, {}, set()
        async for raw in socket:
            received = time.monotonic()
            event = json.loads(raw)
            kind = event.get("type")
            index = event.get("unit_index")
            ident = event.get("tool_call_id")
            if kind in {"error", "session.closed"}:
                reason = event.get("code") or event.get("reason")
                self.log("remote_close", reason=reason if reason in ("queue_full", "worker_busy", "session_failed",
                         "timeout", "input_mode_error", "model_protocol_error", "backend_error", "worker_removed") else kind)
                raise RuntimeError("realtime_closed")
            if kind == "response.unit.started":
                units[index] = self.sources.pop(event.get("input_id"), None)
            elif kind == "response.unit.committed" and units.pop(index, None) is not None:
                self.committed += 1
                self.last_commit = time.monotonic()
            elif kind == "response.tool_call.begin" and isinstance(ident, str):
                calls[ident] = units.get(index), received
                self.log("tool_begin", call_id=ident, source=units.get(index))
            elif kind == "response.tool_call.done" and isinstance(ident, str) and ident not in seen:
                seen.add(ident)
                source, began = calls.pop(ident, (None, None))
                if pending.full():
                    raise RuntimeError("tool_queue_full")
                pending.put_nowait(PendingCall(event, source, received))
                self.log("tool_received", call_id=ident, source=source,
                         begin_to_done_ms=round((received - began) * 1000) if began is not None else None)

    async def _execute_calls(self, socket, pending: asyncio.Queue[PendingCall], reader: asyncio.Task) -> str:
        failures = 0
        while True:
            item = await pending.get()
            if reader.done():
                raise RuntimeError("connection_lost")
            event, source = item.event, item.source
            ident = event["tool_call_id"]
            started = time.monotonic()
            self.calls += 1
            plan = parse_plan(event, self.tools)
            if not plan:
                call = event.get("call") or {}
                self.log("invalid_plan", name=call.get("name") if isinstance(call, dict) else None,
                         error=str(event.get("error"))[:120])
                feedback = ("invalid_plan: use the declared tool and string field" if self.tools is not None
                            else 'invalid_plan: use desktop with {"actions":["verb argument"]} format')
            elif source is None:
                feedback = "unknown_video_source"
            elif source != self.view().epoch and not (len(plan) == 1 and plan[0].startswith("search_images ")):
                self.log("stale", source=source, current=self.view().epoch, verbs=[action.split()[0] for action in plan])
                feedback = "screen_changed_reobserve"
            else:
                self.log("plan", actions=plan, epoch=source)
                self.busy = True
                try:
                    feedback = await self.dispatch(plan, source)
                finally:
                    self.busy = False
            self.log("tool_result", call_id=ident, outcome=feedback, queue_ms=round((started - item.received) * 1000),
                     execution_ms=round((time.monotonic() - started) * 1000))
            await socket.send(json.dumps({"type": "input.tool_result", "tool_call_id": ident,
                                          "content": feedback}, ensure_ascii=False))
            self.progress = time.monotonic()
            if feedback in {"claimed_complete", "blocked", "review_ready"}:
                return feedback
            if feedback != "screen_changed_reobserve":
                failures = 0 if feedback.startswith(("observed change", "page ")) else failures + 1
            if failures >= 3:
                return "repeated_failure"
            if self.calls >= 60:
                return "call_limit"

    async def run(self, goal: str, *, speech_mode: str = "full") -> str:
        if speech_mode == "full":
            spoken = goal
            instructions = self.instructions + "\n本次用户语音的逐字转录（同一条任务，专有名词以文字为准）：" + goal
        elif speech_mode == "cue":
            spoken = "请开始。"
            instructions = self.instructions + "\n本次用户任务全文（语音仅为开始信号，按以下文字执行）：" + goal
        else:
            raise ValueError("unsupported_speech_mode")
        audio = await asyncio.to_thread(speech, spoken)
        header = "additional_headers" if int(websockets.__version__.split('.')[0]) >= 14 else "extra_headers"
        async with websockets.connect(ENDPOINT, **{header: {"Authorization": f"Bearer {_key()}"}},
                                      open_timeout=10, close_timeout=1) as socket:
            await socket.send(json.dumps(session_init(instructions, self.tools), ensure_ascii=False))
            async with asyncio.timeout(20):
                while True:
                    event = json.loads(await socket.recv())
                    if event["type"] == "session.created":
                        break
                    if event["type"] != "session.queue_done":
                        raise RuntimeError("session_init_failed")
            self.log("connected", model="MiniCPM-o-5.5", speech_mode=speech_mode, speech_units=len(audio))
            self.last_commit = time.monotonic()
            self.progress = self.last_commit + len(audio)
            sender = asyncio.create_task(self.send(socket, audio))
            receiver = asyncio.create_task(self.receive(socket))
            try:
                while True:
                    finished, _ = await asyncio.wait((sender, receiver), timeout=1, return_when=asyncio.FIRST_COMPLETED)
                    if sender in finished:
                        sender.result()
                    if receiver in finished:
                        return receiver.result()
                    if not self.busy and time.monotonic() - self.progress > 30:
                        return "no_further_tool_call"
            finally:
                sender.cancel()
                receiver.cancel()
                await asyncio.gather(sender, receiver, return_exceptions=True)
                try:
                    await socket.send('{"type":"session.close"}')
                except websockets.ConnectionClosed:
                    pass
