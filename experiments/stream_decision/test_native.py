"""Offline checks only. No display or application is launched by this suite."""

import asyncio
from pathlib import Path
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image
from skydive_native.display import Display
from skydive_native.engine import command, grammar
from skydive_native.session import Session
from skydive_native.windows import Input, PPT, Protected, Target, contains, place, key_events
from stream_decision.native_ppt import original


class Geometry(unittest.TestCase):
    def test_real_window_round_trip(self):
        original = (42, 41, 1920, 1080)
        side = (-1440, 1440, 1440, 900)
        dest = place(side, original)
        self.assertTrue(contains(side, dest))
        self.assertFalse(contains(side, original))
        self.assertFalse(contains(side, (-1441, 1570, 1, 2)))
        self.assertFalse(contains(side, (-100, 1570, 101, 2)))
        self.assertFalse(contains(side, (-100, 1570, 0, 2)))
        self.assertEqual(place(side, (-450, 900, 320, 420))[2:], (320, 420))

    def test_topology_change_blocks_work(self):
        d = Display()
        d.main = 1
        d.id = 22
        d.rect = (-1440, 1440, 1440, 900)
        d.base = {1: (0, 0, 2560, 1440)}
        with patch("skydive_native.display.Q") as q, patch("skydive_native.display.screens") as active:
            q.CGMainDisplayID.return_value = 1
            q.CGDisplayIsInMirrorSet.return_value = False
            active.side_effect = lambda: {**d.base, 22: d.rect}
            d.validate()
            q.CGDisplayIsInMirrorSet.return_value = True
            with self.assertRaises(RuntimeError):
                d.validate()
            q.CGDisplayIsInMirrorSet.return_value = False
            active.side_effect = lambda: {1: d.rect, 22: d.base[1]}
            with self.assertRaises(RuntimeError):
                d.validate()

    def test_foreground_or_changed_identity_is_rejected(self):
        app = Mock()
        app.isTerminated.return_value = False
        app.isActive.return_value = False
        app.bundleIdentifier.return_value = PPT
        app.processIdentifier.return_value = 77
        win = object()
        real = Obj(pid=77, number=14, bounds=(-1400, 1490, 900, 770))
        screen = Mock(rect=(-1440, 1440, 1440, 900))
        target = Target(PPT, app, object(), win, None, real)
        with (
            patch("skydive_native.windows.bounds", return_value=real.bounds),
            patch(
                "skydive_native.windows.attr",
                side_effect=lambda _, k: win if k == "AXFocusedWindow" else False,
            ),
            patch("skydive_native.windows.window_by_id", return_value=real) as lookup,
        ):
            target.verify(screen)
            app.isActive.return_value = True
            with self.assertRaises(Protected):
                target.verify(screen)
            app.isActive.return_value = False
            lookup.return_value = Obj(pid=88, number=14, bounds=real.bounds)
            with self.assertRaises(Protected):
                target.verify(screen)


