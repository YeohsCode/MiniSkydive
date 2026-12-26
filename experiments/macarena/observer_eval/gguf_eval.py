"""Controlled local 35B cache comparison using the development MiniSkydive runtime."""
import argparse
import asyncio
import json
import os
import subprocess
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace

from bench import HERE, LIMIT, ROOT, Journal, LiveVideo, config, goal, ready
from gguf_server import MODEL, server
from machine import guest
from scenarios import prepare, read_result
from storage import PROJECT, UP, sha, verify
from trial import changed, now

import skydive_agent
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import UnifiedDualModeLLM
from skydive_agent.types import ActionResult


class LocalModel(UnifiedDualModeLLM):
    """Use the normal HTTP client and action parser on the private socket."""

    def __init__(self, cfg, http, video, reuse):
        super().__init__(cfg, http_client=http)
        self.video = video
        self.calls = 0
        self.reuse = reuse
        self.limit = asyncio.Event()
        http.event_hooks["request"].append(self.sent)

    def build_fast_action_payload(self, messages):
        return dict(super().build_fast_action_payload(messages), temperature=0, seed=11, cache_prompt=self.reuse)

    def build_low_reflect_payload(self, messages):
        return dict(super().build_low_reflect_payload(messages), temperature=0, seed=11, cache_prompt=self.reuse)

    async def sent(self, request):
        if request.url.path != "/v1/chat/completions":
            return
        data = json.loads(request.content)
        if data["model"] != MODEL or data["temperature"] != 0 or data["cache_prompt"] != self.reuse:
            raise RuntimeError("Unexpected local model or settings")
        if self.calls >= 36:
            self.limit.set()
            raise RuntimeError("Request budget exhausted")
        urls = [p["image_url"]["url"] for m in data["messages"] if isinstance(m["content"], list)
                for p in m["content"] if p["type"] == "image_url"]
        view, origin = self.video.supplied.match(urls[-1]) if urls else (None, "unmatched")
        if view is None:
            raise RuntimeError("No traced video attachment")
        self.calls += 1
        self.video.request = self.calls
        self.video.log("request", number=self.calls, fast=data["stream"], images=len(urls),
                       frame=view.frame, origin=origin, current=self.video.current().frame)
        self.video.log.keep(f"request-{self.calls}", view)

    def usage_event(self, first_ms):
        usage = self.last_usage
        self.video.log("output", number=self.calls, tokens=usage.get("prompt_tokens"),
                       cached=usage.get("prompt_tokens_details", {}).get("cached_tokens"),
                       generated=usage.get("completion_tokens"), first_ms=first_ms)

    async def stream_fast_action(self, messages):
        async for delta in super().stream_fast_action(messages):
            yield delta
        self.usage_event(self.last_ttft_ms)

    async def reflect_low_thinking(self, messages):
        value = await super().reflect_low_thinking(messages)
        self.usage_event(None)  # Non-streaming responses cannot report a first token here.
        return value


class DocumentVideo(LiveVideo):
    """This series is confined to an already open local document."""

    async def _execute_guest(self, cmd, frame):
        if (cmd.verb == "open_url" or (cmd.verb == "open_app" and
                cmd.args.get("text", "").strip().lower().removesuffix(".app") != "textedit")):
            self.log("prohibited", verb=cmd.verb)
            self.safety_stop.set()
            return ActionResult(cmd, ok=False, error="Outside the document experiment.")
        return await super()._execute_guest(cmd, frame)


