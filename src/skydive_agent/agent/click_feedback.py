"""Keep evidence about repeated clicks local to one goal and one user intent."""
from __future__ import annotations

from dataclasses import dataclass

from ..types import ActionResult, ScreenFrame

_POINTERS = {"click", "double_click", "right_click"}
# These failures are returned before AXPress. Other errors cannot rule out a
# partially delivered action, including an unconfirmed AXPress.
_UNSENT = {"ax_control_not_found", "ax_control_ambiguous", "ax_scan_incomplete", "ax_target_changed"}


@dataclass
class ClickFeedback:
    revision: int = -1
    count: int = 0
    reason: str = ""
    _previous: tuple | None = None
    _after: ScreenFrame | None = None

    def record(
        self, results: list[ActionResult], before: ScreenFrame | None, after: ScreenFrame | None,
        revision: int,
    ) -> None:
        previous, last, count = self._previous, self._after, self.count
        self._previous = self._after = None
        self.count, self.reason, self.revision = 0, "", revision
        if len(results) != 1 or results[0].simulated:
            return
        result = results[0]
        command = result.command
        reason = (result.error or "").split(":", 1)[0]
        if command.verb == "click_ax" and not result.ok and reason in _UNSENT:
            signature = revision, reason, command.args["text"].strip().casefold()
            self.reason = "control_not_pressed"
        elif command.verb in _POINTERS and result.ok and before is not None and after is not None:
            if (after.ts <= before.ts or after.seq <= before.seq or not before.jpeg_bytes
                    or before.jpeg_bytes != after.jpeg_bytes):
                return
            signature = revision, command.verb, dict(command.args)
            self.reason = "unchanged_click"
            # Two identical before/after pairs on different screens do not form
            # a run. Read the capture before any pointer annotation is drawn.
            if last is None or last.jpeg_bytes != before.jpeg_bytes:
                previous = None
            self._after = after
        else:
            return
        self._previous = signature
        self.count = count + 1 if signature == previous else 1

    def note(self, revision: int) -> str:
        if self.count < 2 or self.revision != revision:
            return ""
        if self.reason == "control_not_pressed":
            return (
                f"The last {self.count} lookups of the same control failed before a press was sent. "
                "Use current evidence to identify an available control or a different method."
            )
        return (
            f"The last {self.count} identical clicks each had matching before and after images. "
            "The effect is unknown. Inspect the current screen and user intent before repeating. "
            "Use a different method if progress is missing."
        )
