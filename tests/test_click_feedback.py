"""Feedback about repeated inputs does not perform, block or grade the next action."""
import pytest

from skydive_agent.agent.click_feedback import ClickFeedback
from skydive_agent.types import ActionCommand, ActionResult, ScreenFrame


def frame(i, raw=b"view"):
    return ScreenFrame(raw, 40, 20, i, ts=float(i))


def click(x=3, verb="click", **status):
    return ActionResult(ActionCommand(verb, dict(x=x, y=2), "ignored"), **status)


def ax(label, error):
    return ActionResult(ActionCommand("click_ax", dict(text=label), "ignored"), ok=False, error=error)


def test_same_click_requires_two_new_identical_pairs():
    state = ClickFeedback()
    state.record([click()], frame(1), frame(2), 11)
    assert not state.note(11)
    state.record([click()], frame(2), frame(3), 11)
    assert state.count == 2 and "unknown" in state.note(11)
    assert not state.note(12)
    state.record([click()], frame(3), frame(4), 12)
    assert not state.note(12)


@pytest.mark.parametrize(("results", "before", "after"), [
    ([click()], frame(2), None),
    ([click()], frame(2), frame(2)),
    ([click()], frame(2), frame(3, b"one pixel")),
    ([click()], frame(3, b"new"), frame(4, b"new")),
    ([click(10)], frame(2), frame(3)),
    ([click(simulated=True)], frame(2), frame(3)),
    ([click(ok=False, error="unknown")], frame(2), frame(3)),
    ([click(), click()], frame(2), frame(3)),
    ([], frame(2), frame(3)),
])
def test_changed_or_uncertain_evidence_breaks_a_run(results, before, after):
    state = ClickFeedback()
    state.record([click()], frame(1), frame(2), 1)
    state.record(results, before, after, 1)
    assert not state.note(1)


@pytest.mark.parametrize("verb", ["scroll", "move", "type", "hotkey", "wait", "mouse_down"])
def test_deliberate_repeats_are_outside_pointer_feedback(verb):
    state = ClickFeedback()
    for i in range(5):
        state.record([click(verb=verb)], frame(i), frame(i+1), 13)
    assert not state.note(13)


def test_only_known_rejections_can_report_an_unsent_press():
    state = ClickFeedback()
    for i in range(3):
        state.record([ax("target", "ax_press_failed:target")], None, None, 1)
    assert not state.note(1)
    state.record([ax("target", "ax_control_not_found:target")], None, None, 1)
    state.record([ax("TARGET", "ax_control_not_found:TARGET")], None, None, 1)
    assert "before a press" in state.note(1)
    assert "target" not in state.note(1)
    state.record([ax("other", "ax_control_not_found:other")], None, None, 1)
    assert not state.note(1)
