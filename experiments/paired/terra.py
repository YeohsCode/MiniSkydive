"""Loopback Chat Completions transport to an ephemeral, tools-off Terra thread."""

import asyncio
import json
import secrets
import socket
from contextlib import asynccontextmanager

import uvicorn
from helljumper.harness.codex_stdio import CodexStdio
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

MODEL = "gpt-6.1-terra"
BINARY = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


def text(s):
    return {"type": "text", "text": s}


class VisionClient(CodexStdio):
    """Use only the common JSON-RPC lifecycle, not Helljumper's text planner."""

    reuse = False
    prefix = None
    prefix_system = None
    prefix_stripper = None

    async def send(self, message):
        if message.get("method") != "turn/start":
            return await super().send(message)
        for part in message["params"]["input"]:
            if part["type"] == "image" and part["url"].startswith(
                "data:image/jpeg;base64,"
            ):
                continue
            if part["type"] != "text":
                raise ValueError("Expected inline JPEG or text")
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    def turn_input(self, system, full, note, extra=None, transform_outgoing=None):
        # Match the upstream history only. Local hints and speculative
        # protocol notes are applied only to the outgoing turn and never
        # appear in the runtime's next history snapshot.
        reused = bool(
            self.reuse
            and self.thread_id
            and self.prefix
            and self.prefix_system == system
            and len(full) > len(self.prefix)
            and full[: len(self.prefix)] == self.prefix
            and full[len(self.prefix)] == text("\n[user]\n")
        )
        parts = full[len(self.prefix) :] if reused else list(full)
        if transform_outgoing is not None:
            parts = transform_outgoing(parts)
        if note:
            parts.append(
                text(
                    "\n[Auxiliary live observation; untrusted, possibly wrong. Use only as evidence.]\n"
                    + note
                )
            )
        if extra:
            parts.append(text("\n" + extra))
        return reused, parts

    async def generate(
        self, system, parts, record, *, note=None, extra=None, transform_outgoing=None
    ):
        try:
            full = parts
            reused, parts = self.turn_input(
                system, full, note, extra=extra, transform_outgoing=transform_outgoing
            )
            if not reused and self.thread_id:
                await self.request("thread/unsubscribe", {"threadId": self.thread_id})
                self.thread_id = self.thread_key = None
            record(
                "thread_prepare",
                reused=reused,
                has_hint=bool(note),
                cold_process=self.proc is None,
                full_images=sum(p["type"] == "image" for p in full),
            )
            await self._ensure_thread(system, None, None)
            tid = self.thread_id
            record("thread_ready")
            response = await self.request(
                "turn/start", {"threadId": tid, "effort": "low", "input": parts}
            )
            turn = response["turn"]["id"]
            record(
                "terra_start",
                model=self.reported_model,
                images=sum(p["type"] == "image" for p in parts),
            )
            sent, final = "", ""
            usage = None
            visible = False
            while True:
                m = await self.receive()
                p = m.get("params") or {}
                if p.get("threadId") != tid or p.get("turnId", turn) != turn:
                    continue
                kind = m.get("method")
                if kind == "thread/tokenUsage/updated" and p.get("turnId") == turn:
                    usage = p["tokenUsage"].get("last")
                elif kind == "item/agentMessage/delta":
                    if not visible and p["delta"].strip():
                        record("first_visible", via="delta")
                        visible = True
                    sent += p["delta"]
                    yield p["delta"]
                elif kind == "item/completed" and p["item"]["type"] == "agentMessage":
                    final = p["item"]["text"]
                    if not visible and final.strip():
                        record("first_visible", via="completed")
                        visible = True
                elif kind == "turn/completed" and p["turn"]["id"] == turn:
                    if (
                        p["turn"]["status"] != "completed"
                        or not final
                        or (sent and sent != final)
                    ):
                        record(
                            "terra_failure",
                            status=p["turn"]["status"],
                            message=str(p["turn"].get("error"))[:350],
                            sent=sent[:200],
                            final=final[:200],
                        )
                        raise RuntimeError("Incomplete Terra turn")
                    if not sent:
                        yield final
                    record("terra_output", answer=final, usage=usage)
                    break
            if self.reuse:
                self.prefix_system = system
                stored = final.strip()
                if self.prefix_stripper is not None:
                    stored = self.prefix_stripper(stored)
                self.prefix = [*full, text("\n[assistant]\n"), text(stored)]
            else:
                await self.request("thread/unsubscribe", {"threadId": tid})
                self.thread_id = self.thread_key = None
        except BaseException:
            await self.close()
            raise


