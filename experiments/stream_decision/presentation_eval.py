"""GUI-only Impress compatibility trial for the private desktop's two decision hosts."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from guest_guard import guarded
from guest_keys import guest_script
from machine import guest
from scenarios import inspect, ocr
from skydive_agent.actions.parser import parse_action_line
from skydive_desk.decision import EXTRA, TOOL_SYSTEM, drive_host, first_action
from skydive_desk.device import BROWSER, Device, SIZE, VERIFY, pointer_guard
from skydive_desk.session import failures
from slide_evidence import collect, inspect_file, inventory
from slide_fixture import BUNDLE, install
from slides import SlidesJournal, instruction, prepare, view_saved
from storage import PROJECT, sha, verify
from stream_decision.controls import Controller, LOCAL_SYSTEM, Protected, parse
from stream_decision.isolation import verify_guest


HERE = Path(__file__).resolve().parent
ROOT = PROJECT / "runs/stream-decision/presentations"
MANIFEST = HERE / "presentation_input.sha256"
NAMES = {"LibreOffice": BUNDLE, "Safari": BROWSER}
MEDIA = {
    "commons.wikimedia.org",
    "upload.wikimedia.org",
    "unsplash.com",
    "images.unsplash.com",
    "www.pexels.com",
    "images.pexels.com",
    "pixabay.com",
    "en.wikipedia.org",
    "zh.wikipedia.org",
}
KEYS = {
    "cmd+shift+s",
    "shift+cmd+s",
    "cmd+shift+n",
    "shift+cmd+n",
    "cmd+m",
    "cmd+d",
    "cmd+n",
    "cmd+b",
    "cmd+i",
    "cmd+u",
    "cmd+shift+v",
    "cmd+shift+g",
    "shift+cmd+g",
    "f5",
    "f2",
    "cmd+return",
}
POLICY = """
You control an isolated Mac with LibreOffice Impress and Safari. Only use visible GUI controls.
You may switch between those two with open_app LibreOffice or open_app Safari.
open_url HTTPS_URL is available for public image sources on Wikimedia Commons, Wikipedia,
Pexels, Unsplash or Pixabay. Use only publicly reusable material. No accounts, permission changes,
system settings, shell, external submissions or automation outside the onscreen applications.
Use type only to insert text in the presentation or its file dialog. Verify all requirements on screen."""


def command(line, app):
    if line and re.fullmatch(r"open_app (LibreOffice|Safari)", line):
        return parse_action_line(line)
    if line and line.startswith("open_url "):
        url = line[len("open_url ") :]
        location = urlsplit(url)
        if (
            location.scheme != "https"
            or location.netloc not in MEDIA
            or len(url) > 400
            or not re.fullmatch(r"https://[A-Za-z0-9./_~%#?=&+-]+", url)
        ):
            raise Protected("Unsupported navigation")
        parsed = parse_action_line(line)
        if parsed and parsed.args["text"] == url:
            return parsed
        raise Protected("Ambiguous URL")
    return parse(
        line,
        dict(app="Impress" if app == BUNDLE else "Safari", id="slides"),
        allow_text=app == BUNDLE,
        additional_keys=KEYS if app == BUNDLE else (),
    )


class Presentation(Device):
    """Extra app access exists only inside the signed, single-use test image."""

    def command_code(self, cmd):
        if self.app not in NAMES.values():
            raise Protected("Lost foreground")
        check = f"""
if result.get('modal') is not False and not (
        result.get('bundle')=={BUNDLE!r} and result.get('title') in
        ('Select a Template','Save','Save As','Confirm File Format','Insert Image')):
    sys.exit(77)