class ScopedInput(unittest.TestCase):
    def test_no_general_input_path(self):
        folder = Path(__file__).resolve().parents[2] / "stream_runtime/skydive_native"
        for src in folder.glob("*.py"):
            for forbidden in (
                "CGEventPost(",
                "CGWarpMouse",
                "NSPasteboard",
                "pbcopy",
                "pbpaste",
                "activateWithOptions",
                "pyautogui",
                "CGEventCreateMouseEvent",
                "machine import guest",
            ):
                self.assertNotIn(forbidden, src.read_text())

    def test_private_copy_and_paste(self):
        io = Input()
        target = Obj(win=object(), root=object(), bundle=PPT)
        focus = object()
        values = {"AXFocusedUIElement": focus, "AXWindow": target.win, "AXSelectedText": "样稿"}
        with (
            patch("skydive_native.windows.attr", side_effect=lambda _, k: values.get(k)),
            patch("skydive_native.windows.X") as ax,
            patch("skydive_native.windows.Q") as q,
        ):
            ax.AXUIElementIsAttributeSettable.return_value = (0, True)
            ax.AXUIElementSetAttributeValue.return_value = 0
            io.dispatch(target, command("press cmd+c", PPT, True), Mock())
            self.assertEqual(io.clip, "样稿")
            self.assertEqual(Input().clip, "")
            io.dispatch(target, command("press cmd+v", PPT, True), Mock())
            ax.AXUIElementSetAttributeValue.assert_called_once_with(focus, "AXSelectedText", "样稿")
            q.CGEventPostToPid.assert_not_called()
            values["AXSubrole"] = "AXSecureTextField"
            for shortcut in ("press cmd+c", "press cmd+v"):
                with self.assertRaises(Protected):
                    io.dispatch(target, command(shortcut, PPT, True), Mock())

    def test_keyboard_pair_only_targets_selected_pid(self):
        with patch("skydive_native.windows.Q") as q:
            q.kCGEventSourceStatePrivate = -1
            q.kCGEventFlagMaskCommand = 1
            q.kCGEventFlagMaskShift = 2
            target = Obj(bundle=PPT, window=Obj(pid=99))
            check = Mock()
            Input().dispatch(target, command("press left", PPT), check)
            self.assertEqual([c.args[0] for c in q.CGEventPostToPid.call_args_list], [99, 99])
            q.CGEventPostToPid.reset_mock()
            with self.assertRaises(Protected):
                Input().dispatch(target, command("press left", PPT), Mock(side_effect=Protected()))
            q.CGEventPostToPid.assert_not_called()

    def test_model_cannot_send_clipboard_or_system_shortcuts(self):
        for key in ("cmd+c", "cmd+v", "cmd+x", "cmd+q", "cmd+space", "cmd+tab", "cmd+z"):
            with self.assertRaises(Protected):
                command("press " + key, PPT)
        with self.assertRaises(Protected):
            key_events("cmd+v", PPT)
        self.assertIsNone(command("open_app Terminal", PPT))
        self.assertNotIn(original(), grammar(PPT))
        self.assertNotIn("cmd+n", grammar("org.example.Other"))
        self.assertNotIn("cmd+n", grammar(PPT))
        with self.assertRaises(Protected):
            command("press cmd+n", PPT)

    def test_pointer_only_presses_verified_control(self):
        target = Obj(window=Obj(pid=19, bounds=(-1360, 1494, 1280, 800)), root=object(), win=object())
        io = Input()
        with patch("skydive_native.windows.X") as ax, patch("skydive_native.windows.attr") as get:
            hit = object()
            ax.AXUIElementCopyElementAtPosition.return_value = (0, hit)
            ax.AXUIElementGetPid.return_value = (0, 19)
            get.side_effect = lambda _, k: target.win if k == "AXWindow" else "AXButton"
            ax.AXUIElementPerformAction.return_value = 0
            ax.AXUIElementCopyActionNames.return_value = (0, ["AXPress"])
            click = command("click 500 500", PPT)
            io.dispatch(target, click, Mock())
            ax.AXUIElementPerformAction.assert_called_once_with(hit, "AXPress")
            self.assertEqual(io.point, (640, 400))
            ax.AXUIElementGetPid.return_value = (0, 27)
            with self.assertRaises(Protected):
                io.dispatch(target, click, Mock())
            ax.AXUIElementPerformAction.assert_called_once()


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session(Obj(keep_warm=False), Mock())
        self.channel = Mock(generation=0)
        self.channel.target.bundle = PPT
        self.channel.execute = AsyncMock()
        self.session.channel = self.channel

    async def test_no_command_retargeting_or_stale_replay(self):
        s = self.session
        cmd = dict(op="manual", bundle=PPT, frame=1, command="click 200 500")
        frame = Obj(callback_ns=1, pixels=Image.new("RGB", (5, 5)))
        s.shown = frame
        self.channel.current.return_value = frame
        with self.assertRaises(Protected):
            await s.handle(cmd)
        s.visible = True
        for change in (dict(frame=2), dict(bundle="com.apple.TextEdit")):
            with self.assertRaises(Protected):
                await s.handle(dict(cmd, **change))
        await s.handle(cmd)
        self.channel.execute.assert_awaited_once()
        await s.handle(dict(op="visible", show=False))
        self.assertIsNone(s.shown)

    async def test_interrupt_drops_generation_and_restores_same_window(self):
        s = self.session
        s.targets[PPT] = self.channel.target
        task = asyncio.create_task(asyncio.Event().wait())
        s.job = task
        await s.handle(dict(op="remove", bundle=PPT))
        self.assertTrue(task.cancelled())
        self.assertFalse(s.targets)
        self.assertIsNone(s.channel)
        self.assertGreater(self.channel.generation, 0)
        self.channel.target.restore.assert_called_once()


