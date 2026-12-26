"""Unscored guest-only focus test. No model, key presses, pointer actions or fuzzy aliases."""
import argparse
import asyncio
import inspect as source
import json
import secrets
from pathlib import Path

import slides
from bench import ROOT, Journal, LiveVideo, ready
from guest_guard import guarded
from machine import guest
from scenarios import guest_command, inspect, normalized, ocr, prepare
from slide_fixture import BUNDLE, install
from storage import sha, verify
from trial import now

FINDER = "com.apple.finder"
EDITOR = "com.apple.TextEdit"


def identity(app):
    """Sent to the guest. A display name alone cannot identify a running process."""
    launched = app.launchDate()
    name, bundle = app.localizedName(), app.bundleIdentifier()
    if not (name and bundle and launched and app.processIdentifier() > 0) or app.isTerminated():
        raise ValueError("Missing application identity")
    return dict(pid=app.processIdentifier(), bundle=str(bundle), name=str(name),
                launched=int(launched.timeIntervalSince1970() * 1000))


def restore(target, requested, current, running, activate):
    """Only refocus the same running instance after an exact explicit request."""
    if len(running) != 1 or identity(running[0]) != target:
        return dict(status="target_changed")
    if requested.strip().casefold().removesuffix(".app") != target["name"].casefold():
        return dict(status="unknown_name", available=target["name"])
    if not current():
        return dict(status="focus_changed")
    return dict(status="requested" if activate(running[0]) else "not_activated")


async def controlled(env, bundle, payload):
    output = await guest_command(env, guarded(payload, required_bundle=bundle))
    lines = output.splitlines()
    if len(lines) != 3 or lines[-1] != "posted":
        raise RuntimeError("Failed guarded foreground check")
    front, answer = map(json.loads, lines[:2])
    if front.get("modal") or front["bundle"] != bundle:
        raise RuntimeError("Unexpected foreground")
    return answer


async def wait_for_view(env, video, bundle, terms, title=None):
    until = now() + 12_000_000_000
    while now() < until:
        view = await video.after(now())
        state = await inspect(env)
        if state.get("bundle") == bundle and not state.get("modal") and (not title or state["title"] == title):
            words = normalized(" ".join(await asyncio.to_thread(ocr, view)))
            if all(normalized(term) in words for term in terms):
                return view.frame, state
        await asyncio.sleep(.25)
    raise RuntimeError(f"Foreground and live video did not confirm {bundle}")


async def measure(env, video, bundle, terms, unknown):
    first, before = await wait_for_view(env, video, bundle, terms)
    target = await controlled(env, bundle, source.getsource(identity) + "\nprint(json.dumps(identity(front)))")
    if target["bundle"] != bundle or before["app"] != target["name"]:
        raise RuntimeError("Target changed")
    # This focus change is test setup. The recovery action below never launches
    # a process or sends an input event to Finder.
    await controlled(env, bundle, """
import subprocess
if result.get('modal'): raise RuntimeError("Unexpected dialog")
subprocess.run(['/usr/bin/open','-a','Finder'], check=True)
print(json.dumps(True))
""")
    away, _ = await wait_for_view(env, video, FINDER, ["Finder"])

    async def request(name):
        return await controlled(env, FINDER, source.getsource(identity) + source.getsource(restore) + f"""
import AppKit
if result.get('modal'): raise RuntimeError("Unexpected dialog")
target = {target!r}
running = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(target['bundle'])
def current():
    return front.isActive() and front.processIdentifier() == AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()
def activate(app):
    return app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
print(json.dumps(restore(target, {name!r}, current, running, activate)))
""")

    failed = await request(unknown)
    if failed != dict(status="unknown_name", available=target["name"]):
        raise RuntimeError("Unconfirmed name rejection")
    still_away, _ = await wait_for_view(env, video, FINDER, ["Finder"])
    start = now()
    result = await request(target["name"])
    if result["status"] != "requested":
        raise RuntimeError("No activation")
    after, state = await wait_for_view(env, video, bundle, terms, before["title"])
    elapsed = (now() - start) / 1e9
    if not first < away < still_away < after or before["document"] != state["document"]:
        raise RuntimeError("Wrong document or video order")
    video.log("restored", bundle=bundle, first=first, away=away, rejected=still_away,
              final=after, name=target["name"], elapsed=round(elapsed, 3))


async def check(env, pid, window, log):
    marker = "Sample " + str(secrets.randbelow(900) + 100)
    case = dict(text=marker, app="TextEdit", ready=marker)
    video = LiveVideo(env, pid, window, log, "local")
    await prepare(env, case)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await ready(video, env, case)
        await measure(env, video, EDITOR, [marker], "TextEdit Preview")
        await slides.prepare(env, video)
        await measure(env, video, BUNDLE, ["libreoffice", "slide", "presentations"], "LibreOffice Impress")
        stream.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    label = parser.parse_args().label
    if not label.isalnum():
        parser.error("Expected a new label")
    verify()
    folder = ROOT / label
    folder.mkdir(mode=0o700, exist_ok=False)
    path = folder / "events.jsonl"
    with path.open("x", buffering=1) as out, guest(folder) as parts:
        journal = Journal(out)
        journal("probe", code=sha(Path(__file__)), base=sha(slides.MANIFEST))
        journal("installed", **install(parts[0], folder))
        asyncio.run(check(*parts, journal))
    rows = [{k: v for k, v in e.items() if k not in {"event", "ns"}}
            for e in journal.events if e["event"] == "restored"]
    print(json.dumps(dict(checks=rows, sha256=sha(path))))
