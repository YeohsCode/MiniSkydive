"""Bounded, streamed actions with independently checkable desktop effects."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from ..actions.parser import LineActionParser
from ..types import ActionCommand, ScreenFrame
from .json_fields import unique_fields


STAGE_LIMIT = 4
STAGE_TTL = 12.0
STAGE_PROMPT = """
Only on GUARDED_STAGE turns: prefer one short stage of 2–4 dependent, reversible actions
when ALL targets are already visible in the same window. Stream one STAGE line per action.
Examples (use exact current app name, screenshot pixels and existing field values):
STAGE {"op":"fill","app":"Example","x":120,"y":140,"before":"Old title","text":"New title"}
STAGE {"op":"fill","app":"Example","x":120,"y":220,"before":"","text":"New subtitle"}
Or select visible list rows/tabs by exact accessible label, for example:
STAGE {"op":"select","app":"Example","x":50,"y":200,"before":"Overview"}
Each line depends on verified success of its predecessor. Fill replaces one whole field;
before must be its exact current value (empty string for a genuinely empty field).
Select changes selection only. Never batch secrets, document bodies, submissions, confirmations,
deletion, downloads, app switches, dialogs, unseen targets or operations needing new information.
Do not mix STAGE with normal commands, wait or done. End at the next observation boundary.
When this stage should finish the task, append VERIFY on its own line. This requests a final
visual review, never declares success. Otherwise omit VERIFY to continue with the next stage.
For non-stage work use one normal command. On a blocked stage inspect the new evidence and change
method; never replay successful work. Use done only in a separate response after checking the result.
"""
STAGE_REMINDER = "GUARDED_STAGE: stream compatible visible fields or selections as STAGE lines; otherwise one normal action."
SINGLE_REVIEW_REMINDER = (
    " If you expect this one GUI action to finish the entire goal, append VERIFY on its own line. "
    "VERIFY requests independent review of the next screenshot. It is not a command or a success claim. "
    "Omit it for intermediate actions, waits, overlays or replies. Never pair an input with done."
)
_REVIEWABLE_INPUTS = frozenset({
    "click", "click_ax", "double_click", "right_click", "drag", "scroll", "press", "hotkey",
    "type", "replace_text", "open_app", "open_url", "stroke", "circle", "ellipse", "mouse_up",
})


@dataclass(frozen=True)
class StageItem:
    app: str
    before: str
    command: ActionCommand

    @classmethod
    def parse(cls, line: str) -> StageItem | None:
        if not line.startswith("STAGE "):
            return None
        try:
            data = json.loads(line.removeprefix("STAGE "), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            return None
        if not isinstance(data, dict) or data.get("op") not in ("fill", "select"):
            return None
        fill = data["op"] == "fill"
        required = {"op", "app", "before", "x", "y"} | ({"text"} if fill else set())
        if data.keys() != required or any(type(data[key]) is not int or data[key] < 0 for key in ("x", "y")):
            return None
        if any(not isinstance(data[key], str) or "\x00" in data[key] for key in required - {"x", "y"}):
            return None
        if not data["app"].strip() or not (data["text"] if fill else data["before"]).strip():
            return None
        if fill and (data["before"] == data["text"] or any(ord(char) < 32 and char != "\n" for char in data["text"])):
            return None
        args = {key: data[key] for key in required - {"op", "app", "before"}}
        return cls(data["app"], data["before"], ActionCommand("replace_text" if fill else "click", args, line))


class StageParser(LineActionParser):
    """Do not let a malformed line silently join two unrelated sets of actions."""

    def __init__(self, *, allow_stages: bool = True, single_review: bool = False) -> None:
        super().__init__()
        self.allow_stages = allow_stages
        self.single_review = single_review
        self._reviewable = False
        self.staged = False
        self.ordinary = False
        self.rejected = False
        self.verify = False
        self.count = 0

    def _consume_line(self, line: str) -> list[ActionCommand]:
        line = line.strip()
        if not line or self.rejected:
            return []
        if (self.staged or self._reviewable) and line == "VERIFY" and not self.verify:
            self.verify = True
            return []
        if line.startswith("STAGE") and self.allow_stages and not self.verify:
            self.staged = True
            self.count += 1
            item = StageItem.parse(line)
            if not self.ordinary and self.count <= STAGE_LIMIT and item is not None:
                return [item.command]
        elif not self.staged and not self.verify and line != "VERIFY" and not line.startswith(("CANDIDATE:", "STAGE")):
            commands = super()._consume_line(line)
            self._reviewable = (
                self.single_review and not self.ordinary and len(commands) == 1
                and commands[0].verb in _REVIEWABLE_INPUTS
            )
            self.ordinary = True
            return commands
        self.rejected = True
        return [ActionCommand("invalid_stage", {}, "invalid_stage")]


@dataclass
class ActionStage:
    basis: ScreenFrame | None
    revision: int
    window: object
    deadline: float = field(init=False)
    frames: list[ScreenFrame] = field(default_factory=list)
    targets: set[tuple[int, int]] = field(default_factory=set)
    failure: str = ""
    source_seq: int = -1

    def current(self, revision: int) -> bool:
        return revision == self.revision and time.monotonic() < self.deadline

    def __post_init__(self) -> None:
        age = time.time() - self.basis.ts if self.basis else -1
        self.deadline = time.monotonic() + (STAGE_TTL - age if age >= 0 else 0)

    def check(self, item: StageItem, revision: int) -> str:
        if revision != self.revision:
            return "intent_changed"
        if self.window is None or self.basis is None or time.monotonic() >= self.deadline:
            return "stage_expired"
        if len(self.targets) >= STAGE_LIMIT:
            return "stage_limit"
        point = (item.command.args["x"], item.command.args["y"])
        if point in self.targets or point[0] >= self.basis.width or point[1] >= self.basis.height:
            return "invalid_stage_target"
        self.targets.add(point)
        return ""
