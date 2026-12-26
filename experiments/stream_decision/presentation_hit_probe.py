"""Probe hit testing and send one template click in a fresh guest without an LLM."""

import asyncio
import io
import json
import os
from pathlib import Path
import tempfile
import time

from guest_guard import guarded
from environment import InputDenied
from skydive_agent.types import ActionCommand
from machine import guest
from scenarios import inspect
from slide_fixture import BUNDLE, install
from slides import SlidesJournal, prepare
from storage import PROJECT, verify
from skydive_desk.device import VERIFY, pointer_guard
from stream_decision.presentation_eval import ROOT, Presentation, command


def prior_points():
    result = {}
    for p in sorted(ROOT.glob("*/*/events.jsonl")):
        arm = p.parents[1].name
        if arm not in {"M55", "S35"}:
            continue
        rows = list(map(json.loads, p.read_text().splitlines()))
        for row in rows:
            if row["event"] == "dispatch" and "x" in row:
                result[f"{arm}-{row['frame']}"] = [row["x"], row["y"]]
    return result


async def inspect_points(d):
    targets = prior_points()
    code = VERIFY + guarded(
        f"""
import Quartz as q
pid=front.processIdentifier()
agent=AppKit.NSApplication.sharedApplication()
agent.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
windows=q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly,0)
summary=[[str(w.get('kCGWindowOwnerName')),int(w.get('kCGWindowLayer',0)),float(w.get('kCGWindowAlpha',0)),
          [int(w['kCGWindowBounds'][k]) for k in ('X','Y','Width','Height')]] for w in windows[:18]]
def window(x,y):
    for w in windows:
        r=w.get('kCGWindowBounds',{{}})
        if (w.get('kCGWindowAlpha',0)>0 and r and r['X']<=x<r['X']+r['Width']
                and r['Y']<=y<r['Y']+r['Height']):
            return 'own' if w.get('kCGWindowOwnerPID')==pid else str(w.get('kCGWindowOwnerName'))
    return 'none'
def hit(x,y):
    err,hit=AX.AXUIElementCopyElementAtPosition(AX.AXUIElementCreateSystemWide(),x,y,None)
    if err or hit is None: return 'AX '+str(err)
    err,owner=AX.AXUIElementGetPid(hit,None)
    if err: return 'PID '+str(err)
    return 'own' if owner==pid else 'other'
def appkit(x,y):
    bounds=AppKit.NSScreen.screens()[0].frame()
    if bounds.size.width!=1280 or bounds.size.height!=800:
        raise ValueError('display')
    win=AppKit.NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_((x+.5,bounds.size.height-y-.5),0)
    row=next((w for w in windows if w.get('kCGWindowNumber')==win),None)
    if row is None:return 'unknown-'+str(win)
    if row.get('kCGWindowOwnerPID')!=pid:return str(row.get('kCGWindowOwnerName'))
    return 'own' if row.get('kCGWindowLayer')==0 else 'own-panel'
points={{}}
counts={{}}
examples={{}}
for y in range(70,750,85):
    for x in range(40,1280,125):
        combo=appkit(x,y)+' / '+hit(x,y)
        counts[combo]=counts.get(combo,0)+1
        examples.setdefault(combo,[x,y])
for name,(x,y) in {targets!r}.items():
    points[name]=[appkit(x,y),hit(x,y),window(x,y)]
print(json.dumps(dict(grid=counts,targets=points,state=result['title'],modal=result['modal'],windows=summary,examples=examples,
 unchanged=AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()==pid)))
""",
        required_bundle=BUNDLE,
    )
    reply = (await d.call(code, d.generation)).splitlines()
    if not reply or reply[-1] != "posted":
        raise RuntimeError("Unexpected foreground during template probe")
    data = json.loads(reply[-2])
    print(reply[-2], flush=True)
    return data


async def verify_checks(d, info):
    confirmed = {}
    for label, xy in info["examples"].items():
        cmd = ActionCommand("click", dict(x=xy[0], y=xy[1]), "")
        try:
            result = await d.call(VERIFY + guarded(pointer_guard(cmd), required_bundle=BUNDLE), d.generation)
            ok = result.splitlines()[-1] == "posted"
        except InputDenied:
            ok = False
        confirmed[label] = ok
    print(json.dumps(dict(checks=confirmed)), flush=True)
    if any(ok != k.startswith("own / ") for k, ok in confirmed.items()):
        raise RuntimeError("Mismatch between owner and posting guard")
    # Send one real input in a fresh template chooser, at a grid point
    # inside the gallery. No task instruction or content is provided.
    if info["state"] == "Select a Template" and "own / AX -25208" in confirmed:
        x, y = info["examples"]["own / AX -25208"]
        await d.execute(ActionCommand("click", dict(x=x, y=y), ""), d.current())
        after = await inspect(d.env)
        if after.get("bundle") != BUNDLE:
            raise RuntimeError("Unexpected foreground")
        print(json.dumps(dict(confirmed_click=True, frame=d.current().frame)), flush=True)


async def probe(parts):
    d = Presentation(*parts, SlidesJournal(io.StringIO()))
    async with asyncio.TaskGroup() as group:
        source = group.create_task(d.live())
        try:
            await d.after(0)
            await prepare(d.env, d)
            d.app = BUNDLE
            d.selected = {BUNDLE}
            info = await inspect_points(d)
            await verify_checks(d, info)
            for count in range(3):
                state = await inspect(d.env)
                if state.get("bundle") != BUNDLE or not (
                    state.get("title") == "Select a Template"
                    or state.get("title", "").startswith("Tip of the Day")
                    or (count == 1 and state.get("title") == "Untitled 1")
                ):
                    break
                await d.execute(command("press esc", BUNDLE), d.current())
                await d.after(time.monotonic_ns() + 3_000_000_000)
                info = await inspect_points(d)
                await verify_checks(d, info)
                if (await inspect(d.env)).get("title", "").startswith("Tip of the Day"):
                    continue
                await d.after(time.monotonic_ns() + 2_000_000_000)
        finally:
            source.cancel()


if __name__ == "__main__":
    verify()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=PROJECT / "runs/stream-decision") as tmp:
        folder = Path(tmp)
        with guest(folder, private_desktop=True) as parts:
            install(parts[0], folder)
            asyncio.run(probe(parts))