class WindowSwitch(unittest.IsolatedAsyncioTestCase):
    def test_button_must_enclose_point_and_belong_to_window(self):
        from skydive_native.windows import pressable

        leaf, button, win = object(), object(), object()
        target = Obj(win=win, window=Obj(pid=7))
        data = {(leaf, "AXWindow"): win, (leaf, "AXParent"): button, (button, "AXWindow"): win}
        with (
            patch("skydive_native.windows.X") as ax,
            patch("skydive_native.windows.attr", side_effect=lambda w, k: data.get((w, k))),
            patch("skydive_native.windows.bounds", return_value=(-500, 50, 120, 60)),
        ):
            ax.AXUIElementGetPid.return_value = (0, 7)
            ax.AXUIElementCopyActionNames.side_effect = lambda item, _: (
                0,
                ["AXPress"] if item == button else [],
            )
            self.assertEqual(pressable(leaf, target, (-480, 51)), button)
            self.assertIsNone(pressable(leaf, target, (-378, 51)))
            data[button, "AXWindow"] = object()
            with self.assertRaises(Protected):
                pressable(leaf, target, (-480, 51))

    def test_gallery_excludes_other_documents_and_modal_windows(self):
        root, win, overlay, tabs, tab = (object() for _ in range(5))
        target = Target(PPT, Mock(), root, win, None, None)
        data = {
            (root, "AXWindows"): [overlay, win],
            (root, "AXFocusedWindow"): win,
            (overlay, "AXSubrole"): "AXDialog",
            (win, "AXChildren"): [tabs],
            (tabs, "AXRole"): "AXTabGroup",
            (tabs, "AXChildren"): [tab],
            (tab, "AXTitle"): "New",
            (tab, "AXValue"): True,
        }
        with (
            patch("skydive_native.windows.attr", side_effect=lambda w, k: data.get((w, k))),
            patch(
                "skydive_native.windows.bounds",
                side_effect=lambda w: (0, 0, 800, 500) if w == win else (5, 5, 80, 20),
            ),
        ):
            self.assertTrue(target.is_gallery())
            for field in ("AXModal", "AXDocument", "AXSheets"):
                data[overlay, field] = True
                self.assertFalse(target.is_gallery())
                del data[overlay, field]
            data[overlay, "AXSubrole"] = "AXStandardWindow"
            self.assertFalse(target.is_gallery())

    def test_browser_sources(self):
        from stream_decision.native_browser import permitted

        self.assertTrue(permitted("https://commons.wikimedia.org/wiki/Main_Page"))
        for url in (
            "http://commons.wikimedia.org/",
            "https://commons.wikimedia.org.other.com/",
            "https://a@commons.wikimedia.org",
            "https://localhost/",
            "file:///tmp/a",
            "https://unsplash.com:444/",
        ):
            self.assertFalse(permitted(url))

    async def test_unconfirmed_type_blocks_claim_and_replay(self):
        from skydive_native.engine import Steps

        video = Mock()
        frame = Obj(frame=9, callback_ns=200, pixels=Image.new("RGB", (80, 60)))
        video.current.return_value = frame
        video.parse.side_effect = lambda line: command(line, PPT)
        steps = Steps(video, None)
        steps.unchanged = frame.pixels.copy()
        steps.attempts['type "value"'] = 1
        for line in ('type "value"', "done"):
            _, stop = await steps(line, frame)
            self.assertEqual(stop, "unverified")
        video.execute.assert_not_called()
        frame.pixels = Image.new("RGB", (80, 60), "blue")
        _, stop = await steps("done", frame)
        self.assertEqual(stop, "claimed")

    async def test_other_window_cannot_receive_gallery_grant(self):
        app = Mock()
        app.isActive.return_value = False
        app.isTerminated.return_value = False
        root, new = object(), object()
        target = Target(PPT, app, root, object(), None, Obj(pid=7))
        data = {
            (root, "AXFocusedWindow"): new,
            (root, "AXWindows"): [new],
            (new, "AXDocument"): "file:///unrelated.pptx",
        }
        with (
            patch("skydive_native.windows.attr", side_effect=lambda obj, k: data.get((obj, k))),
            patch("skydive_native.windows.bounds", return_value=(0, 0, 300, 400)),
            patch("skydive_native.windows.set_rect") as move,
        ):
            with self.assertRaises(Protected):
                await target.follow_blank(Mock())
            move.assert_not_called()

    async def test_only_selected_stream_reaches_model(self):
        from dataclasses import make_dataclass
        from stream_decision.native_browser import TwoWindows

        Frame = make_dataclass("Frame", ["window", "callback_ns", "frame", "pts_ms"])
        c = TwoWindows(Mock(), Obj(window=Obj(number=11)), Obj(number=21))
        c.observer = Mock()
        c.publish(Frame(21, c.origin + 1, 7, 0))
        self.assertIsNone(c.latest)
        c.publish(Frame(11, c.origin + 1000000, 9, 0))
        with patch("stream_decision.native_browser.time.monotonic_ns", return_value=c.origin + 2000000):
            c.select(True)
        c.publish(Frame(21, c.origin + 500000, 1, 0))
        self.assertIsNone(c.latest)
        self.assertEqual(c.stale_callbacks, 1)
        c.publish(Frame(11, c.origin + 2000000, 10, 0))
        c.publish(Frame(21, c.origin + 3000000, 1, 0))
        self.assertEqual(c.latest.window, 21)
        self.assertEqual(
            [(a.args[0].frame, a.args[0].pts_ms) for a in c.observer.feed.call_args_list], [(1, 1), (2, 3)]
        )

    async def test_work_area_does_not_take_over_powerpoint_startup(self):
        with (
            patch("skydive_native.windows.focused", return_value=(Mock(), object(), object())),
            patch("skydive_native.windows.attr", return_value=None),
            patch("skydive_native.windows.set_rect") as move,
        ):
            with self.assertRaises(Protected):
                await Target.join(PPT, Mock())
            move.assert_not_called()

    def test_sheet_without_axsheets_blocks_input(self):
        from skydive_native.windows import blocked_dialog

        win, sheet = object(), object()
        data = {(win, "AXChildren"): [sheet], (sheet, "AXRole"): "AXSheet"}
        with patch("skydive_native.windows.attr", side_effect=lambda obj, k: data.get((obj, k))):
            self.assertTrue(blocked_dialog(win))
            data[sheet, "AXRole"] = "AXGroup"
            self.assertFalse(blocked_dialog(win))

    def test_new_slide_shortcut_scoped_to_powerpoint(self):
        self.assertIn("cmd+shift+n", grammar(PPT))
        self.assertEqual(command("press cmd+shift+n", PPT).args["keys"][-1], "n")
        for chord, bundle in (("cmd+shift+n", "org.example.Other"), ("cmd+shift+s", PPT), ("cmd+f", PPT)):
            with self.assertRaises(Protected):
                command("press " + chord, bundle)

    async def test_repeated_pending_navigation_not_a_success(self):
        from stream_decision.native_browser import Browser

        b = Browser(Mock(), None)
        b.verify = Mock()
        b.process = Mock()
        b.process.stdin.drain = AsyncMock()
        b.process.stdout.readline = AsyncMock(side_effect=[b"failed\n", b"loaded\n", b""])
        url = "https://commons.wikimedia.org/wiki/Main_Page"
        self.assertEqual(await b.navigate(url), "failed")
        self.assertEqual(await b.navigate(url), "loaded")
        self.assertEqual(await b.navigate(url), "unchanged")
        self.assertEqual(b.process.stdin.write.call_count, 2)
        with self.assertRaises(Protected):
            await b.navigate("https://en.wikipedia.org/wiki/Photograph")

    def test_empty_fixture_is_read_only_and_bound_to_runs(self):
        from stream_decision.native_ppt import Stop, check_empty, belongs
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "already here.pptx"
            with self.assertRaises(Stop):
                check_empty(filename)
            self.assertFalse(filename.exists())
            filename.write_bytes(b"unrelated")
            with self.assertRaises(Stop):
                check_empty(filename)
            self.assertEqual(filename.read_bytes(), b"unrelated")
            with patch("stream_decision.native_ppt.attr", return_value=filename.as_uri()):
                self.assertTrue(belongs(object(), filename))
                self.assertFalse(belongs(object(), filename.with_name("other.pptx")))
            with patch(
                "stream_decision.native_ppt.attr", return_value="https://example.org/already%20here.pptx"
            ):
                self.assertFalse(belongs(object(), filename))

    async def test_navigation_not_sent_to_another_origin(self):
        from stream_decision.native_browser import Browser

        b = Browser(Mock(), None)
        b.verify = Mock()
        b.process = Mock()
        with self.assertRaises(Protected):
            await b.navigate("https://evil.example.net/images.pexels.com")
        b.process.stdin.write.assert_not_called()