async def run_task(env, pid, number, case, reuse, log, directory):
    video = DocumentVideo(env, pid, number, log, "local")
    video.env.required_bundle = "com.apple.TextEdit"
    await prepare(env, case)
    async with AsyncExitStack() as cleanup:
        http, load = await cleanup.enter_async_context(server(directory))
        folder = cleanup.enter_context(tempfile.TemporaryDirectory())
        cfg = config(folder, SimpleNamespace(key=""))
        cfg.llm.model = MODEL
        cfg.llm.base_url = "http://localhost/v1"
        cfg.llm.api_key_cleared = True
        cfg.agent.speculative_next_step = cfg.agent.guarded_action_stages = False
        cfg.agent.single_action_review = False
        cfg.agent.batch_actions_max = 2
        cfg.context.recent_image_limit = 4
        cfg.context.max_tokens = 16384
        cfg.context.prefill_on_rollover = False
        model = LocalModel(cfg.llm, http, video, reuse)

        async def fresh(seq):
            await video.after(now())
            return video.frame(seq)

        async with asyncio.TaskGroup() as group:
            stream = group.create_task(video.live())
            await ready(video, env, case)
            runtime = SkyDiveRuntime(
                cfg, llm=model, executor=CallbackExecutor(video.execute), frame_provider=video.frame,
                history=HistoryStore(memory_only=True), fresh_frame_provider=fresh,
                latest_video_frame=lambda: video.frame(0),
            )
            cleanup.push_async_callback(runtime.aclose)
            status = runtime.status()
            if any(status[key] for key in ("single_action_review", "guarded_action_stages", "batch_guard_active")):
                raise RuntimeError("Unexpected runtime options")

            def emit(event):
                if event.type in {"input.accepted", "action.emit", "action.result", "action.drop", "error", "task.stopped",
                                  "reflection.json", "task.completed", "task.started"}:
                    log(event.type, data=event.data)

            runtime.on_event(emit)
            log("engine", startup=load, cache_prompt=reuse)
            await asyncio.sleep(1.5)
            first = await video.after(now())
            log.keep("first", first)
            log("begin", frame=first.frame)
            start = now()
            job = group.create_task(goal(runtime, env, case, video))
            limit = group.create_task(model.limit.wait())
            done, _ = await asyncio.wait([job, limit], return_when=asyncio.FIRST_COMPLETED, timeout=LIMIT)
            if job in done:
                outcome = job.result()
            else:
                outcome = "decision_limit" if limit in done else "time_limit"
                job.cancel()
                await runtime.stop_current(reason=outcome)
            limit.cancel()
            log("end", status=outcome, seconds=(now()-start)/1e9, calls=model.calls)
            await asyncio.sleep(0.8)
            final = await video.after(now())
            log.keep("final", final)
            log("final", frame=final.frame, change=changed(first.pixels, final.pixels))
            stream.cancel()
    state = await read_result(env, case)
    log("state", **state)
    await asyncio.to_thread(log.read_views)
    print("state", state)
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("task")
    parser.add_argument("arm", choices=("cold", "reuse"))
    parser.add_argument("--model-dir", type=Path, required=True)
    args = parser.parse_args()
    if not args.label.isalnum() or not Path(skydive_agent.__file__).resolve().is_relative_to(PROJECT / "src"):
        parser.error("Use a new label and the development Python path")
    verify()
    os.umask(0o077)
    for manifest in ("gguf8", "development8", "type"):
        subprocess.run(["shasum", "-a", "256", "-c", HERE / f"revisions/{manifest}.sha256"],
                       cwd=PROJECT, check=True, stdout=subprocess.DEVNULL)
    cases = json.loads((HERE / "gguf_documents.json").read_text())
    case, = [t for t in cases if not t.get("holdout") and t["id"] == args.task and t["app"] == "TextEdit"]
    folder = ROOT / args.label / f"{args.arm}-{args.task}"
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "events.jsonl").open("x", buffering=1) as out:
        log = Journal(out)
        log("plan", task=args.task, model=MODEL, reuse=args.arm == "reuse",
            common=sha(HERE / "frozen.sha256"), dev=sha(HERE / "revisions/development8.sha256"),
            upstream_config=sha(UP / "config.toml"), test=sha(Path(__file__)), engine=sha(HERE / "gguf_server.py"),
            protocol=sha(HERE / "revisions/TYPE.md"), extra=sha(HERE / "gguf_documents.json"))
        with guest(folder) as (env, pid, window):
            log("input_check", **env.controller.verify_input())
            asyncio.run(run_task(env, pid, window, case, args.arm == "reuse", log, args.model_dir))


if __name__ == "__main__":
    main()
