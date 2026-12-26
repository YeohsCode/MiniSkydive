"""Loopback Chat Completions transport to an ephemeral, tools-off Terra thread."""

import asyncio
import json
import secrets
import socket
from contextlib import aclosing, asynccontextmanager

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from skydive_live.terra import BINARY, MODEL, VisionClient, flatten, text

__all__ = ["BINARY", "MODEL", "Transport", "VisionClient", "flatten", "text"]


class Transport:
    def __init__(self, record):
        self.record = record
        self.client = VisionClient(BINARY, MODEL)
        self.key = secrets.token_hex(24)
        self.lock = asyncio.Lock()
        self._reader = None
        self._stopping = False
        self.hint = None
        self.extra_for = None
        self.transform_outgoing = None
        self.intercept = None
        self.on_stream_filter = None

    @asynccontextmanager
    async def _connection(self):
        async with self.lock:
            if self._stopping:
                raise RuntimeError("Terra transport is shutting down")
            self._reader = asyncio.current_task()
            try:
                yield
            finally:
                self._reader = None

    async def _shutdown(self):
        # A timed-out non-streaming HTTP request can leave an ASGI task
        # blocked in stdout.readline(). communicate() must never race it.
        if self._reader is asyncio.current_task():
            raise RuntimeError("Close the active stream before stopping Terra")
        self._stopping = True
        with anyio.CancelScope(shield=True):
            if self._reader is not None and not self._reader.cancelling():
                self._reader.cancel()
            async with self.lock:
                await self.client.close()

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
            async with self._connection():
                stream = self.client.generate(
                    system,
                    parts,
                    self.record,
                    note=note,
                    extra=extra,
                    transform_outgoing=self.transform_outgoing,
                )
                async with aclosing(stream):
                    async for token in stream:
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
                async with aclosing(generate()) as stream:
                    async for token in stream:
                        yield (
                            "data: "
                            + json.dumps({"choices": [{"delta": {"content": token}}]})
                            + "\n\n"
                        )
                yield "data: [DONE]\n\n"

            return StreamingResponse(sse(), media_type="text/event-stream")
        try:
            content = "".join([t async for t in generate()])
        except asyncio.CancelledError:
            if not self._stopping:
                raise
            return JSONResponse({"error": "Terra transport closed"}, status_code=503)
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
            self._stopping = False
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if task.done():
                        raise RuntimeError("Terra endpoint failed to start")
                    await asyncio.sleep(0.01)
                yield f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
            finally:
                server.should_exit = True
                with anyio.CancelScope(shield=True):
                    try:
                        await self._shutdown()
                    finally:
                        await task
