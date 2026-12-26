"""No event posting or VM. Execute the same preflight with inert native interfaces."""

import asyncio
import io
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from bench import GuestInput, goal
from environment import InputDenied
from guest_guard import guarded


def evaluate(app="TextEdit", bundle="com.apple.TextEdit", owner="TextEdit",
             fixture=None, changed=False, unavailable=False, required_bundle=None):
    front = NS(processIdentifier=lambda: 912, bundleIdentifier=lambda: bundle,
               localizedName=lambda: app, isActive=lambda: True)
    calls = [front, NS(processIdentifier=lambda: 913) if changed else front]
    workspace = NS(frontmostApplication=lambda: calls.pop(0))
    apis = dict(
        AppKit=NS(NSWorkspace=NS(sharedWorkspace=lambda: workspace)),
        ApplicationServices=NS(AXUIElementCreateApplication=lambda pid: None),
        Quartz=NS(CGWindowListCopyWindowInfo=lambda *a: None if unavailable else [{"kCGWindowOwnerName": owner}],
                  kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0),
    )
    effect = Mock()
    stream = io.StringIO()
    code = guarded("if True:\n    effect()", fixture, required_bundle=required_bundle)
    with patch.dict(sys.modules, apis), redirect_stdout(stream):
        exec(code, {"effect": effect})
    return stream.getvalue(), effect.call_count


class GuestGuardTests(unittest.TestCase):
    def test_narrower_constraint_cannot_override_preflight(self):
        self.assertEqual(evaluate(required_bundle="com.apple.TextEdit")[1], 1)
        text, posted = evaluate(app="Finder", bundle="com.apple.finder",
                                required_bundle="com.apple.TextEdit")
        self.assertEqual(posted, 0)
        self.assertIn("blocked:unexpected_foreground", text)
        self.assertEqual(evaluate(owner="SecurityAgent", required_bundle="com.apple.TextEdit")[1], 0)

    def test_system_or_unknown_never_posts(self):
        self.assertEqual(evaluate()[1], 1)
        for bundle in ("com.apple.UserNotificationCenter", "com.apple.SecurityAgent",
                       "com.apple.systempreferences", "com.apple.Terminal", "spoof", None):
            with self.subTest(bundle=bundle):
                self.assertEqual(evaluate(bundle=bundle)[1], 0)
        for owner in ("SecurityAgent", "UserNotificationCenter", "CoreServicesUIAgent"):
            self.assertEqual(evaluate(owner=owner)[1], 0)
        self.assertEqual(evaluate(unavailable=True)[1], 0)
        self.assertEqual(evaluate(changed=True)[1], 0)

    def test_reminder_needs_the_exact_controller_pid(self):
        self.assertEqual(evaluate("osascript", None, fixture=912)[1], 1)
        self.assertEqual(evaluate("osascript", None, fixture=911)[1], 0)
        self.assertEqual(evaluate("osascript", None, fixture=None)[1], 0)
        self.assertEqual(evaluate("other", None, fixture=912)[1], 0)
        with self.assertRaises(ValueError):
            guarded("pass", "912")

    def test_denial_latches_and_does_not_submit_a_retry(self):
        controller = Mock()
        controller.execute_python_command.return_value = dict(output=evaluate(owner="SecurityAgent")[0])
        events = []
        guest = GuestInput(NS(controller=controller), lambda name, **kw: events.append((name, kw)))
        for _ in range(2):
            with self.assertRaises(InputDenied):
                guest.step("pass", 0)
        self.assertEqual(controller.execute_python_command.call_count, 1)
        self.assertEqual(events[-1], ("protected_input", dict(reason="system_window")))


class GuestStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_input_denial_stops_a_running_goal(self):
        flag = asyncio.Event()
        stops = []

        async def submit(text, wait):
            flag.set()
            await asyncio.Future()

        async def stop(reason):
            stops.append(reason)

        video = NS(log=Mock(), safety_stop=flag)
        runtime = NS(submit_text=submit, stop_current=stop)
        outcome = await asyncio.wait_for(goal(runtime, None, dict(instruction="Check"), video), 3)
        self.assertEqual((outcome, stops), ("protected_input", ["protected_input"]))
