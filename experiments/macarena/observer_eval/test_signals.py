"""Timing arithmetic and pixel checks only. No task scores."""

import unittest
from types import SimpleNamespace

from PIL import Image, ImageChops
from signals import Change, ChangeGate

MS = 1_000_000


def view(i, level, *, window=1):
    return SimpleNamespace(
        frame=i,
        window=window,
        callback_ns=i * MS,
        pixels=Image.new("L", (160, 160), level),
    )


def delta(a, b):
    return sum(ImageChops.difference(a, b).histogram()[25:]) / (a.width * a.height)


class TestSignals(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.gate = ChangeGate(delta, lambda *a, **kw: self.log.append((a, kw)))
        self.keys = SimpleNamespace(verb="hotkey")
        self.click = SimpleNamespace(verb="click", args={"x": 30, "y": 30})
        self.basis = view(100, 0)
        self.gate.begin(1, self.basis, 101 * MS, True)

    def offer(self, source=100, current=100):
        self.gate.receive(
            Change(view(300, source), 700 * MS, 20), view(690, current), 700 * MS
        )

    def test_late_decision_rechecks_changed_view(self):
        self.offer()
        self.assertTrue(self.gate.veto(self.keys, view(7100, 100), 7101 * MS))
        self.assertFalse(self.gate.veto(self.keys, view(7102, 0), 7103 * MS))
        self.assertFalse(
            self.gate.veto(self.keys, view(7200, 100, window=2), 7202 * MS)
        )
        self.assertFalse(self.gate.veto(self.keys, view(7201, 100), 8201 * MS))
        self.gate.reset()
        self.assertFalse(self.gate.veto(self.keys, view(8300, 100), 8301 * MS))

    def test_new_pixels_after_old_source_do_not_count(self):
        self.offer(0, 100)
        self.assertFalse(self.gate.veto(self.keys, view(800, 100), 802 * MS))
        self.assertIsNone(self.gate.begin(2, view(800, 100), 802 * MS, True))

    def test_stale_arrival_and_prior_images_do_not_count(self):
        for stamp in (95, 300):
            self.gate.receive(
                Change(view(stamp, 100), 3000 * MS, 20), view(2990, 100), 3000 * MS
            )
        self.assertFalse(self.gate.veto(self.keys, view(3100, 100), 3101 * MS))
        self.assertIsNone(self.gate.begin(2, view(3100, 100), 3101 * MS, True))

    def test_hint_and_consume_only_on_next_request(self):
        self.offer()
        self.assertTrue(self.gate.begin(2, view(800, 100), 805 * MS, True))
        self.assertFalse(self.gate.veto(self.keys, view(900, 100), 910 * MS))
        self.assertIsNone(self.gate.begin(3, view(910, 100), 915 * MS, True))

    def test_pointer_needs_source_and_current_in_target(self):
        outside = view(300, 0)
        outside.pixels.paste(100, (80, 80, 159, 159))
        self.gate.receive(Change(outside, 700 * MS, 20), view(695, 100), 700 * MS)
        self.assertFalse(self.gate.veto(self.click, view(800, 100), 805 * MS))
        self.assertTrue(self.gate.veto(self.keys, view(800, 100), 805 * MS))
        self.gate.receive(
            Change(view(900, 100), 970 * MS, 21), view(960, 100), 970 * MS
        )
        self.assertTrue(self.gate.veto(self.click, view(1000, 100), 1001 * MS))
        self.assertFalse(
            self.gate.veto(SimpleNamespace(verb="done"), view(1000, 100), 1001 * MS)
        )


if __name__ == "__main__":
    unittest.main()
