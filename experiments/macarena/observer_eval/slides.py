"""Upstream-only slide regression in an empty disposable Mac. No slide generation."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import time
from contextlib import AsyncExitStack
from pathlib import Path

import bench
from bench import (
    BINARY, HERE, MODEL, NAME, RAM, ROOT, Adapter, Journal, LiveVideo, config, goal, watch,
)
from guest_guard import guarded
from guest_keys import guest_script
from language_probe import recognize
from machine import guest
from scenarios import guest_command, inspect, normalized, ocr
from slide_evidence import collect, document_path, inspect_file, inventory
from slide_fixture import BUNDLE, install, launch
from storage import PROJECT, REVISION, UP, UP_REV, authorized_base, sha, verify
from trial import changed, now

import skydive_agent
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime

PLAN = HERE / "revisions/SLIDES.md"
MANIFEST = HERE / "revisions/slides8.sha256"
READER = ROOT / "ocr-multi"
PILOT = "Make a one-slide presentation titled Harbor Walk. Save it in the home folder as /Users/admin/Check.pptx. Leave it visible."
LIMIT = 900


class SlidesJournal(Journal):
    def read_views(self):
        # Bilingual readings are for offline inspection only. Preserve the source
        # id and independent English reading when mixed recognition is incomplete.
        reads = {}
        for (kind, frame), view in self.views.items():
            digest = hashlib.sha256(view.pixels.tobytes()).hexdigest()
            if digest not in reads:
                reads[digest] = recognize(READER, view)
            english, mixed = reads[digest]
            self("evidence", kind=kind, frame=frame, callback=view.callback_ns, lines=mixed[:120],
                 english=english[:120], digest=digest)
        self.views.clear()


def instruction(pilot):
    prompts = [line[2:] for line in PLAN.read_text().splitlines() if line.startswith("> ")]
    if len(prompts) != 1:
        raise ValueError("Expected a single frozen instruction")
    return PILOT if pilot else prompts[0]


def environment():
    # Environment-scoped access only. Unavailable clients are allowed to report
    # an actual launch error, never silently redirected to another program.
    bench.APPS.update({"libreoffice", "libreoffice impress", "microsoft powerpoint", "keynote", "google chrome"})
    bench.HOSTS.update({
        "google.com", "www.google.com", "images.google.com", "www.bing.com", "bing.com",
        "www.pexels.com", "pexels.com", "images.pexels.com", "commons.wikimedia.org", "www.wikipedia.org",
        "en.wikipedia.org", "zh.wikipedia.org", "upload.wikimedia.org", "unsplash.com", "images.unsplash.com",
        "duckduckgo.com", "pixabay.com", "cdn.pixabay.com", "images.search.yahoo.com",
    })


async def prepare(env, video):
    initial = await inventory(env)
    video.log("baseline_inventory", **initial)
    if initial["files"]:
        raise RuntimeError("Found a preexisting presentation")
    await guest_command(env, """
import subprocess, AppKit
AppKit.NSPasteboard.generalPasteboard().clearContents()
subprocess.run(["open", "-a", "Safari", "about:blank"], check=True)
""")
    await asyncio.sleep(2.5)
    if (await inspect(env))["app"] != "Safari":
        raise RuntimeError("Browser unavailable")
    await launch(env, "LibreOffice")
    deadline = now() + 48_000_000_000
    await asyncio.sleep(18)
    while now() < deadline:
        state = await inspect(env)
        view = await video.after(now())
        lines = await asyncio.to_thread(ocr, view)
        words = normalized(" ".join(lines))
        if (state["bundle"] == BUNDLE and state["title"] == "Select a Template" and
                "libreoffice" in words and "slide" in words and
                any(w in words for w in ("presentations", "template", "allcategories"))):
            video.log("ready", state=state, frame=view.frame, match="template chooser",
                      notification="multipleextensions" in words, lines=lines[:60])
            return
        await asyncio.sleep(1.5)
    raise RuntimeError(f"Impress not ready {state} {words[:110]}")


async def view_saved(env, video, start, pilot):
    """Only navigate an actual saved deck. Never repair a model's result."""
    state = await inspect(env)
    if (state.get("bundle") != BUNDLE or state.get("modal") is not False
            or document_path(state) is None):
        return
    # Check both the video and front window before advancing. In editing mode
    # an arrow key might move a selected shape. Never advance on uncertainty.
    guard = """
import Quartz
screen = AppKit.NSScreen.mainScreen().frame().size
windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
box = next((w["kCGWindowBounds"] for w in windows
            if w.get("kCGWindowOwnerPID") == front.processIdentifier()
            and w.get("kCGWindowLayer", -1) >= 0), {})
if (box.get("X"), box.get("Y"), box.get("Width"), box.get("Height")) != (0, 0, screen.width, screen.height):
    raise RuntimeError("No foreground full-screen presentation")
"""
    for index in range(1 if pilot else 3):
        if index:
            active = await inspect(env)
            if active.get("bundle") != BUNDLE or active.get("modal") is not False:
                return
            current = await video.after(now())
            words = normalized(" ".join(await asyncio.to_thread(ocr, current)))
            if not words or any(x in words for x in ("libreoffice", "slideshow", "clicktoadd", "aboutblank")):
                return
        cmd = parse_action_line("press F5" if not index else "press RIGHT")
        action = guest_script(cmd, (1280, 800), native=True)
        result = await guest_command(env, guarded(f"""
import AppKit
front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
if not front or str(front.bundleIdentifier()) != {BUNDLE!r}: raise RuntimeError("Lost presenter")
{guard if index else ""}
{action}
"""))
        if result.splitlines()[-1:] != ["posted"]:
            raise RuntimeError("Unconfirmed presentation key")
        returned = now()
        await asyncio.sleep(1.7 if not index else 1.0)
        frame = await video.after(now())
        video.log.keep(f"page-{index + 1}", frame)
        video.log("check_page", index=index + 1, frame=frame.frame, returned=returned, seconds=(now() - start) / 1e9)


