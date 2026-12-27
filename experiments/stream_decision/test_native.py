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
        self.assertIn("cmd+n", grammar(PPT))

    def test_pointer_only_presses_verified_control(self):
        target = Obj(window=Obj(pid=19, bounds=(-1360, 1494, 1280, 800)), root=object(), win=object())
        io = Input()
        with patch("skydive_native.windows.X") as ax, patch("skydive_native.windows.attr") as get:
            hit = object()
            ax.AXUIElementCopyElementAtPosition.return_value = (0, hit)
            ax.AXUIElementGetPid.return_value = (0, 19)
            get.side_effect = lambda _, k: target.win if k == "AXWindow" else "AXButton"
            ax.AXUIElementPerformAction.return_value = 0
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
