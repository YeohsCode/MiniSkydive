"""An edit binds the replacement to text the model actually saw in the stream."""

from dataclasses import dataclass
import json
import re

from stream_decision.engine import literal


# Only the response language is fixed. Text, scope, order, coordinates and
# completion remain model decisions. Parsing and live preconditions still apply.
EDITOR_ACTIONS = r"""
root ::= edit | point | scroll | key | wait | "done" | "escalate"
edit ::= "edit_text " ("field" | "selection") " " ("draft" | "save") " " string " " string
string ::= "\"" char* "\""
char ::= [^"\\\x00-\x1f] | "\\" (["\\/nrt] | "u" [0-9a-fA-F]{4})
point ::= ("click" | "double_click") " " xy
xy ::= coord " " coord
coord ::= "0" | [1-9] [0-9]{0,2} | "1000"
scroll ::= "scroll " xy " " signed " " signed
signed ::= "-"? [0-9]{1,4}
key ::= "press " ("cmd+s" | "cmd+c" | "cmd+a" | "home" | "end" | "esc" | "pageup" | "pagedown" | "cmd+shift+left" | "cmd+shift+right" | ("shift+" | "cmd+")? ("left" | "right" | "up" | "down"))
wait ::= "wait " [1-9] [0-9]{0,3}
"""


class SourceMismatch(RuntimeError):
    """No paste occurred. Do not include document data in this exception."""


@dataclass(frozen=True)
class Edit:
    scope: str
    save: bool
    before: str
    text: str

    @classmethod
    def parse(cls, line):
        match = re.fullmatch(r"edit_text (field|selection) (save|draft) (.+)", line or "")
        if not match:
            return None
        scope, mode, payload = match.groups()
        try:
            before, end = json.JSONDecoder().raw_decode(payload)
            if payload[end : end + 1] != " ":
                return None
            text = json.loads(payload[end:])
            for value in (before, text):
                if not isinstance(value, str) or len(value) > 1024:
                    return None
                literal(value).encode("utf-8")
            if not text.strip():
                return None
        except (ValueError, RecursionError):
            return None
        return cls(scope, mode == "save", before, text)

    def guard(self):
        # Runs inside the guest after checking document identity and before each
        # input. The original never comes back through the controller channel.
        attribute = "AXValue" if self.scope == "field" else "AXSelectedText"
        return f"""
old=attr(focus,{attribute!r})
if old is None or str(old)!={self.before!r}:
    print("source-mismatch",flush=True)
    sys.exit(0)
"""


def mutating_input(cmd):
    """Model edits must go through Edit. Keep user-driven typing independent."""
    if not cmd:
        return False
    if cmd.verb == "type":
        return True
    if cmd.verb not in {"press", "hotkey"}:
        return False
    return "+".join(cmd.args["keys"]).replace("command+", "cmd+") in {
        "cmd+v",
        "cmd+x",
        "cmd+z",
        "return",
        "enter",
        "delete",
        "backspace",
        "space",
        "tab",
        "shift+tab",
    }