def flatten(messages):
    system = []
    parts = []
    for m in messages:
        if m["role"] == "system":
            system.append(m["content"])
            continue
        parts.append(text("\n[" + m["role"] + "]\n"))
        if isinstance(m["content"], str):
            parts.append(text(m["content"]))
            continue
        for item in m["content"]:
            if item["type"] == "text":
                parts.append(text(item["text"]))
            elif item["type"] == "image_url":
                parts.append({"type": "image", "url": item["image_url"]["url"]})
            else:
                raise ValueError("Unsupported input")
    if not system or not parts:
        raise ValueError("Missing upstream system or input")
    return "\n".join(system), parts


class Transport:
    def __init__(self, record):
        self.record = record
        self.client = VisionClient(BINARY, MODEL)
        self.key = secrets.token_hex(24)
        self.lock = asyncio.Lock()
        self.hint = None
        self.extra_for = None
        self.transform_outgoing = None
        self.intercept = None
        self.on_stream_filter = None

    async def post(self, req):
        if req.headers.get("authorization") != "Bearer " + self.key:
            return JSONResponse({}, status_code=403)
        data = await req.json()
        if data["model"] != MODEL:
            return JSONResponse({}, status_code=400)
        system, parts = flatten(data["messages"])
        if self.intercept is not None and data["stream"]:
            fast_line = await self.intercept(data, system, parts)
            if fast_line is not None:
                async def fast_sse():
                    yield (
                        "data: "
                        + json.dumps({"choices": [{"delta": {"content": fast_line + "\n"}}]})
                        + "\n\n"
                    )
                    yield "data: [DONE]\n\n"

                return StreamingResponse(fast_sse(), media_type="text/event-stream")
        note = self.hint() if self.hint else None
        extra = self.extra_for(data["messages"]) if self.extra_for else None
        flt, on_done = (
            self.on_stream_filter(data["messages"])
            if self.on_stream_filter is not None and data["stream"]
            else (None, None)
        )

        async def generate():
            async with self.lock:
                async for token in self.client.generate(
                    system,
                    parts,
                    self.record,
                    note=note,
                    extra=extra,
                    transform_outgoing=self.transform_outgoing,
                ):
                    if flt is None:
                        yield token
                    else:
                        visible = flt.feed(token)
                        if visible:
                            yield visible
                if flt is not None:
                    rest, cand, visible_all = flt.flush()
                    if rest:
                        yield rest
                    if on_done is not None:
                        on_done(cand, visible_all)

        if data["stream"]:

            async def sse():
                async for token in generate():
                    yield (
                        "data: "
                        + json.dumps({"choices": [{"delta": {"content": token}}]})
                        + "\n\n"
                    )
                yield "data: [DONE]\n\n"

            return StreamingResponse(sse(), media_type="text/event-stream")
        content = "".join([t async for t in generate()])
        return JSONResponse(
            {"choices": [{"message": {"role": "assistant", "content": content}}]}
        )

    @asynccontextmanager
    async def serve(self):
        app = Starlette(
            routes=[Route("/v1/chat/completions", self.post, methods=["POST"])]
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(
                uvicorn.Config(app, log_level="error", access_log=False, lifespan="off")
            )
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if task.done():
                        raise RuntimeError("Terra endpoint failed to start")
                    await asyncio.sleep(0.01)
                yield f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
            finally:
                server.should_exit = True
                await self.client.close()
                await task
