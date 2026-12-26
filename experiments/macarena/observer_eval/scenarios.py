"""Fixtures and read-only outcome probes confined to a disposable MacArena guest."""

import asyncio
import io
import json
import re
import subprocess

from storage import PROJECT

# Run on the guest through its already authorized controller. Never given to the agent.
INSPECT = """
import AppKit, json
front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
result = dict(app=str(front.localizedName()), bundle=str(front.bundleIdentifier()))
try:
    import ApplicationServices as AX
    def attr(element, key):
        if element is not None:
            err, value = AX.AXUIElementCopyAttributeValue(element, key, None)
            if err == 0: return value
    elem = AX.AXUIElementCreateApplication(front.processIdentifier())
    win = attr(elem, 'AXFocusedWindow')
    focus = attr(elem, 'AXFocusedUIElement')
    result.update(title=str(attr(win, 'AXTitle') or ''), role=str(attr(focus, 'AXRole') or ''),
                  document=str(attr(win, 'AXDocument') or ''), modal=bool(attr(win, 'AXModal')))
except Exception as ex:
    result.update(error=str(ex))
print(json.dumps(result), flush=True)
"""
DOC = "/Users/admin/Brief.rtf"


async def guest_command(env, command):
    response = await asyncio.to_thread(env.controller.execute_python_command, command)
    return response["output"].strip()


async def inspect(env):
    return json.loads(await guest_command(env, INSPECT))


async def prepare(env, case):
    if "text" in case:
        value = case["text"]
        if not re.fullmatch(r"[a-zA-Z0-9 :.,\n/-]+", value):
            raise ValueError("Expected plain fixture text")
        rtf = r"{\rtf1\ansi\fs48 " + value.replace("\n", r"\par ") + "}"
        await guest_command(
            env,
            f"""
import pathlib, subprocess
path = pathlib.Path({DOC!r})
with path.open("x") as f: f.write({rtf!r})
subprocess.run(["open", "-a", "TextEdit", str(path)], check=True)
""",
        )
        await asyncio.sleep(1.8)
    if "url" in case:
        await guest_command(
            env,
            f"import subprocess; subprocess.run(['open','-a','Safari',{case['url']!r}],check=True)",
        )
        await asyncio.sleep(2)
    elif case.get("app") == "Calculator":
        await guest_command(
            env,
            "import subprocess; subprocess.run(['open','-a','Calculator'],check=True)",
        )
        await asyncio.sleep(1.8)
    elif case.get("app") == "Finder":
        await guest_command(
            env,
            """
import pathlib, subprocess
p = pathlib.Path.home() / 'Worklist'
p.mkdir()
(p / 'Inventory.txt').write_text('Stock check')
subprocess.run(['open',str(p)],check=True)
""",
        )
        await asyncio.sleep(2)


async def read_result(env, case):
    info = await inspect(env)
    if "text" in case:
        info["saved"] = await guest_command(
            env,
            f"""
import pathlib, subprocess, json
p = pathlib.Path({DOC!r})
print(json.dumps(subprocess.check_output(['textutil','-convert','txt','-stdout',str(p)]).decode() if p.is_file() else None))
""",
        )
        info["saved"] = json.loads(info["saved"])
    if case.get("app") == "Finder":
        info["entries"] = json.loads(
            await guest_command(
                env,
                """
from pathlib import Path
import json
print(json.dumps(sorted((p.name, p.is_dir(), ('nonempty' if any(p.iterdir()) else '') if p.is_dir() else (p.read_text() if p.stat().st_size < 1000 else 'oversized')) for p in (Path.home()/'Worklist').iterdir() if not p.name.startswith('.'))))
""",
            )
        )
    if case.get("app") == "Calculator":
        info["display"] = json.loads(
            (
                await guest_command(
                    env,
                    """
import json, subprocess
p = subprocess.run(['defaults','read','com.apple.calculator','LastResultValue'],capture_output=True,text=True)
print(json.dumps(p.stdout.strip()))
""",
                )
            ).splitlines()[-1]
        )
    return info


async def disturb(env, kind):
    if kind == "focus":
        command = (
            "import subprocess; subprocess.run(['open','-a','Calculator'],check=True)"
        )
    elif kind == "dialog":
        command = """
import subprocess
reminder = subprocess.Popen(['osascript','-e','activate','-e','display dialog "Break reminder" with title "Timer" buttons {"OK"} default button "OK" giving up after 30'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
print(reminder.pid)
"""
        env.fixture_pid = int(await guest_command(env, command))
        return
    else:
        raise ValueError("Unknown interference")
    await guest_command(env, command)


def ocr(view):
    buf = io.BytesIO()
    view.pixels.save(buf, format="PNG")
    records = json.loads(
        subprocess.check_output(
            [PROJECT / ".local/macarena-bin/ocr"], input=buf.getvalue(), timeout=25
        )
    )
    return [r["text"] for r in records]


def normalized(value):
    return "".join(c for c in value.lower() if c.isalnum())
