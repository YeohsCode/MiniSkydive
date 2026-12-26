"""Additional apps are selected by the panel and resolved inside one guest."""

import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from skydive_desk.applications import Instance, installed, launch_code, valid_bundle
from skydive_desk.decision import Step
from skydive_desk.device import Device, action_code
from stream_decision.controls import Protected, parse


APP = "org.example.Example-App"
PATH = "/Applications/Sample.app"


def focus(**changes):
    status = dict(bundle=APP, modal=False)
    process = dict(regular=True, window=True, path=PATH, pid=123)
    for key, value in changes.items():
        (process if key in process else status)[key] = value
    return json.dumps(status) + "\n" + json.dumps(process)


class ApplicationTests(unittest.TestCase):
    def test_identifier_not_a_path_command_or_system_component(self):
        self.assertTrue(valid_bundle(APP))
        compile(launch_code(APP), "<guest>", "exec")
        for invalid in (
            "",
            None,
            "new",
            ".app",
            "com..Example",
            "app.id\n",
            "/Applications/A.app",
            "bad.id');print('text",
            "org." + "a" * 252,
            "com.apple.TeRminal",
            "com.apple.Automator",
            "com.apple.Shortcuts",
            "com.apple.systempreferences",
            "com.apple.Passwords",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                launch_code(invalid)

    def test_resolves_only_one_visible_installed_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            def add(path, **extra):
                info = dict(CFBundleIdentifier=APP, CFBundlePackageType="APPL")
                info.update(extra)
                contents = root / path / "Contents"
                contents.mkdir(parents=True)
                (contents / "Info.plist").write_bytes(plistlib.dumps(info))

            add("Tool.app", LSUIElement=True)
            add("Agent.app", LSBackgroundOnly=True)
            add("Incomplete.app", CFBundlePackageType="BNDL")
            add("Utilities/Nested.app")
            add("Other.app", CFBundleIdentifier="org.example.Other")
            (root / "Alias.app").symlink_to(root / "Utilities/Nested.app")
            self.assertIsNone(installed(APP, [root]))
            add("App One.app")
            self.assertEqual(installed(APP, [root]), str(root / "App One.app"))
            add("Second.app")
            self.assertIsNone(installed(APP, [root]))

    def test_must_bind_to_a_regular_foreground_window(self):
        self.assertEqual(Instance.from_focus(APP, PATH, focus()), Instance(APP, PATH, 123))
        for change in (
            dict(bundle="org.example.Other"),
            dict(path="/Applications/Else.app"),
            dict(modal=True),
            dict(regular=False),
            dict(window=False),
            dict(error="unavailable"),
        ):
            self.assertIsNone(Instance.from_focus(APP, PATH, focus(**change)))
        for bad in ("./Sample.app", "/tmp/Another.app", "/Applications/../Other.app", "/Applications/X"):
            with self.assertRaises(ValueError):
                Instance(APP, bad, 123)
        with self.assertRaises(ValueError):
            Instance(APP, PATH, True)

    def test_only_pinned_instance_can_receive_navigation(self):
        instance = Instance(APP, PATH, 123)
        cmd = parse("click 750 333", dict(app="Generic", id="workspace"))
        for other in (None, Instance("org.example.Other", PATH, 123)):
            with self.assertRaises(ValueError):
                action_code(cmd, APP, instance=other)
        code = action_code(cmd, APP, instance=instance)
        compile(code, "<guest>", "exec")
        for match in (APP, PATH, "processIdentifier() != 123", "AXSystemDialog", "AXUIElementGetPid"):
            self.assertLess(code.index(match), code.index("pyautogui.click"))
        for line in ('type "test"', "press cmd+v", "hotkey cmd+s"):
            command = parse(line, dict(app="TextEdit", id="workspace"))
            with self.assertRaises(ValueError):
                action_code(command, APP, instance=instance)

    def test_model_cannot_import_an_app_or_get_editor_actions(self):
        d = Device(Mock(), 55, 88, Mock())
        d.app = APP
        step = Step(d, None, 0, "Example")
        self.assertIsNone(step.command("open_app TextEdit"))
        self.assertIsNone(step.command("add com.apple.Safari"))
        for command in (
            "press cmd+c",
            "press cmd+v",
            "press cmd+s",
            'type "example"',
            "open_url https://example.org",
        ):
            with self.assertRaises(Protected):
                step.command(command)
        self.assertIsNotNone(step.command("press tab"))


class JoiningTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_workspace_binding_revoked_on_failed_hide(self):
        d = Device(Mock(), 55, 88, Mock())
        d.call = AsyncMock(side_effect=[json.dumps(PATH), focus(), RuntimeError("hide failed")])
        d.after = AsyncMock()
        d.check = Mock()
        await d.launch(APP)
        d.check.assert_called_once_with(d.generation)
        self.assertEqual(d.instances[APP], Instance(APP, PATH, 123))
        self.assertEqual(d.app, APP)
        self.assertEqual(Device(Mock(), 56, 89, Mock()).instances, {})
        with self.assertRaises(RuntimeError):
            await d.remove(APP)
        self.assertIsNone(d.app)
        self.assertNotIn(APP, d.instances)
        self.assertNotIn(APP, d.selected)
        self.assertIn("processIdentifier() == 123", d.call.await_args.args[0])

    async def test_stale_switch_cannot_grant_input(self):
        d = Device(Mock(), 55, 88, Mock())
        d.call = AsyncMock(side_effect=[json.dumps(PATH), focus()])
        d.after = AsyncMock()
        d.check = Mock(side_effect=RuntimeError("interrupted"))
        with self.assertRaises(RuntimeError):
            await d.launch(APP)
        self.assertIsNone(d.app)
        self.assertFalse(d.selected or d.instances)

    async def test_missing_or_unauthorized_app_receives_no_grant(self):
        d = Device(Mock(), 55, 88, Mock())
        d.call = AsyncMock(return_value="null")
        with self.assertRaises(ValueError):
            await d.launch(APP, "ZGF0YQ==")
        d.call.assert_not_called()
        with self.assertRaisesRegex(ValueError, "未找到"):
            await d.launch(APP)
        self.assertIsNone(d.app)
        self.assertFalse(d.selected or d.instances)


if __name__ == "__main__":
    unittest.main()
