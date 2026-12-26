"""Identify the upstream JPEG's video source. Never modify the outgoing request."""

from collections import OrderedDict, deque
from threading import Lock

from skydive_agent.agent.runtime import SkyDiveRuntime

POINTER = {"click", "double_click", "right_click", "move", "scroll", "drag"}


class Attachments:
    """Cache only a bounded set of provider views and exact matches."""

    def __init__(self):
        self.lock = Lock()
        self.by_url = OrderedDict()
        self.recent = deque(maxlen=4)
        self.pointer = None

    def _remember(self, url, view, origin):
        self.by_url[url] = view, origin
        self.by_url.move_to_end(url)
        if len(self.by_url) > 50:
            self.by_url.popitem(last=False)

    def offered(self, frame, view):
        with self.lock:
            self._remember(frame.data_url(), view, "provider")
            self.recent.append((frame, view))

    def action(self, result):
        with self.lock:
            self.pointer = result if result.command.verb in POINTER else None
            self.recent.clear()

    def match(self, url):
        with self.lock:
            known = self.by_url.get(url)
            if known is not None and known[1] == "provider":
                return known
            pointer, recent = self.pointer, list(reversed(self.recent))
        if pointer is not None:
            # Use exactly the same upstream transformation, with the position
            # already chosen by the main model. No approximate pixel matching.
            for frame, view in recent:
                marked, point = SkyDiveRuntime._annotate_pointer_marker(frame, [pointer], coord_space="pixel")
                if point is not None and marked is not None and marked.data_url() == url:
                    with self.lock:
                        self._remember(url, view, "marker")
                    return view, "marker"
        # The same point on an unchanged UI can produce the same marked
        # JPEG after another action. Prefer a byte-exact post-action source
        # over an old URL hit. A different view never refreshes an old hit.
        return known or (None, "unmatched")