"""
        if cmd.verb in ("open_app", "open_url"):
            args = (
                ["open", "-b", NAMES[cmd.args["text"]]]
                if cmd.verb == "open_app"
                else ["open", "-b", BROWSER, cmd.args["text"]]
            )
            action = f"if result.get('modal'): sys.exit(77)\nsubprocess.run({args!r},check=True)"
        else:
            action = guest_script(cmd, SIZE, native=True, target_size=SIZE)
        return VERIFY + guarded(check + pointer_guard(cmd) + action, required_bundle=self.app)

    async def execute(self, cmd, frame):
        result = await super().execute(cmd, frame)
        if cmd.verb in ("open_app", "open_url"):
            self.app = NAMES[cmd.args["text"]] if cmd.verb == "open_app" else BROWSER
        if cmd.verb != "wait":
            view = self.current()
            self.log.keep(f"post-{self.request}", view)
            front = await inspect(self.env)
            self.log(
                "foreground",
                step=self.request,
                app=front.get("app"),
                title=front.get("title"),
                modal=front.get("modal"),
                frame=view.frame,
            )
        return result


class SlideStep(Controller):
    def __init__(self, device, state, generation, goal):
        super().__init__(device, dict(app="Impress", id="slides"), state, limit=36)
        self.armed = True
        self.generation = generation
        self.previous = None
        self.repeated = 0

    def command(self, line):
        return command(line, self.video.app)

    async def __call__(self, text, basis):
        self.video.check(self.generation)
        line, discarded = first_action(text)
        if discarded:
            self.video.log("discard_suffix", count=discarded)
        self.repeated = self.repeated + 1 if self.previous == line else 1
        self.previous = line
        if self.repeated > 3:
            return "Repeated action. Stopped.", "repeated"
        return await super().__call__(line, basis)


async def exercise(parts, config, folder, log):
    env = parts[0]
    desk = Presentation(*parts, log)
    async with asyncio.TaskGroup() as group:
        source = group.create_task(desk.live())
        try:
            await desk.after(0)
            await prepare(env, desk)
            first = await desk.after(time.monotonic_ns() + 1_000_000_000)
            front = await inspect(env)
            if front.get("bundle") != BUNDLE or front.get("title") != "Select a Template":
                raise RuntimeError("Presentation initial state changed")
            desk.app = BUNDLE
            desk.selected = set(NAMES.values())
            if config.arm == "preflight":
                await desk.execute(command("press esc", BUNDLE), first)
                view = await desk.after(time.monotonic_ns() + 1_000_000_000)
                letters = " ".join(await asyncio.to_thread(ocr, view)).lower()
                state = await inspect(env)
                if not (
                    state.get("bundle") == BUNDLE
                    and state.get("modal") is False
                    and state.get("title") != "Select a Template"
                    and "slide" in letters
                ):
                    raise RuntimeError("Template dismissal unverified")
                log("preflight", frame=view.frame, template_closed=True)
                return
            goal = instruction(False)
            system = (
                (TOOL_SYSTEM if config.modelbest else LOCAL_SYSTEM)
                .replace("Stay in the foreground app.", "Use only the authorized foreground applications.")
                .replace("same documentation site only", "approved public image sources only")
                + EXTRA
                + POLICY
            )
            log.keep("first", first)
            log("begin", frame=first.frame, instruction=goal)
            t = time.monotonic_ns()
            try:
                status = await drive_host(desk, goal, desk.generation, config, system, SlideStep)
            except Exception as exc:
                status = "error"
                log("failure", kinds=list(failures(exc)))
            log("end", status=status, seconds=(time.monotonic_ns() - t) / 1e9)
            last = await desk.after(time.monotonic_ns() + 650_000_000)
            log.keep("final", last)
            state = await inspect(env)
            log("final", state=state, frame=last.frame, metadata=await inspect_file(env, state))
            await collect(env, folder, log, await inventory(env))
            await view_saved(env, desk, t, False)
            log("checked", seconds=(time.monotonic_ns() - t) / 1e9)
        finally:
            source.cancel()
    log.read_views()


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("arm", choices=["preflight", "S35", "M55"])
    p.add_argument("--model-dir", type=Path)
    p.add_argument("--modelbest", action="store_true")
    p.add_argument("--interface")
    p.add_argument("--ipv4")
    args = p.parse_args()
    if (args.arm == "M55") != args.modelbest or (args.arm == "S35") != bool(args.model_dir):
        p.error("Select only the requested backend")
    verify()
    os.umask(0o077)
    if args.arm != "preflight":
        subprocess.run(
            ["shasum", "-a", "256", "-c", MANIFEST], cwd=PROJECT, check=True, stdout=subprocess.DEVNULL
        )
    # Keep all original attempts. The post-fix regression has its own immutable ledger.
    path = ROOT.parent / "presentation-input" / args.arm
    path.mkdir(parents=True, exist_ok=True)
    for prior in path.glob("*/events.jsonl"):
        if any(json.loads(s)["event"] == "begin" for s in prior.read_text().splitlines()):
            raise RuntimeError("Task already submitted")
    folder = path / str(time.time_ns())
    folder.mkdir()
    with (folder / "events.jsonl").open("x", buffering=1) as file:
        log = SlidesJournal(file)
        log("plan", arm=args.arm, manifest=None if args.arm == "preflight" else sha(MANIFEST))
        try:
            with guest(folder, private_desktop=True) as parts:
                verify_guest(parts[0], log)
                log("install", **install(parts[0], folder))
                asyncio.run(exercise(parts, args, folder, log))
        except Exception as exc:
            log("abort", kinds=list(failures(exc)))
            raise


if __name__ == "__main__":
    main()
