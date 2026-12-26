"""Private desktop checks. This suite does not boot macOS or send input."""

import asyncio
import base64
import json
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from helljumper.contracts import Frame
from skydive_desk.decision import Step, requested_page, first_action
from skydive_desk.device import (
    BROWSER,
    CALCULATOR,
    EDITOR,
    MAX_TEXT,
    Device,
    action_code,
    document,
    pointer_guard,
)
from skydive_desk.session import Desktop
from skydive_desk.editing import Edit, SourceMismatch, mutating_input
from stream_decision.fc55 import action_of, initialize
from stream_decision.controls import Protected, parse


def encode(data):
    return base64.b64encode(data).decode()


def frame(seq=1, color="white", age=0):
    return Frame(
        seq, seq * 250, Image.new("RGB", (1280, 800), color), window=19, callback_ns=time.monotonic_ns() - age
    )


def fixture():
    instance = Device(Mock(), 8, 19, Mock())
    instance.app = EDITOR
    instance.selected.add(EDITOR)
    instance.file = "/Users/admin/SkydiveDesk/Note-ab2.txt"
    instance.ready = True
    instance.latest = frame()
    return instance


class Boundaries(unittest.TestCase):
    def test_original_text_is_required_and_escaped(self):
        before = '用户\n"quoted" \\n'
        text = "“line” -- don't\tedit\npress cmd+v"
        tool = initialize("x", editor=True)["payload"]["system"]["tools"][0]["function"]
        self.assertEqual(tool["name"], "edit_text")
        self.assertIn("before", tool["parameters"]["required"])
        args = dict(scope="selection", text=text, save=True, before=before)
        for payload in (args, json.dumps(args)):
            line = action_of(dict(call=dict(name="edit_text", arguments=payload)))
            self.assertIsNotNone(line)
            self.assertEqual(first_action(line), (line, 0))
            self.assertEqual(Edit.parse(line), Edit("selection", True, before, text))
        for wrong in (dict(args, before=12), dict(args, value=9), dict(scope="field", text=text, save=True)):
            self.assertIsNone(action_of(dict(call=dict(name="edit_text", arguments=wrong))))
        for bad in (
            '"only"',
            '"before" "after" extra',
            '"" ""',
            'null "after"',
            '"" "<|im_end|>"',
            '"" "\\ud800"',
            '"" "unfinished',
            '"old""new"',
        ):
            self.assertIsNone(Edit.parse("edit_text field save " + bad))
        self.assertEqual(Edit.parse('edit_text field draft "" "A"'), Edit("field", False, "", "A"))

    def test_guard_is_exact_and_does_not_return_data(self):
        values = dict(AXValue="雪\n'", AXSelectedText="雪")
        for scope, prop in (("field", "AXValue"), ("selection", "AXSelectedText")):
            for before in (values[prop], "", values[prop] + " ", "'); import sys; sys.exit(42)#"):
                guard = Edit(scope, False, before, "text").guard()
                out = Mock()
                namespace = dict(focus=1, attr=lambda _, key: values[key], sys=sys, print=out)
                if before == values[prop]:
                    exec(guard, namespace)
                    out.assert_not_called()
                else:
                    with self.assertRaises(SystemExit) as halt:
                        exec(guard, namespace)
                    self.assertEqual(halt.exception.code, 0)
                    out.assert_called_once_with("source-mismatch", flush=True)

    def test_model_cannot_overwrite_through_the_keyboard(self):
        case = {"app": "TextEdit", "id": "workspace"}
        for cmd in (
            'type "x"',
            "press cmd+v",
            "hotkey cmd+x",
            "press cmd+z",
            "press delete",
            "press backspace",
            "press enter",
            "press tab",
            "press space",
        ):
            self.assertTrue(mutating_input(parse(cmd, case)), cmd)
        for cmd in ("press cmd+a", "press cmd+s", "click 210 350", "press down", "press cmd+right"):
            self.assertFalse(mutating_input(parse(cmd, case)), cmd)

    def test_hit_test_only_falls_back_on_unimplemented_accessibility(self):
        # Run the exact guest check against fake frameworks. No events are sent.
        cmd = parse("click 160 250", {"app": "Safari", "id": "workspace"})
        script = compile(pointer_guard(cmd), "<guest-check>", "exec")
        ax, app, quartz, front = Mock(), Mock(), Mock(), Mock()
        front.processIdentifier.return_value = 33
        ax.kAXErrorNotImplemented = -25208
        ax.AXIsProcessTrusted.return_value = True
        ax.AXUIElementGetPid.return_value = (0, 33)
        app.NSApplicationActivationPolicyProhibited = 2
        agent = app.NSApplication.sharedApplication.return_value
        agent.activationPolicy.return_value = 2
        screen = Mock()
        screen.frame.return_value.size = (1280, 800)
        app.NSScreen.screens.return_value = [screen]
        window = app.NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_
        window.return_value = 67
        active = app.NSWorkspace.sharedWorkspace.return_value.frontmostApplication
        active.return_value = front
        front.isActive.return_value = True
        records = quartz.CGWindowListCopyWindowInfo
        own = dict(kCGWindowOwnerPID=33, kCGWindowIsOnscreen=True, kCGWindowNumber=67, kCGWindowLayer=0)
        records.return_value = [own]

        def check(error, allowed):
            ax.AXUIElementCopyElementAtPosition.return_value = (error, None if error else 42)
            with patch.dict(sys.modules, {"Quartz": quartz}):
                scope = dict(AX=ax, AppKit=app, sys=sys, front=front)
                if allowed:
                    exec(script, scope)
                else:
                    with self.assertRaises(SystemExit) as halt:
                        exec(script, scope)
                    self.assertEqual(halt.exception.code, 77)

        check(0, True)
        for invalid in (-25204, -25202, -25211):
            check(invalid, False)
        ax.AXUIElementGetPid.return_value = (0, 55)
        check(0, False)
        ax.AXIsProcessTrusted.return_value = False
        check(-25208, False)
        window.assert_not_called()
        ax.AXIsProcessTrusted.return_value = True
        check(-25208, True)
        # 0..1000 coordinates became (205, 200) in the 1280x800 guest.
        window.assert_called_once_with((205.5, 599.5), 0)
        for invalid in (
            [],
            [own, own],
            [dict(own, kCGWindowOwnerPID=77)],
            [dict(own, kCGWindowIsOnscreen=False)],
            [dict(own, kCGWindowLayer=2)],
            [dict(own, kCGWindowNumber=68)],
        ):
            records.return_value = invalid
            check(-25208, False)
        records.return_value = [own]
        active.return_value = None
        check(-25208, False)
        active.return_value = front
        window.return_value = 0
        check(-25208, False)

    def test_file_limits(self):
        for contents in (b"", "山 水\n".encode(), b"z" * MAX_TEXT):
            self.assertEqual(document(encode(contents)), encode(contents))
        for payload in (encode(b"text\x00"), encode(b"\xff"), encode(b"9" * (MAX_TEXT + 1)), "%%", 123):
            with self.assertRaises(ValueError):
                document(payload)

    def test_document_only(self):
        case = {"app": "TextEdit", "id": "workspace"}
        for cmd in ("press cmd+s", 'type "unfinished"', "hotkey cmd+v"):
            command = parse(cmd, case)
            with self.assertRaises(ValueError):
                action_code(command, EDITOR)
            script = action_code(command, EDITOR, file=fixture().file)
            compile(script, "<virtual-machine>", "exec")
            self.assertIn("AXTextArea", script)
            self.assertIn("AXDocument", script)
            self.assertIn("kern.hv_vmm_present", script)
            self.assertIn(fixture().file, script)
        with self.assertRaises(ValueError):
            action_code(parse('type "example"', case), BROWSER)

    def test_navigation_is_scoped(self):
        url = "https://www.iana.org/help/example-domains"
        self.assertEqual(requested_page("Please visit " + url), url)
        self.assertEqual(requested_page("打开https://example.net/r/8。"), "https://example.net/r/8")
        self.assertEqual(requested_page("Go to https://example.edu"), "https://example.edu/")
        for unsafe in (
            "https://www.iana.org.evil.invalid/",
            "https://user@www.iana.org/",
            "http://www.iana.org",
            "https://127.0.0.1/",
            "https://foo.local/",
            "https://internal.corp:4321/",
            "https://example.org/a?token=1",
            "https://example.net/a/../b",
            "https://example.net/a https://example.net/b",
        ):
            self.assertIsNone(requested_page(unsafe))
        cmd = parse("open_url " + url, dict(id="workspace", app="Safari", url=url))
        for app, permission in ((BROWSER, None), (CALCULATOR, url), (BROWSER, url + "/child")):
            with self.assertRaises(ValueError):
                action_code(cmd, app, permission)
        code = action_code(cmd, BROWSER, url)
        compile(code, "<virtual-machine>", "exec")
        self.assertIn(url, code)

    def test_pointer_and_shortcuts(self):
        case = {"app": "Safari", "id": "workspace"}
        for line in ('type "data"', "press cmd+v", "hotkey cmd+space", "click 30 0", "click 900 999"):
            with self.assertRaises(Protected):
                parse(line, case)
        self.assertIsNone(parse("click 1050 600", case))
        for command in ("click 500 500", "scroll 500 500 0 -260"):
            code = action_code(parse(command, case), BROWSER)
            self.assertIn("AXUIElementCopyElementAtPosition", code)
            self.assertIn("AXUIElementGetPid", code)
            compile(code, "<virtual-machine>", "exec")

    def test_calculator_keys_are_app_specific(self):
        for key in ("1", "shift+8", "shift+=", "-", "/", "=", "return", ".", "9"):
            cmd = parse("press " + key, dict(id="workspace", app="Calculator"))
            compile(action_code(cmd, CALCULATOR), "<virtual-machine>", "exec")
            with self.assertRaises(Protected):
                parse("press " + key, dict(id="workspace", app="Safari"))

    def test_one_action_per_observation(self):
        self.assertEqual(first_action("click 76, 249"), ("click 76 249", 0))
        self.assertEqual(first_action("scroll 212,874, 0,-110"), ("scroll 212 874 0 -110", 0))
        self.assertEqual(first_action('type "click 8, 9"'), ('type "click 8, 9"', 0))
        self.assertIsNone(parse(first_action("click 12, 25, 606")[0], {"app": "Calculator", "id": "test"}))
        for content in ('type "unfinished', 'type "a" press cmd+s', "", None):
            self.assertEqual(first_action(content), (None, 0))
        self.assertEqual(first_action('press "cmd+a"\npress cmd+v\npress cmd+s'), ("press cmd+a", 2))
        text = "type " + json.dumps('notes\npress cmd+a\n"a"')
        self.assertEqual(first_action(text), (text, 0))


