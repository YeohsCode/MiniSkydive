"""Test native text input on synthetic data in a fresh TextEdit guest only."""

import argparse
import ast
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path

from check_revisions import HISTORY, read_manifest
from guest_keys import guest_script
from language_probe import recognize
from machine import guest
from scenarios import guest_command, inspect as front, normalized, prepare, read_result
from storage import PROJECT, sha, verify
from transfer import WORDS, HAN
from trial import Video, now

from skydive_agent.actions import executor
from skydive_agent.actions.parser import parse_action_line


def sample():
    rng = secrets.SystemRandom()

    def english(n):
        return " ".join(rng.choices(WORDS, k=n))

    def cjk():
        return "".join(rng.sample(HAN, 3))

    data = [
        ("short", english(3)), ("long", english(14)),
        ("mixed", f"{cjk()}，{english(2)}？"), ("multiline", f"{cjk()}\n{english(3)}\n{cjk()}"),
        ("surrogate", english(4)[:15] + "🌍" + cjk()),
        ("combining", english(4)[:15] + "e\u0301 " + cjk()),
    ]
    rng.shuffle(data)
    return [dict(kind=kind, value=value, sentinel=english(4)) for kind, value in data]


def legacy_source(source):
    """Never compare the promoted executor with itself. Restore the old file off-tree."""
    rel = source.relative_to(PROJECT)
    digest = read_manifest("development")[rel]
    with tempfile.TemporaryDirectory(prefix="skydive-input-") as root:
        path = Path(root) / rel
        path.parent.mkdir(parents=True)
        shutil.copyfile(source, path)
        if sha(path) != digest:
            subprocess.run(["git", "apply", "--reverse", f"--include={rel}", str(HISTORY / "fourth.patch")],
                           cwd=root, check=True)
        if sha(path) != digest:
            raise ValueError("Original input executor differs from the recorded comparison")
        code = path.read_text()
    cls = next(n for n in ast.parse(code).body if isinstance(n, ast.ClassDef) and n.name == "MacOSExecutor")
    functions = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    lines = code.splitlines(keepends=True)
    old = "class Legacy:\n"
    for name in ("_type_text_sync", "_press_keys_sync"):
        fn = functions[name]
        old += "".join(lines[fn.lineno - 1:fn.end_lineno])
    return digest, old


def methods(source, candidate):
    digest, legacy = legacy_source(source)
    return digest, dict(
        legacy=legacy + "\nLegacy()._type_text_sync(text)",
        direct=candidate.read_text().replace("from __future__ import annotations", "") +
               "\ntype_unicode(text, SYNTHETIC_EVENT_TAG)",
    )


SETUP = """
import AppKit, ApplicationServices as AX, subprocess, time, json
import unicodedata
def check():
    app=AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    if not app or str(app.bundleIdentifier())!='com.apple.TextEdit':
        raise RuntimeError("Lost editor focus")
    obj=AX.AXUIElementCreateApplication(app.processIdentifier())
    def get(ref,key):
        error, value=AX.AXUIElementCopyAttributeValue(ref,key,None)
        if error: raise RuntimeError("Missing "+key)
        return value
    win=get(obj,'AXFocusedWindow')
    if str(get(win,'AXTitle'))!='Brief.rtf' or get(win,'AXModal'):
        raise RuntimeError("Wrong document")
    field=get(obj,'AXFocusedUIElement')
    if get(field,'AXRole')!='AXTextArea':
        raise RuntimeError("Missing text box")
    return str(get(field,'AXValue'))

pb=AppKit.NSPasteboard.generalPasteboard()
def snapshot():
    return {str(k):bytes(pb.dataForType_(k) or b'') for k in pb.types()}
"""


async def exercise(env, script, case):
    setup = f"""
MAC_KEYCODES={executor.MAC_KEYCODES!r}
MODIFIER_ALIASES={executor.MODIFIER_ALIASES!r}
SYNTHETIC_EVENT_TAG={executor.SYNTHETIC_EVENT_TAG!r}
text={case["value"]!r}
sentinel={case["sentinel"]!r}
original=check()
pb.clearContents()
pb.setString_forType_(sentinel,'public.utf8-plain-text')
rtf=('{{\\\\rtf1\\\\ansi '+sentinel+'}}').encode('ascii')
pb.setData_forType_(AppKit.NSData.dataWithBytes_length_(rtf, len(rtf)), 'public.rtf')
before=snapshot()
if not all(k in before for k in ['public.rtf','public.utf8-plain-text']): raise RuntimeError("Invalid seed")
count=pb.changeCount()
t0=time.perf_counter()
"""
    verify_state = """
delta=round((time.perf_counter()-t0)*1000,2)
time.sleep(.35)
actual=check()
after=snapshot()
print(json.dumps(dict(entered=actual==text, old_text=actual==sentinel, preserved=before==after,
                      input_nfc=unicodedata.normalize('NFC',actual)==unicodedata.normalize('NFC',text),
                      unchanged=count==pb.changeCount(), duration_ms=delta,
                      before_types=sorted(before), after_types=sorted(after))))
"""
    return json.loads(await guest_command(env, SETUP + setup + script + "\n" + verify_state))


async def run(env, pid, window, cases, scripts, log):
    video = Video(env, pid, window, lambda *a, **kw: None)
    fixture = dict(app="TextEdit", text="Unsent draft")

    async def shortcut(line):
        info = await front(env)
        if info["app"] != "TextEdit" or info["modal"] or info["role"] != "AXTextArea":
            raise RuntimeError("Lost editor")
        await guest_command(env, guest_script(parse_action_line(line), (1280, 800), native=True))
        await asyncio.sleep(.25)

    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await video.after(now())
        env.controller.verify_input()
        await prepare(env, fixture)
        for i, case in enumerate(cases):
            order = ("legacy", "direct") if i % 2 == 0 else ("direct", "legacy")
            for mode in order:
                await shortcut("hotkey CMD+A")
                stats = await exercise(env, scripts[mode], case)
                await shortcut("hotkey CMD+S")
                view = await video.after(now())
                state = await read_result(env, fixture)
                readings = await asyncio.to_thread(recognize, PROJECT / "runs/observer26/ocr-multi", view)
                saved = (state.get("saved") or "").rstrip("\r\n")
                log(dict(
                    mode=mode, index=i, frame=view.frame, **stats,
                    saved=saved == case["value"],
                    saved_nfc=unicodedata.normalize("NFC", saved) == unicodedata.normalize("NFC", case["value"]),
                    visible=any(normalized(case["value"]) in normalized(" ".join(lines)) for lines in readings),
                    observed=readings[1],
                ))
        stream.cancel()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    source = Path(executor.__file__).resolve()
    if not args.label.isalnum() or not source.is_relative_to(PROJECT / "src"):
        parser.error("Use the development Python path and a new label")
    os.umask(0o077)
    verify()
    digest, scripts = methods(source, args.source)
    root = PROJECT / "runs/observer26" / args.label
    root.mkdir(exist_ok=False)
    cases = sample()
    with (root / "events.jsonl").open("x", buffering=1) as file:
        def log(row):
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
            print({k: row[k] for k in ("mode", "index", "entered", "preserved", "saved", "visible") if k in row})

        log(dict(event="plan", cases=cases, source=digest, candidate=sha(args.source), script=sha(Path(__file__))))
        with guest(root) as parts:
            asyncio.run(run(*parts, cases, scripts, log))


if __name__ == "__main__":
    main()
