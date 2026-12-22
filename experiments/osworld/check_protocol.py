"""Protocol checks only. No claim about model behavior or benchmark performance."""

import unittest

from bridge import changed, proposal
from PIL import Image

from skydive_agent.actions.parser import LineActionParser
from skydive_agent.types import ScreenFrame


class ProtocolTests(unittest.TestCase):
    def translate(self, line):
        parser = LineActionParser()
        (cmd,) = parser.feed(line + "\n")
        return proposal(cmd, ScreenFrame(b"", 1280, 720))

    def test_geometry(self):
        self.assertEqual(self.translate("click 1279 719"), "CLICK 1000 1000")
        self.assertEqual(self.translate("click 0 0 right"), "RIGHT_CLICK 0 0")
        self.assertEqual(self.translate("drag 0 0 640 360"), "DRAG 0 0 500 501")
        with self.assertRaises(ValueError):
            self.translate("click 1280 720")

    def test_keys(self):
        self.assertEqual(self.translate('type "One two"'), "TYPE One two")
        self.assertEqual(self.translate("hotkey CMD+A"), "HOTKEY ctrl+a")
        self.assertEqual(self.translate("press return"), "PRESS enter")
        self.assertEqual(self.translate("scroll 10 20 0 -300"), "SCROLL UP")
        with self.assertRaises(ValueError):
            self.translate("scroll 10 20 120 0")

    def test_space(self):
        self.assertEqual(self.translate("press SPACE"), "TYPE  ")
        with self.assertRaises(ValueError):
            self.translate("hotkey ctrl+space")

    def test_delta(self):
        a = Image.new("L", (100, 100), 0)
        b = a.copy()
        b.paste(24, (0, 0, 100, 100))
        self.assertEqual(changed(a, b), 0)
        b.paste(25, (0, 0, 10, 20))
        self.assertAlmostEqual(changed(a, b), 0.02)


if __name__ == "__main__":
    unittest.main()
