"""One isolated, unpaired Impress regression on the local 35B model."""
import argparse
import asyncio
import os
import subprocess
import tempfile
import time
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace

import skydive_agent
import slides
from bench import HERE, ROOT, LiveVideo, config, goal
from gguf_eval import LocalModel
from gguf_server import MODEL, server
from machine import guest
from scenarios import inspect
from slide_evidence import collect, inspect_file, inventory
from slide_fixture import BUNDLE, install
from storage import PROJECT, UP, sha, verify
from trial import changed, now

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.context.history_store import HistoryStore


async def episode(env, pid, window, log, folder, directory):
    video = LiveVideo(env, pid, window, log, "local")
    async with AsyncExitStack() as stack, asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await video.after(now())
        await slides.prepare(env, video)
        http, startup = await stack.enter_async_context(server(directory))
        cfg = config(stack.enter_context(tempfile.TemporaryDirectory()), SimpleNamespace(key=""))
        cfg.llm.model = MODEL
        cfg.llm.base_url = "http://localhost/v1"
        cfg.llm.api_key_cleared = True
        cfg.agent.speculative_next_step = cfg.agent.guarded_action_stages = False
        cfg.agent.single_action_review = False
        cfg.agent.batch_actions_max = 2
        cfg.context.recent_image_limit = 4
        cfg.context.max_tokens = 16384
        cfg.context.prefill_on_rollover = False
        model = LocalModel(cfg.llm, http, video, True)

        async def fresh(seq):
            await video.after(now())
            return video.frame(seq)

        runtime = SkyDiveRuntime(
            cfg, llm=model, executor=CallbackExecutor(video.execute), frame_provider=video.frame,
            history=HistoryStore(memory_only=True), fresh_frame_provider=fresh,
            latest_video_frame=lambda: video.frame(0),
        )
        stack.push_async_callback(runtime.aclose)

        def emit(event):
            if event.type in {"input.accepted", "action.emit", "action.result", "error", "task.stopped",
                              "reflection.json", "task.completed", "task.started", "action.drop"}:
                log(event.type, data=event.data)

        runtime.on_event(emit)
        log("engine", cache_prompt=True, startup=startup)
        await asyncio.sleep(1.5)
        state = await inspect(env)
        if state.get("title") != "Select a Template" or state.get("bundle") != BUNDLE:
            raise RuntimeError("Template chooser unavailable")
        first = await video.after(now())
        log.keep("first", first)
        case = {"instruction": slides.instruction(False)}
        log("begin", frame=first.frame, epoch=time.time())
        start = now()
        job = group.create_task(goal(runtime, env, case, video))
        limit = group.create_task(model.limit.wait())
        done, _ = await asyncio.wait([job, limit], return_when=asyncio.FIRST_COMPLETED, timeout=slides.LIMIT)
        if job in done:
            status = job.result()
        else:
            status = "decision_limit" if limit in done else "time_limit"
            job.cancel()
            await runtime.stop_current(reason=status)
        limit.cancel()
        log("end", status=status, seconds=(now() - start)/1e9, calls=model.calls)
        await asyncio.sleep(.8)
        final = await video.after(now())
        log.keep("final", final)
        log("final", frame=final.frame, change=changed(first.pixels, final.pixels))
        state = await inspect(env)
        log("state", **state)
        try:
            saved = await inventory(env)
            metadata = await inspect_file(env, state)
            log("inventory", **saved, current_metadata=metadata)
            if not video.safety_stop.is_set() and metadata and metadata.get("regular") and metadata["size"] > 0:
                await slides.view_saved(env, video, start, False)
            if await inventory(env) != saved:
                raise RuntimeError("Files changed after the timer stopped")
            await collect(env, folder, log, saved)
        except Exception as exc:
            log("probe_error", reason=str(exc)[:180])
        stream.cancel()
    await asyncio.to_thread(log.read_views)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--model-dir", required=True, type=Path)
    args = parser.parse_args()
    if not args.label.isalnum() or not Path(skydive_agent.__file__).resolve().is_relative_to(PROJECT / "src"):
        parser.error("Expected development Python path and a new label")
    os.umask(0o077)
    verify()
    for name in ("type", "development8", "gguf8", "slides8", "local-slides"):
        subprocess.run(["shasum", "-a", "256", "-c", HERE / f"revisions/{name}.sha256"],
                       cwd=PROJECT, check=True, stdout=subprocess.DEVNULL)
    slides.environment()
    folder = ROOT / args.label / "reuse-slides"
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "events.jsonl").open("x", buffering=1) as out:
        log = slides.SlidesJournal(out)
        log("plan", task="slides", model=MODEL, reuse=True, common=sha(HERE / "frozen.sha256"),
            dev=sha(HERE / "revisions/development8.sha256"), upstream_config=sha(UP / "config.toml"),
            test=sha(Path(__file__)), engine=sha(HERE / "gguf_server.py"),
            protocol=sha(HERE / "revisions/LOCALSLIDES.md"), extra=sha(slides.PLAN),
            reader=sha(slides.READER), transport=sha(HERE / "gguf_eval.py"), slides=sha(slides.MANIFEST))
        with guest(folder) as parts:
            log("input_check", **parts[0].controller.verify_input())
            log("installed", **install(parts[0], folder))
            asyncio.run(episode(*parts, log, folder, args.model_dir))


if __name__ == "__main__":
    main()
