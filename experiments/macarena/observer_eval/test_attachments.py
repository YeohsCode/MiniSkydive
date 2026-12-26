"""Attachment provenance checks. No desktop scores."""

import io
import unittest

from attachments import Attachments
from PIL import Image

from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.types import ActionResult, ScreenFrame


def screen(color):
    buf = io.BytesIO()
    Image.new("RGB", (128, 80), color).save(buf, "JPEG", quality=75)
    return ScreenFrame(buf.getvalue(), 128, 80)


def mark(frame, action):
    marked, _ = SkyDiveRuntime._annotate_pointer_marker(frame, [action], coord_space="pixel")
    return marked.data_url()


class SourceTests(unittest.TestCase):
    def test_repeated_marked_jpeg_needs_an_exact_new_source(self):
        sources = Attachments()
        frame = screen("gray")
        pointer = ActionResult(parse_action_line("click 40 37"))
        url = mark(frame, pointer)
        sources.action(pointer)
        sources.offered(frame, 1)
        self.assertEqual(sources.match(url), (1, "marker"))
        sources.action(pointer)
        sources.offered(screen("orange"), 2)
        self.assertEqual(sources.match(url), (1, "marker"))
        sources.offered(frame, 3)
        self.assertEqual(sources.match(url), (3, "marker"))

    def test_reconstruct_only_exact_upstream_attachment(self):
        sources = Attachments()
        action = ActionResult(parse_action_line("click 41 42"))
        sources.action(action)
        frame = screen("red")
        sources.offered(frame, 10)
        sources.offered(screen("blue"), 11)
        url = mark(frame, action)
        self.assertNotEqual(url, frame.data_url())
        self.assertEqual(sources.match(frame.data_url()), (10, "provider"))
        self.assertEqual(sources.match(url), (10, "marker"))
        self.assertEqual(sources.match(url), (10, "marker"))
        other = ActionResult(parse_action_line("click 42 42"))
        self.assertEqual(sources.match(mark(frame, other)), (None, "unmatched"))
        self.assertEqual(sources.match(mark(screen("green"), action)), (None, "unmatched"))

    def test_never_guess_from_last_command_or_next_view(self):
        sources = Attachments()
        frame = screen("red")
        sources.offered(frame, 1)
        result = ActionResult(parse_action_line("click 40 40"), ok=False)
        sources.action(result)
        self.assertEqual(sources.match(mark(frame, result)), (None, "unmatched"))
        sources.offered(frame, 2)
        self.assertEqual(sources.match(mark(frame, result)), (2, "marker"))
        sources.action(ActionResult(parse_action_line("press ENTER")))
        sources.offered(screen("green"), 3)
        self.assertEqual(sources.match(mark(screen("green"), result)), (None, "unmatched"))


if __name__ == "__main__":
    unittest.main()