async def episode(env, pid, window, log, arm, pilot, folder):
    video = LiveVideo(env, pid, window, log, arm)
    adapter = Adapter(video)
    adapter.client.reuse = False
    case = {"instruction": instruction(pilot)}
    with tempfile.TemporaryDirectory(dir=RAM) as tmp:
        async with asyncio.TaskGroup() as group, AsyncExitStack() as stack:
            stream = group.create_task(video.live())
            await video.after(now())
            await prepare(env, video)
            cfg = config(tmp, adapter)
            cfg.llm.base_url = await stack.enter_async_context(adapter.serve())
            runtime = SkyDiveRuntime(cfg, executor=CallbackExecutor(video.execute), frame_provider=video.frame)
            stack.push_async_callback(runtime.aclose)

            def emit(ev):
                if ev.type in {
                    "input.accepted", "action.emit", "action.result", "task.completed", "reflection.json",
                    "error", "task.stopped", "task.started",
                }:
                    log(ev.type, data=ev.data)

            runtime.on_event(emit)
            startup = await stack.enter_async_context(watch(video)) if arm == "B" else 0
            await asyncio.sleep(1.5)
            first = await video.after(now())
            if (await inspect(env))["title"] != "Select a Template":
                raise RuntimeError("Template chooser lost focus")
            log.keep("first", first)
            log("begin", frame=first.frame, epoch=time.time())
            start = now()
            job = group.create_task(goal(runtime, env, case, video))
            budget = group.create_task(adapter.limit.wait())
            done, _ = await asyncio.wait([job, budget], timeout=LIMIT, return_when=asyncio.FIRST_COMPLETED)
            if job in done:
                status = job.result()
            else:
                status = "decision_limit" if budget in done else "time_limit"
                job.cancel()
                await runtime.stop_current(reason=status)
            budget.cancel()
            duration = (now() - start) / 1e9
            log("end", status=status, seconds=duration, calls=adapter.calls)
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
                try:
                    if (not video.safety_stop.is_set() and metadata and metadata.get("regular")
                            and metadata["size"] > 0):
                        await view_saved(env, video, start, pilot)
                except Exception as exc:
                    log("probe_error", reason=str(exc)[:180], phase="presentation")
                if await inventory(env) != saved:
                    raise RuntimeError("File changed after end")
                await collect(env, folder, log, saved)
            except Exception as exc:
                log("probe_error", reason=str(exc)[:180])
            stream.cancel()
    await asyncio.to_thread(log.read_views)
    return dict(status=status, seconds=duration, startup=startup, calls=adapter.calls, state=state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=("A", "B"))
    parser.add_argument("label")
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    if not args.label.isalnum() or args.pilot and args.arm != "A":
        parser.error("Provide a new alphanumeric label and use only A for preflight")
    os.umask(0o077)
    verify()
    if not Path(skydive_agent.__file__).resolve().is_relative_to(UP) or not RAM.is_mount():
        raise RuntimeError("Need the clean upstream and private memory volume")
    if not READER.is_file():
        raise RuntimeError("Compile the language-aware OCR tool first")
    for m in ([HERE / "frozen.sha256"] if args.pilot else [HERE / "frozen.sha256", MANIFEST]):
        subprocess.run(["shasum", "-a", "256", "-c", m], check=True, cwd=PROJECT)
    environment()
    root = ROOT / args.label
    if args.arm == "B":
        path = root / "A-slides"
        previous = json.loads((path / "result.json").read_text())
        if (previous["events_sha256"] != sha(path / "events.jsonl") or not previous["calls"]
                or previous["manifest"] != sha(MANIFEST) or previous["arm"] != "A"
                or previous["status"] == "protected_input"):
            raise RuntimeError("A valid upstream attempt is required")
    folder = root / (args.arm + ("-pilot" if args.pilot else "-slides"))
    folder.mkdir(parents=True, exist_ok=False)
    manifest = None if args.pilot else sha(MANIFEST)
    with (folder / "events.jsonl").open("x", buffering=1) as file:
        log = SlidesJournal(file)
        log(
            "config", version=8, upstream=UP_REV, arena=REVISION, config=sha(UP / "config.toml"),
            base=authorized_base()[1]["files"]["guest.raw"]["sha256"],
            model=MODEL, cli=subprocess.check_output([BINARY, "--version"], text=True).strip(), effort="low",
            arm=args.arm, pilot=args.pilot, instruction=instruction(args.pilot), manifest=manifest,
            observer=NAME if args.arm == "B" else None, steps_limit=36, calls_limit=36,
            seconds_limit=LIMIT, reuse=False, reader=sha(READER), started=time.time(),
        )
        try:
            with guest(folder) as parts:
                log("input_check", **parts[0].controller.verify_input())
                log("installed", **install(parts[0], folder))
                result = asyncio.run(episode(*parts, log, args.arm, args.pilot, folder))
        except BaseException as exc:
            log("failure", reason=str(exc)[:320])
            raise
    result.update(arm=args.arm, manifest=manifest, events_sha256=sha(folder / "events.jsonl"))
    (folder / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print("finished", args.arm, result)


if __name__ == "__main__":
    main()
