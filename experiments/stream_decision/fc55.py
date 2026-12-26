"""One ModelBest 5.5 FC session. Only committed calls can reach the guest."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import ipaddress
import json
import re
import socket
import stat
import sys
import time
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


HOST = "api.modelbest.cn"
MODEL = "MiniCPM-o-5.5"
ENDPOINT = f"wss://{HOST}/v1/realtime?model={MODEL}&mode=omni"
SILENCE = base64.b64encode(bytes(16000 * 4)).decode("ascii")
KEY_FILE = Path(__file__).resolve().parents[2] / ".env.dev"


def private_lines(path):
    if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("Use a private .env.dev (0600)")
    return path.read_text().splitlines()


def private_key(path=KEY_FILE):
    keys = [s.partition("=")[2].strip() for s in private_lines(path) if s.startswith("MODELBEST_API_KEY=")]
    if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9._/+=-]+", keys[0]):
        raise ValueError("Expected one MODELBEST_API_KEY in .env.dev")
    return keys[0]


def private_route(path=KEY_FILE):
    """Optional local interface and public endpoint address for this WSS client only."""
    lines = private_lines(path)
    fields = []
    for setting in ("MODELBEST_INTERFACE", "MODELBEST_IPV4"):
        values = [s.partition("=")[2].strip() for s in lines if s.startswith(setting + "=")]
        if len(values) > 1 or (values and not values[0]):
            raise ValueError("Ambiguous ModelBest route")
        fields.append(values[0] if values else None)
    interface, ipv4 = fields
    if not interface and not ipv4:
        return None, None
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", interface or "") or not ipv4:
        raise ValueError("Incomplete ModelBest route")
    if not ipaddress.IPv4Address(ipv4).is_global:
        raise ValueError("ModelBest requires a public IPv4 address")
    return interface, ipv4


class FixedEndpoint(connect):
    def process_redirect(self, exc):
        # Never forward the bearer credential or guest feed to a redirect.
        return exc


async def bound_socket(interface, ipv4):
    """Optional per-connection macOS route. TLS still verifies api.modelbest.cn."""
    if sys.platform != "darwin" or not ipaddress.IPv4Address(ipv4).is_global:
        raise ValueError("Expected the public IPv4 address of the API on macOS")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(
            socket.IPPROTO_IP, getattr(socket, "IP_BOUND_IF", 25), socket.if_nametoindex(interface)
        )
        sock.setblocking(False)
        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (ipv4, 443)), 10)
        return sock
    except BaseException:
        sock.close()
        raise


def initialize(system, *, editor=False, browser=False):
    tool = dict(
        name="desktop_step",
        description="Execute one MiniSkydive action in the displayed macOS guest.",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Exactly one command line in the stated syntax."}
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    finish = dict(
        name="finish_task",
        description="Required to end the task. Check the new screen first. Report blocked if unable to proceed.",
        parameters={
            "type": "object",
            "properties": {"status": {"type": "string", "enum": ["completed", "blocked"]}},
            "required": ["status"],
            "additionalProperties": False,
        },
    )
    tools = [tool, finish]
    if browser:
        tools.insert(
            0,
            dict(
                name="open_page",
                description="Open exactly the HTTPS URL provided by the user in Safari.",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
            ),
        )
    if editor:
        tools.insert(
            0,
            {
                "name": "edit_text",
                "description": "Replace visible text. Transcribe the exact original into before. Use field for the entire document or selection for the selection. Save only if requested.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "enum": ["field", "selection"]},
                        "before": {
                            "type": "string",
                            "description": "Exact original, including spaces and punctuation. Empty only when inserting.",
                        },
                        "text": {"type": "string"},
                        "save": {"type": "boolean"},
                    },
                    "required": ["scope", "before", "text", "save"],
                    "additionalProperties": False,
                },
            },
        )
    return {
        "type": "session.init",
        "payload": {
            "fc_duplex": True,
            "generate_audio": False,
            "max_slice_nums": 4,
            "system": {
                "segments": [{"kind": "text", "text": system}],
                "tools": [{"type": "function", "function": f} for f in tools],
            },
        },
    }


def video_unit(input_id, image, compact=False):
    if image.size != (1280, 800) or image.mode != "RGB":
        raise ValueError("Unexpected guest video format")
    buf = io.BytesIO()
    if compact:
        image = image.resize((800, 500))
    image.save(buf, format="JPEG", quality=78 if compact else 85)
    return {
        "type": "input.append",
        "input": {
            "input_id": input_id,
            "audio_base64": SILENCE,
            "video_frames": [base64.b64encode(buf.getvalue()).decode("ascii")],
        },
    }


def action_of(msg):
    call = msg.get("call")
    if msg.get("error") or not isinstance(call, dict):
        return None
    args = call.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if not isinstance(args, dict):
        return None
    if call.get("name") == "open_page" and not args:
        return "open_page"
    if call.get("name") == "edit_text" and set(args) == {"scope", "before", "text", "save"}:
        if (
            args["scope"] not in ("field", "selection")
            or type(args["save"]) is not bool
            or not isinstance(args["before"], str)
            or not isinstance(args["text"], str)
        ):
            return None
        return "edit_text {} {} {} {}".format(
            args["scope"],
            "save" if args["save"] else "draft",
            json.dumps(args["before"], ensure_ascii=False),
            json.dumps(args["text"], ensure_ascii=False),
        )
    if call.get("name") == "finish_task" and set(args) == {"status"} and isinstance(args["status"], str):
        return {"completed": "done", "blocked": "escalate"}.get(args["status"])
    if call.get("name") != "desktop_step" or set(args) != {"action"}:
        return None
    line = args["action"]
    if not isinstance(line, str) or not 0 < len(line) <= 2048 or len(line.strip().splitlines()) != 1:
        return None
    return line.strip()


async def send(ws, message):
    await asyncio.wait_for(ws.send(json.dumps(message, ensure_ascii=False)), 5)


@contextlib.asynccontextmanager
async def session(system, log, *, approved, interface=None, ipv4=None, editor=False, browser=False):
    if not approved or bool(interface) != bool(ipv4):
        raise ValueError("Explicit ModelBest consent required. Supply both route parameters or neither.")
    auth = {"Authorization": "Bearer " + private_key()}
    if not interface:
        interface, ipv4 = private_route()
    start = time.monotonic()
    async with contextlib.AsyncExitStack() as stack:
        route = {}
        if interface:
            sock = stack.enter_context(await bound_socket(interface, ipv4))
            route = dict(sock=sock, server_hostname=HOST)
        try:
            ws = await stack.enter_async_context(
                FixedEndpoint(
                    ENDPOINT, additional_headers=auth, proxy=None, open_timeout=20, close_timeout=4, **route
                )
            )
        except InvalidStatus as exc:
            raise RuntimeError(f"ModelBest HTTP {exc.response.status_code}") from None
        try:
            await send(ws, initialize(system, editor=editor, browser=browser))
            async with asyncio.timeout(40):
                while True:
                    reply = json.loads(await ws.recv())
                    if reply.get("type") != "session.queue_done":
                        break
            config = reply.get("session_config", {})
            if (
                reply.get("type") != "session.created"
                or reply.get("mode") != "full_duplex"
                or config.get("input_mode") != "omni"
                or config.get("generate_audio") is not False
                or config.get("fc_duplex") is False
                or config.get("model", MODEL) != MODEL
                or config.get("unit_policy", {}).get("unit_sec", 1) != 1
            ):
                raise RuntimeError("Server did not accept the requested duplex session")
            log(
                "engine",
                model=MODEL,
                family=reply.get("model_family"),
                mode=reply["mode"],
                startup=time.monotonic() - start,
                slices_requested=4,
                slices_ack=config.get("max_slice_nums"),
            )
            yield ws
        finally:
            with contextlib.suppress(Exception):
                await send(ws, {"type": "session.close"})


class Calls:
    """Associate cross-unit calls with their start frame, then wait for commit."""

    def __init__(self, log, *, serial=False):
        self.log, self.frames, self.opened, self.seen = log, {}, {}, set()
        self.serial = serial
        self.redundant, self.rejected = set(), []
        self.awaiting = set()
        self.active = self.completed = self.required = None
        self.index = -1
        self.task_seen = False
        self.idle = self.reminders = 0
        self.terminal = None
        self.speaking = False

    def accept(self, e):
        typ = e["type"]
        if typ in ("response.warning", "error", "session.error", "session.closed"):
            self.log("server_stop", kind=typ, code=e.get("code"), reason=e.get("reason"))
            raise RuntimeError("FC session stopped before a safe commit")
        if typ == "response.unit.metrics":
            self.log(
                "metrics",
                unit=e.get("unit_index"),
                cache=e.get("kv_cache_length"),
                wall_ms=e.get("wall_clock_ms"),
                prefill_ms=e.get("prefill_submit_ms"),
            )
        if typ in ("response.spoken.end", "response.non_spoken.end"):
            self.log(
                "slot",
                unit=self.index,
                reason=e.get("reason"),
                spoken_chars=len(e.get("full_text") or "") if typ == "response.spoken.end" else 0,
            )
            if typ == "response.spoken.end":
                self.speaking = e.get("reason") == "slot_eos"
                # Speech is never an input command. Accept a terminal status
                # only as a complete turn after the model consumed the result.
                if (
                    e.get("reason") == "turn_eos"
                    and self.task_seen
                    and self.active
                    and e.get("unit_index") == self.index
                    and self.required is None
                    and not self.opened
                    and not self.completed
                ):
                    text = (e.get("full_text") or "").strip().upper().rstrip("。.!！")
                    self.terminal = {"DONE": "done", "BLOCKED": "escalate"}.get(text)
            else:
                self.idle = (
                    self.idle + 1
                    if self.task_seen
                    and not self.speaking
                    and not self.required
                    and not self.opened
                    and not self.completed
                    and e.get("reason") == "no_action"
                    else 0
                )
        if typ == "response.unit.started":
            if self.active or e["unit_index"] != self.index + 1 or e["input_id"] not in self.frames:
                raise RuntimeError("Unmatched unit")
            self.index = e["unit_index"]
            self.active = self.frames.pop(e["input_id"])
            goals = e.get("standalone_events") or []
            results = e.get("tool_events") or []
            self.awaiting.difference_update(
                q.get("tool_call_id") for q in results if q.get("type") == "tool_result"
            )
            self.task_seen |= any(q.get("event_id") == "task" for q in goals)
            ack = self.required and any(
                q.get("tool_call_id") == self.required and q.get("type") == "tool_result" for q in results
            )
            if ack:
                self.required = None
            self.log(
                "unit",
                unit=self.index,
                frame=self.active.frame,
                goal=self.task_seen,
                result_ack=bool(ack),
                pending=bool(self.required),
            )
        if typ in ("response.tool_call.begin", "response.tool_call.done", "response.unit.committed"):
            if not self.active or e.get("unit_index") != self.index:
                raise RuntimeError("Event outside current unit")
        if typ == "response.tool_call.begin":
            self.idle = 0
            name = e["tool_call_id"]
            if not isinstance(name, str) or not name or name in self.seen:
                raise RuntimeError("Duplicate or missing tool identifier")
            self.seen.add(name)
            if self.serial and (
                self.opened
                or self.completed
                or self.redundant
                or self.required
                or self.awaiting
                or not self.task_seen
            ):
                self.log("discard_additional", unit=self.index)
                self.redundant.add(name)
                return None
            if self.opened or self.completed:
                raise RuntimeError("Overlapping tool call")
            self.opened[name] = (self.active, self.task_seen and self.required is None)
        if typ == "response.tool_call.done":
            name = e["tool_call_id"]
            if name in self.redundant:
                self.redundant.remove(name)
                self.rejected.append(name)
                return None
            if name not in self.opened:
                raise RuntimeError("Unexpected tool completion")
            view, eligible = self.opened.pop(name)
            self.completed = (name, action_of(e) if eligible else None, view)
        if typ == "response.unit.committed":
            end, self.terminal = self.terminal, None
            view = self.active
            completed, self.completed, self.active = self.completed, None, None
            if completed:
                if self.required:
                    raise RuntimeError("New call before the last result acknowledgement")
                self.required = completed[0]
                return completed
            if end and not self.opened and not self.redundant and not self.awaiting and not self.rejected:
                self.log("spoken_status", status=end)
                return None, end, view
        return None

    def reminder(self):
        if (
            self.active
            or self.opened
            or self.required
            or self.awaiting
            or self.redundant
            or self.rejected
            or self.idle < 3
            or not self.task_seen
        ):
            return None
        if self.reminders >= 2:
            raise RuntimeError("No further tool decision after two reminders")
        self.reminders += 1
        self.idle = 0
        self.log("idle_reminder", unit=self.index)
        return dict(
            type="input.standalone_event",
            event_id=f"check_{self.reminders}",
            content=(
                "请核对最新画面。已完成或受阻请调用 finish_task，否则继续使用一个工具。"
                if self.serial
                else "任务仍在进行。请核对最新画面。已完成只回复 DONE，受阻只回复 BLOCKED，否则调用 desktop_step 继续。"
            ),
        )


async def drive(ws, video, task, dispatch, *, serial=False):
    """Uplink is paced by a one-second clock, including while the tool runs."""
    calls = Calls(video.log, serial=serial)

    async def upload():
        index = 0
        while True:
            tick = time.monotonic()
            if len(calls.frames) >= 5:
                raise RuntimeError("Unconsumed input backlog")
            if task.done() and not sent.is_set() and (not serial or calls.index >= 0):
                await send(ws, dict(type="input.standalone_event", event_id="task", content=task.result()))
                sent.set()
            view = video.current()
            key = f"unit_{index:06}"
            calls.frames[key] = view
            unit = await asyncio.to_thread(video_unit, key, view.pixels, serial)
            await send(ws, unit)
            video.log(
                "uplink",
                seq=index,
                frame=view.frame,
                pts=view.pts_ms,
                age_s=(time.monotonic_ns() - view.callback_ns) / 1e9,
            )
            index += 1
            await asyncio.sleep(max(0, tick + 1 - time.monotonic()))

    sent = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        up = group.create_task(upload())
        try:
            while True:
                event = json.loads(await ws.recv())
                completed = calls.accept(event)
                if event["type"] == "response.unit.committed" and calls.rejected:
                    for name in calls.rejected:
                        await send(
                            ws,
                            dict(
                                type="input.tool_result",
                                tool_call_id=name,
                                content="Not executed. Use one action, then review fresh video.",
                            ),
                        )
                    calls.awaiting.update(calls.rejected)
                    calls.rejected.clear()
                if completed:
                    name, line, basis = completed
                    content, stop = await dispatch(line, basis)
                    if name is not None:
                        await send(ws, dict(type="input.tool_result", tool_call_id=name, content=content))
                    if stop:
                        return stop
                else:
                    if (
                        serial
                        and calls.reminders >= 2
                        and calls.idle >= 3
                        and not (
                            calls.active
                            or calls.opened
                            or calls.required
                            or calls.awaiting
                            or calls.redundant
                            or calls.rejected
                        )
                    ):
                        video.log("unconfirmed")
                        return "unconfirmed"
                    if reminder := calls.reminder():
                        await send(ws, reminder)
        finally:
            up.cancel()
