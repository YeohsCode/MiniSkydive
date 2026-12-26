"""Generate key pairs inside the isolated guest. Never post events in this process."""

from actions import FOCUS_CHECK, script

from skydive_agent.actions.executor import MAC_KEYCODES, MODIFIER_ALIASES

# CGEventFlags constants, encoded as integers to avoid interpolating key names
# into guest source code. Use the same physical key mapping as the upstream app.
FLAGS = {"cmd": 1 << 20, "ctrl": 1 << 18, "alt": 1 << 19, "shift": 1 << 17}
ALIASES = {"delete_forward": "forwarddelete", "forward_delete": "forwarddelete"}


def key_pair(keys):
    modifiers, actual = 0, []
    for name in keys:
        key = name.lower()
        if key in MODIFIER_ALIASES:
            modifiers |= FLAGS[MODIFIER_ALIASES[key]]
        elif ALIASES.get(key, key) in MAC_KEYCODES:
            actual.append(MAC_KEYCODES[ALIASES.get(key, key)])
        else:
            raise ValueError("Unsupported keyboard key")
    if len(actual) != 1:
        raise ValueError("Expected a single key with optional modifiers")
    key = actual[0]
    if key == MAC_KEYCODES["space"] and modifiers & FLAGS["cmd"]:
        raise ValueError("Use open_app for application launch")
    # Construct both events first. Implicit flags inherit the previous input's
    # function/numeric-pad bits after an arrow. Key-up must also clear modifiers.
    return (
        FOCUS_CHECK
        + f"""
import Quartz as Q, time
down, up = [Q.CGEventCreateKeyboardEvent(None, {key}, press) for press in (True, False)]
if down is None or up is None:
    raise RuntimeError("Could not create key pair")
Q.CGEventSetFlags(down, {modifiers})
Q.CGEventSetFlags(up, 0)
Q.CGEventPost(Q.kCGHIDEventTap, down)
time.sleep(0.05)
Q.CGEventPost(Q.kCGHIDEventTap, up)
time.sleep(0.05)
"""
    )


def guest_script(cmd, size, *, native=False, target_size=(1920, 1200)):
    # Apply all of the historical allowlist and focus restrictions, including
    # pointer bounds and text restrictions. Only press/hotkey change here.
    action = script(cmd, size, native=native, target_size=target_size)
    if cmd.verb in {"press", "hotkey"}:
        return key_pair(cmd.args["keys"])
    return action
