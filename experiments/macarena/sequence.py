"""Bounded in-field editing on the pinned runtime's existing line queue (arm E)."""

from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.agent.runtime import _FAST_OUTPUT

(NAVIGATION,) = [
    line for line in SHARED_SYSTEM_PROMPT.splitlines() if "1-action-per-step" in line
]
EDIT = """   - Desktop GUI: use one command for navigation, opening menus, submitting, or any action whose result must be observed. For a predictable edit in an already visible text field, stream up to THREE lines immediately in one response. Start with a click in the field, hotkey cmd+a in a focused text field, or type. Only follow with type or hotkey cmd+a then type in that same field. No second click, Enter, submit, or done in an edit sequence. Further lines are cancelled on screen changes or timeout. Check the next screenshot before continuing. Only emit done in a later response after verifying success."""
FAST = _FAST_OUTPUT.replace(
    "Emit exactly one GUI command",
    "Emit one GUI command or stream a predictable same-field edit of up to three commands",
)


def edit_prompt(system, parts):
    if system.count(NAVIGATION) != 1:
        raise ValueError("Pinned navigation policy changed")
    # Rewrite only the runtime-generated suffix of user prompts, never a
    # substring in the task, a model answer, or image contents.
    current_user = False
    result = []
    for part in parts:
        value = part.get("text", "")
        if value in ("\n[user]\n", "\n[assistant]\n"):
            current_user = value == "\n[user]\n"
        elif current_user and value.endswith(_FAST_OUTPUT):
            part = dict(part, text=value.removesuffix(_FAST_OUTPUT) + FAST)
        result.append(part)
    return system.replace(NAVIGATION, EDIT), result


def action_kind(cmd):
    if cmd.verb == "hotkey" and [k.lower() for k in cmd.args["keys"]] == ["cmd", "a"]:
        return "select"
    if cmd.verb == "click" and cmd.args.get("button", "left") == "left":
        return "focus"
    if cmd.verb == "type":
        return "text"
    return "other"


ALLOWED = {
    ("focus", "select"),
    ("focus", "text"),
    ("select", "text"),
    ("focus", "select", "text"),
}


class EditGuard:
    """One per episode. Recheck the live stream before each queued continuation."""

    def __init__(self):
        self.request = None

    def admit(self, request, cmd, current, now, changed):
        if self.request != request:
            self.request = request
            self.start = now
            self.frame = current
            self.path = (action_kind(cmd),)
            self.reason = None
            return None
        if self.reason:
            return self.reason
        self.path += (action_kind(cmd),)
        if self.path not in ALLOWED:
            self.reason = "not_same_field_edit"
        elif now - self.start > 2_500_000_000:
            self.reason = "expired"
        elif (
            current.frame <= self.frame.frame or now - current.callback_ns > 500_000_000
        ):
            self.reason = "stale"
        elif changed(self.frame.pixels, current.pixels) >= 0.02:
            self.reason = "screen_changed"
        return self.reason
