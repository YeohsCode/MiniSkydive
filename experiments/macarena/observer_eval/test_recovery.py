"""Inert foreground identity checks, no AppKit or desktop access."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from recovery_probe import identity, restore


def app(pid=101, when=844.570, terminated=False):
    return SimpleNamespace(
        launchDate=lambda: SimpleNamespace(timeIntervalSince1970=lambda: when),
        localizedName=lambda: "Test editor", bundleIdentifier=lambda: "example.app",
        processIdentifier=lambda: pid, isTerminated=lambda: terminated,
    )


class ForegroundCheck(unittest.TestCase):
    def test_requires_same_process_and_explicit_name(self):
        target = identity(app())
        switch = Mock(return_value=True)
        for running in ([app(102)], [app(when=900)], [app(), app()], []):
            self.assertEqual(restore(target, "Test editor", lambda: True, running, switch)["status"],
                             "target_changed")
        for name in ("Test", "Test editor Special", "example.app", "", "Test-editor"):
            self.assertEqual(restore(target, name, lambda: True, [app()], switch),
                             dict(status="unknown_name", available="Test editor"))
        self.assertEqual(restore(target, "Test editor", lambda: False, [app()], switch)["status"],
                         "focus_changed")
        switch.assert_not_called()
        with self.assertRaises(ValueError):
            identity(app(terminated=True))
        with self.assertRaises(ValueError):
            identity(app(0))
        one = app()
        self.assertEqual(restore(target, "TEST EDITOR.app", lambda: True, [one], switch)["status"], "requested")
        switch.assert_called_once_with(one)

    def test_activation_return_is_not_visual_proof(self):
        self.assertEqual(restore(identity(app()), "Test editor", lambda: True, [app()], lambda _: False),
                         {"status": "not_activated"})