@patch("skydive_desk.device.hidden_surface", return_value=True)
class Interruptions(unittest.IsolatedAsyncioTestCase):
    async def test_stale_video_never_drives_an_edit(self, identity):
        device = fixture()
        device.replace_focused = AsyncMock()
        step = Step(device, None, 0, "A sample")
        old = device.latest
        device.latest = frame(2, "black")
        message, stop = await step('edit_text field save "original" "a"', old)
        self.assertIn("Not executed", message)
        self.assertIsNone(stop)
        device.replace_focused.assert_not_awaited()
        device.latest = frame(3, age=2_000_000_000)
        with self.assertRaises(RuntimeError):
            device.current()
        identity.return_value = False
        device.latest = frame(4)
        with self.assertRaises(RuntimeError):
            device.current()

    async def test_wrong_original_stays_private_and_does_not_post(self, _):
        device = fixture()
        device.call = AsyncMock(return_value="source-mismatch")
        device.after = AsyncMock(return_value=device.latest)
        step = Step(device, None, 0, "test")
        message, stop = await step('edit_text field save "incorrect" "proposed"', device.latest)
        self.assertNotIn("incorrect", message)
        self.assertNotIn("proposed", message)
        self.assertIn("No edit", message)
        self.assertIsNone(stop)
        self.assertNotIn("CGEventPost", device.call.await_args.args[0])
        self.assertNotIn("pbcopy", device.call.await_args.args[0])
        device.latest = frame(2)
        _, stop = await step("done", device.latest)
        self.assertEqual(stop, "source_mismatch")

    async def test_racing_edit_cancels_paste_and_save(self, _):
        device = fixture()
        device.call = AsyncMock(side_effect=["posted", "source-mismatch"])
        device.after = AsyncMock(return_value=device.latest)
        with self.assertRaises(SourceMismatch):
            await device.replace_focused(Edit("field", True, "was", "now"), 0)
        self.assertEqual(device.call.await_count, 2)
        first, second = [c.args[0] for c in device.call.await_args_list]
        for code in (first, second):
            compile(code, "<guest>", "exec")
        self.assertLess(first.index("source-mismatch"), first.index("CGEventPost"))
        self.assertLess(second.index("source-mismatch"), second.index("pbcopy"))
        self.assertNotIn("press cmd+s", second)

    async def test_model_edit_cannot_bypass_checked_tool(self, _):
        device = fixture()
        device.execute = AsyncMock()
        step = Step(device, None, 0, "test")
        for line in ('type "x"', "hotkey cmd+v", "press backspace"):
            message, _stop = await step(line, device.latest)
            self.assertIn("edit_text", message)
        device.execute.assert_not_awaited()

    async def test_claim_is_not_a_save_receipt(self, _):
        d = fixture()
        d.saved = AsyncMock(side_effect=[False, False, None, True])
        step = Step(d, None, 0, "An open document")
        for expected in (None, "modified", "uncertain", "saved"):
            _, stop = await step("done", d.latest)
            self.assertEqual(stop, expected)
            if stop:
                step = Step(d, None, 0, "A new request")

    async def test_cancel_before_or_during_post(self, _):
        d = fixture()
        entered = threading.Event()
        release = threading.Event()

        def work(_):
            entered.set()
            release.wait(5)
            return {"output": "posted"}

        d.env.controller.execute_python_command.side_effect = work
        sending = asyncio.create_task(d.call("a", 0))
        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
        d.generation += 1
        sending.cancel()
        pending = asyncio.create_task(d.call("b", 0))
        await asyncio.sleep(0)
        self.assertTrue(d.lock.locked())
        self.assertFalse(pending.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await sending
        with self.assertRaises(RuntimeError):
            await pending
        d.env.controller.execute_python_command.assert_called_once_with("a")

    async def test_work_area_visibility(self, _):
        d = fixture()
        d.execute = AsyncMock()
        panel = Desktop(Mock(), SimpleNamespace(modelbest=False))
        panel.device = d
        manual = dict(op="manual", frame=1, command="click 300 320")
        for command in (manual, {"op": "export"}):
            with self.assertRaises(ValueError):
                await panel.command(command)
        await panel.command(dict(op="visible", show=True))
        panel.shown_id = 1
        panel.last_shown = d.latest.pixels
        await panel.command(manual)
        d.latest = frame(2, "red")
        with self.assertRaises(ValueError):
            await panel.command(manual)
        await panel.command(dict(op="visible", show=False))
        self.assertIsNone(panel.last_shown)
        self.assertIsNone(panel.shown_id)
        d.execute.assert_awaited_once()

    async def test_ack_uses_settled_preview_and_skips_identical_repaints(self, _):
        d = fixture()
        panel = Desktop(Mock(return_value=True), SimpleNamespace(modelbest=False))
        panel.device = d
        panel.visible = True
        await panel.publish()
        self.assertEqual(panel.shown_id, 1)
        d.latest = frame(2)
        await panel.publish()
        self.assertEqual(panel.shown_id, 1)
        d.latest = frame(3, "yellow")
        loop = asyncio.get_running_loop()
        loop.call_later(0.02, setattr, d, "latest", frame(4, "orange"))
        await panel.publish(settle=True)
        self.assertEqual(panel.shown_id, 4)
        self.assertEqual(panel.send.call_count, 2)
        self.assertEqual(panel.last_shown, d.latest.pixels)

    async def test_unauthorized_import_and_removal(self, _):
        d = fixture()
        for name, data in ((EDITOR, encode(b"text")), (CALCULATOR, encode(b"hi")), ("new", None)):
            with self.assertRaises(ValueError):
                await d.launch(name, data)
        d.env.controller.execute_python_command.assert_not_called()
        d.env.controller.execute_python_command.side_effect = RuntimeError("hide failed")
        with self.assertRaises(RuntimeError):
            await d.remove(EDITOR)
        self.assertNotIn(EDITOR, d.selected)
        self.assertIsNone(d.app)

    async def test_cross_app_clipboard_is_manual_only(self, _):
        device = fixture()
        panel = Desktop(Mock(), SimpleNamespace(modelbest=False))
        panel.device = device
        panel.visible = True
        device.execute = AsyncMock()
        for app in (CALCULATOR, BROWSER):
            device.app = app
            device.selected.add(app)
            panel.shown_id = 1
            panel.last_shown = device.latest.pixels
            with self.assertRaises(Protected):
                Step(device, None, 0, "model").command("press cmd+c")
            message = dict(op="manual", frame=1, command="press cmd+c")
            await panel.command(message)
            with self.assertRaises(Protected):
                await panel.command(dict(message, command="press cmd+v"))
        self.assertEqual(device.execute.await_count, 2)

    async def test_model_outputs_are_not_forwarded(self, _):
        out = Mock()
        panel = Desktop(out, SimpleNamespace(modelbest=False))
        panel.device = fixture()
        panel.log("proposal", action="private")
        panel.log("slot", full_text="private")
        panel.log("dispatch", verb="type", frame=12, text="private")
        self.assertNotIn("private", str(out.mock_calls))
        out.assert_called_once_with("action", verb="type", frame=12)


if __name__ == "__main__":
    unittest.main()
