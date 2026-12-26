"""A separate, offline MLX engineering diagnostic. Never used to fill a Terra result."""

import argparse
import asyncio
import json
import os
import secrets
import socket
import subprocess
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import uvicorn
from bench import (
    HERE, LIMIT, PILOT, RAM, ROOT, Journal, LiveVideo, config, goal, ready,
)
from machine import guest
from scenarios import prepare, read_result
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from storage import PROJECT, REVISION, UP, authorized_base, sha, verify
from trial import changed, now

import skydive_agent
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.llm.mlx_vlm_server import MLXVLMBackend, MLXVLMServerConfig, create_mlx_vlm_app

MODEL = "qwen3-vl-4b-instruct-4bit"
WEIGHTS = PROJECT / ".local/models" / MODEL
MANIFEST = HERE / "revisions/local.sha256"
BUDGET = {"L": 0, "R": 16384}


class Greedy(MLXVLMBackend):
    """Both treatments use greedy generation, including on the slow turn."""

    def stream_chat(self, **kwargs):
        return super().stream_chat(**dict(kwargs, temperature=0.0))


class LocalEngine:
    def __init__(self, video, budget):
        self.video = video
        self.key = secrets.token_hex(24)
        self.calls = 0
        self.limit = asyncio.Event()
        cfg = MLXVLMServerConfig(model=str(WEIGHTS), max_kv_tokens=budget)
        t = now()
        engine = Greedy(cfg)
        if not engine._supports_mrope_incremental:
            raise RuntimeError("Missing Qwen3-VL incremental support")
        self.startup = (now() - t) / 1e9
        app = create_mlx_vlm_app(cfg, backend=engine)
        # Disable image aliasing in both arms. Every attachment can be
        # traced back to its exact source while the RAM volume is mounted.
        routes = {r.path: r for r in app.routes}
        self.infer = routes["/v1/chat/completions"].endpoint
        self.app = Starlette(routes=[
            routes["/v1/models"], Route("/v1/chat/completions", self.post, methods=["POST"])
        ])

    async def post(self, req):
        if req.headers.get("authorization") != "Bearer " + self.key:
            return JSONResponse({}, status_code=403)
        if self.calls >= 36:
            self.limit.set()
            return JSONResponse({}, status_code=429)
        data = await req.json()
        if data["model"] != MODEL:
            return JSONResponse({}, status_code=400)
        self.calls += 1
        v, n = self.video, self.calls
        v.request = n
        urls = [
            p["image_url"]["url"] for m in data["messages"] if isinstance(m["content"], list)
            for p in m["content"] if p["type"] == "image_url"
        ]
        basis, origin = v.supplied.match(urls[-1]) if urls else (None, "unmatched")
        v.log(
            "request", number=n, fast=data["stream"], images=len(urls), origin=origin,
            frame=basis.frame if basis else None, current=v.current().frame,
        )
        if basis:
            v.log.keep(f"request-{n}", basis)
        v.log("mlx_start", request=n, model=MODEL, images=len(urls))
        response = await self.infer(req)
        if response.status_code != 200:
            v.log("mlx_failure", request=n, code=response.status_code)
            return response

        visible = False

        def observe(event):
            nonlocal visible
            if "error" in event:
                v.log("mlx_failure", request=n)
                return
            choice = event["choices"][0]
            item = choice.get("message", choice.get("delta", {}))
            if not visible and item.get("content"):
                v.log("first_visible", request=n)
                visible = True
            if usage := event.get("usage"):
                v.log("mlx_output", request=n, finish=choice["finish_reason"], usage=usage)

        if not data["stream"]:
            observe(json.loads(response.body))
        else:
            original = response.body_iterator

            async def traced():
                async for line in original:
                    if line.startswith("data: {"):
                        observe(json.loads(line[6:]))
                    yield line

            response.body_iterator = traced()
        return response

    @asynccontextmanager
    async def serve(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(
                self.app, log_level="error", access_log=False, lifespan="off"
            ))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if task.done():
                        raise RuntimeError("MLX loopback failed to start")
                    await asyncio.sleep(0.01)
                yield f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
            finally:
                server.should_exit = True
                await task


