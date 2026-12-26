"""Verify guest-only input and observe host counters without reading clipboard contents."""
import json
import secrets
import time


def host_sample():
    import AppKit
    import Quartz
    import objc
    with objc.autorelease_pool():
        event = Quartz.CGEventCreate(None)
        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if event is None or not app:
            raise RuntimeError("Unavailable host status")
        point = Quartz.CGEventGetLocation(event)
        return ((point.x, point.y), int(AppKit.NSPasteboard.generalPasteboard().changeCount()),
                int(app.processIdentifier()))


class Witness:
    """Only counts leave this object. A host change may be the user's own input."""
    def __init__(self):
        self.sample = host_sample()
        self.counts = [0, 0, 0]
        self.samples = 1

    def check(self):
        new = host_sample()
        for i, (a, b) in enumerate(zip(self.sample, new)):
            self.counts[i] += int(a != b)
        self.sample = new
        self.samples += 1

    def report(self):
        self.check()
        return dict(samples=self.samples, pointer_changes=self.counts[0],
                    pasteboard_changes=self.counts[1], focus_changes=self.counts[2])


def verify_guest(env, log):
    """Probe only the fresh clone, before the exercise and before any video upload."""
    witness = Witness()
    token = secrets.token_hex(18)
    execute = env.controller.execute_python_command
    code = f"""
import AppKit, json, subprocess
if not subprocess.check_output(["sysctl","-n","hw.model"]).startswith(b"VirtualMac") or \
        subprocess.check_output(["sysctl","-n","kern.hv_vmm_present"]).strip() != b"1":
    raise RuntimeError("Not in the disposable guest")
pb=AppKit.NSPasteboard.generalPasteboard()
pos=tuple(pyautogui.position())
pt=(512,360) if pos != (512,360) else (128,120)
before=pb.changeCount()
pb.clearContents()
pb.setString_forType_({token!r},AppKit.NSPasteboardTypeString)
pyautogui.moveTo(*pt)
print(json.dumps(dict(start=pos,moved=tuple(pyautogui.position())==pt,own_board=pb.changeCount()>before
 and pb.stringForType_(AppKit.NSPasteboardTypeString)=={token!r})))
"""
    data = json.loads(execute(code)["output"])
    original = data.pop("start")
    if not all(type(x) is int for x in original) or len(original) != 2:
        raise ValueError("Invalid guest pointer")
    for _ in range(12):
        witness.check()
        time.sleep(.025)
    result = execute(f"""
import AppKit, json
pb=AppKit.NSPasteboard.generalPasteboard()
same=pb.stringForType_(AppKit.NSPasteboardTypeString)=={token!r}
if same: pb.clearContents()
pyautogui.moveTo(*{original!r})
print(json.dumps(dict(same_board=same, restored=list(pyautogui.position())=={original!r})))
""")
    data.update(json.loads(result["output"]))
    log("isolation", guest=data, host=witness.report())
    if not all(data.get(k) is True for k in ("moved", "own_board", "same_board", "restored")):
        raise RuntimeError("Guest devices not verified")
