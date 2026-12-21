"""Text protocol for real-model comparisons; pixel differences are not judgments."""

import re


def comparison_question(previous_ms, incoming_ms, question=None, *, brief=False):
    instruction = (
        "Return only YES or NO. "
        if brief
        else "Start with YES or NO, then briefly describe the visible difference. "
    )
    return (
        f"Compare the previous screen at {previous_ms} ms with the incoming latest screen "
        f"at {incoming_ms} ms. "
        + (question or "Has visible page content changed? Ignore only cursor movement.")
        + " "
        + instruction
        + "Read the actual screens; a changed user goal is not a screen content change."
    )


def confirmed_change(answer):
    text = re.sub(r"^</(?:Response|Observe|Summary)>\s*", "", answer).strip()
    match = re.match(r"^(YES|NO)\b", text, re.IGNORECASE)
    if match is None:
        raise RuntimeError(
            f"Model comparison unavailable: expected YES/NO, received {text!r}"
        )
    return match[1].upper() == "YES"