async def episode(env, pid, window, case, arm, log):
    video = LiveVideo(env, pid, window, log, arm)
    adapter = LocalEngine(video, BUDGET[arm])
    await prepare(env, case)
    with tempfile.TemporaryDirectory(dir=RAM) as tmp:
        async with asyncio.TaskGroup() as group, AsyncExitStack() as stack:
            stream = group.create_task(video.live())
            await ready(video, env, case)
            cfg = config(tmp, adapter)
            cfg.llm.model = MODEL
            cfg.llm.base_url = await stack.enter_async_context(adapter.serve())
            cfg.agent.speculative_next_step = cfg.agent.guarded_action_stages = False
            cfg.agent.batch_actions_max = 2
            cfg.agent.single_action_review = False
            cfg.context.recent_image_limit = 4

            async def fresh(seq):
                await video.after(now())
                return video.frame(seq)

            runtime = SkyDiveRuntime(
                cfg, executor=CallbackExecutor(video.execute), frame_provider=video.frame,
                fresh_frame_provider=fresh,
            )
            stack.push_async_callback(runtime.aclose)
            status = runtime.status()
            if any(status[key] for key in ("single_action_review", "guarded_action_stages", "batch_guard_active")):
                raise RuntimeError("Unexpected local treatment")

            def emit(event):
                if event.type in {
                    "input.accepted", "action.emit", "action.result", "task.completed", "reflection.json",
                    "error", "task.stopped", "task.started",
                }:
                    log(event.type, data=event.data)

            runtime.on_event(emit)
            log("local_engine", startup=adapter.startup, max_kv_tokens=BUDGET[arm],
                temperature=0, recent_images=cfg.context.recent_image_limit)
            await asyncio.sleep(1.5)
            first = await video.after(now())
            log.keep("first", first)
            log("begin", frame=first.frame)
            start = now()
            job = group.create_task(goal(runtime, env, case, video))
            limit = group.create_task(adapter.limit.wait())
            done, _ = await asyncio.wait([job, limit], return_when=asyncio.FIRST_COMPLETED, timeout=LIMIT)
            if job in done:
                result = job.result()
            else:
                result = "decision_limit" if limit in done else "time_limit"
                job.cancel()
                await runtime.stop_current(reason=result)
            limit.cancel()
            duration = (now() - start) / 1e9
            log("end", status=result, seconds=duration, calls=adapter.calls)
            await asyncio.sleep(0.8)
            final = await video.after(now())
            log.keep("final", final)
            log("final", frame=final.frame, change=changed(first.pixels, final.pixels))
            stream.cancel()
    state = await read_result(env, case)
    log("state", **state)
    await asyncio.to_thread(log.read_views)
    return dict(status=result, seconds=duration, calls=adapter.calls, startup=adapter.startup, state=state)


def run(arm, key, label):
    verify()
    if not (label.isalnum() and arm in BUDGET and key in {"pilot", "N1", "W1", "X1"}):
        raise ValueError("Not a local engineering task")
    if (not WEIGHTS.is_dir() or os.getenv("HF_HUB_OFFLINE") != "1"
            or not Path(skydive_agent.__file__).resolve().is_relative_to(PROJECT / "src")
            or not RAM.is_mount() or not os.access(RAM, os.W_OK)):
        raise RuntimeError("Expected the development branch, offline weights and a private RAM volume")
    if key != "pilot":
        subprocess.run(["shasum", "-a", "256", "-c", MANIFEST], cwd=PROJECT, check=True, stdout=subprocess.DEVNULL)
    case = PILOT if key == "pilot" else next(
        task for task in json.loads((HERE / "tasks.json").read_text()) if task["id"] == key
    )
    folder = ROOT / label / f"{arm}-{key}"
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "events.jsonl").open("x", buffering=1) as file:
        log = Journal(file)
        log(
            "config", version=4, manifest=sha(MANIFEST) if key != "pilot" else None, arm=arm, task=key,
            upstream=None, arena=REVISION, base=authorized_base()[1]["files"]["guest.raw"]["sha256"],
            config=sha(UP / "config.toml"), cli=None, model=MODEL, effort="greedy",
            observer=None, reuse=False, seconds_limit=LIMIT, steps_limit=36, calls_limit=36, started=time.time(),
        )
        try:
            with guest(folder) as (env, pid, window):
                log("input_check", **env.controller.verify_input())
                result = asyncio.run(episode(env, pid, window, case, arm, log))
        except BaseException as exc:
            log("failure", error=str(exc))
            raise
    result.update(arm=arm, task=key, events_sha256=sha(folder / "events.jsonl"))
    (folder / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print("finished", folder.name, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=list(BUDGET))
    parser.add_argument("task", choices=["pilot", "N1", "W1", "X1"])
    parser.add_argument("label")
    args = parser.parse_args()
    run(args.arm, args.task, args.label)
