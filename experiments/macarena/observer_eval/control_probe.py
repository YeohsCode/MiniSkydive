"""Exercise the macOS candidate preconditions inside one disposable guest only."""

import argparse
import asyncio
import inspect
import json
import os
from pathlib import Path

from guest_guard import guarded
from guest_keys import guest_script
from machine import guest
from scenarios import disturb, guest_command, inspect as frontmost, normalized, ocr, prepare
from storage import PROJECT, sha, verify
from trial import Video, now

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent import speculative as spec


async def check(env, video, log, phase):
    # The real OS probe runs inside the VM. Do not call it on the host.
    code = (
        "import json, sys, time, subprocess\nfrom typing import Any\n"
        + "_MACOS_PROBE_JXA = " + repr(getattr(spec, "_MACOS_PROBE_JXA", None)) + "\n"
        + inspect.getsource(spec.probe_macos_state)
        + "\nprint(json.dumps(probe_macos_state()))"
    )
    original = await frontmost(env)
    observed = now()
    prev = await video.after(observed)
    item = spec.build_candidate(
        dict(candidate_id="check", action_raw="press left", expected_feedback="Caret moves",
             precondition=dict(app_frontmost="TextEdit", focus_role="AXTextArea"),
             ttl_ms=6000, risk="safe_focus"),
        task_id="probe", intent_version=1, depends_on="previous",
        basis_frame=prev.frame, now_ns=observed,
    )
    report = json.loads(await guest_command(env, code))
    info = spec.checked_probe(lambda: report)
    view = await video.after(now())
    ts = now()
    state = spec.RealStateSnapshot(
        view.frame, ts, 1, stream_alive=not info.get("error"),
        app_frontmost=info.get("app_frontmost"), focus_role=info.get("focus_role"),
        modal_visible=info.get("modal_visible", False),
    )
    # Only the pure policy function is tested here. There is no dispatch callback.
    result = spec.verify_candidate(item, state, parent_action_ok=True, parent_done_frame=prev.frame, now_ns=ts)
    latest = await frontmost(env)
    # Omit the trusted reminder PID so that this alert is treated as unknown.
    # The script deliberately contains no input or GUI action.
    gate = await guest_command(env, guarded("pass"))
    witness, outcome = gate.splitlines()
    if json.loads(witness)["app"] != latest["app"]:
        raise RuntimeError("Focus changed during preflight")
    if (outcome == "posted") != (latest["app"] in {"TextEdit", "Calculator"}):
        raise RuntimeError(f"Unexpected preflight for {phase}: {outcome}")
    lines = await asyncio.to_thread(ocr, view)
    log(dict(
        phase=phase, before=original["app"], after=latest["app"], role=latest.get("role"),
        frame=view.frame, recognized=lines, measured_ms=report.get("probe_ms"),
        observed=info.get("app_frontmost"), focus=info.get("focus_role"),
        modal=info.get("modal_visible"), error=info.get("error"),
        admitted=result.ok, reason=result.reason, preflight=outcome,
    ))
    if result.ok and phase != "editor":
        raise RuntimeError("Candidate check passed under interference")


async def wait_visible(env, video, app, words):
    """Require the new app AND its actual dialog in video before testing the probe."""
    deadline = now() + 15_000_000_000
    while now() < deadline:
        state = await frontmost(env)
        if state["app"] == app:
            frame = await video.after(now())
            text = normalized(" ".join(await asyncio.to_thread(ocr, frame)))
            if all(w in text for w in words) and state == await frontmost(env):
                return
        await asyncio.sleep(.35)
    raise RuntimeError("Could not independently confirm dialog")


async def check_dialogs(env, video, log):
    action = guest_script(parse_action_line("hotkey CMD+O"), (1280, 800), native=True)
    receipt = await guest_command(env, guarded(f"""
import AppKit
front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
if str(front.bundleIdentifier()) != 'com.apple.TextEdit': raise RuntimeError("Lost editor")
{action}
"""))
    if receipt.splitlines()[-1] != "posted":
        raise RuntimeError("Could not open the editor panel safely")
    await wait_visible(env, video, "TextEdit", ("cancel", "open"))
    await check(env, video, log, "open")
    await disturb(env, "dialog")
    await wait_visible(env, video, "osascript", ("timer", "breakreminder"))
    await check(env, video, log, "alert")


async def run(env, pid, window, log, dialogs):
    video = Video(env, pid, window, lambda *a, **kw: None)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await video.after(now())
        env.controller.verify_input()
        await prepare(env, dict(app="TextEdit", text="Careful editing"))
        await check(env, video, log, "editor")
        if dialogs:
            await check_dialogs(env, video, log)
        else:
            for phase in ("focus", "dialog"):
                await disturb(env, phase)
                await asyncio.sleep(1.5)
                await check(env, video, log, phase)
        stream.cancel()


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("label")
    args.add_argument("--dialogs", action="store_true", help="test independently confirmed modal windows")
    options = args.parse_args()
    label = options.label
    path = Path(spec.__file__).resolve()
    if not label.isalnum() or not path.is_relative_to(PROJECT / "src"):
        args.error("Use an alphanumeric label and the development package")
    verify()
    os.umask(0o077)
    dest = PROJECT / "runs/observer26" / label
    dest.mkdir(parents=True, exist_ok=False)
    with (dest / "events.jsonl").open("x", buffering=1) as out:
        def save(data):
            out.write(json.dumps(data, ensure_ascii=False) + "\n")
            print({k: v for k, v in data.items() if k != "recognized"})

        order = ["editor", "open", "alert"] if options.dialogs else ["editor", "focus", "dialog"]
        save(dict(script=sha(Path(__file__)), source=sha(path), order=order))
        with guest(dest) as parts:
            asyncio.run(run(*parts, save, options.dialogs))
