"""Tests with no desktop fixtures, model calls or task-specific vocabulary."""
import json
import random

import pytest

from skydive_agent.actions.parser import LineActionParser, parse_action_line
from skydive_agent.agent.speculative import CandidateStreamFilter, split_action_and_candidate
from skydive_agent.agent.stages import StageParser


def parse(chunks, parser=None):
    parser = parser or LineActionParser()
    return [action for chunk in chunks for action in parser.feed(chunk)] + parser.flush()


def test_do_not_paste_partial_line_or_dispatch_command_like_text():
    parser = LineActionParser()
    assert [a.verb for a in parser.feed('move 5 9\ntype "Hi\n')] == ["move"]
    assert not parser.feed('  press return\n\nVERIFY\n')
    assert not parser.feed('  ok "')
    action, = parser.feed('\r\n')
    assert action.args == {"text": "Hi\n  press return\n\nVERIFY\n  ok "}
    assert "\n" not in action.raw and parse_action_line(action.raw).args == action.args
    assert [a.verb for a in parser.feed("click 3 4\n")] == ["click"]
    assert not parser.flush()


@pytest.mark.parametrize("end", ["", "\n", "\r\n"])
def test_all_split_points_and_escaped_quotes(end):
    data = 'type "α \\"x\\"\\\\\r\n中🙂\nbackslash \\\\n\\t"\npress down' + end
    for i in range(len(data)+1):
        command, key = parse([data[:i], data[i:]])
        assert command.args["text"] == 'α "x"\\\n中🙂\nbackslash \\n\t'
        assert key.verb == "press"
        assert json.loads(command.raw.split(" ", 1)[1]) == command.args["text"]


@pytest.mark.parametrize("data", [
    'type "incomplete',
    'type "open\nclick 3 8\npress down\n',
    'type "escaped\\"\npress up',
    'type "start\ntype "other"\npress down',
    'type "a" trailing\nclick 1 1',
    "type 'unmatched\nVERIFY\n",
])
def test_dropped_tail_is_never_an_action_or_candidate(data):
    assert parse_action_line(data.splitlines()[0]) is None
    assert parse(data) == []
    assert split_action_and_candidate('CANDIDATE: {"id":2}\n' + data) == ("", None)


def test_meta_lines_in_pasted_data():
    text = "CANDIDATE: inline\nCANDIDATE: {}\nSTAGE\nVERIFY\nclick 2 5"
    data = 'type "' + text + '"\nCANDIDATE: {"id":3}'
    stream = CandidateStreamFilter()
    parts = [stream.feed(c) for c in data]
    tail, candidate, whole = stream.flush()
    action, = parse(parts + [tail])
    assert candidate == {"id": 3}
    assert action.args["text"] == text
    assert (whole, candidate) == split_action_and_candidate(data)
    stage = StageParser(single_review=True)
    action, = parse(['type "' + text + '"\nVERIFY'], stage)
    assert action.args["text"] == text
    assert stage.verify and not stage.staged and not stage.rejected


def test_single_line_input_and_non_input_compatibility():
    assert parse_action_line("type it's ready").args["text"] == "it's ready"
    assert parse_action_line("say it's ready").args["text"] == "it's ready"
    assert parse_action_line('type “hello”').args["text"] == "hello"
    assert parse_action_line('type "my “quote”"').args["text"] == "my “quote”"
    assert parse_action_line("type ‘it’s ready’").args["text"] == "it’s ready"
    assert parse_action_line('type "a <|DSML|> b"').args["text"] == "a <|DSML|> b"
    assert parse_action_line('type "line\\nnext"').args["text"] == "line\nnext"
    assert parse_action_line(r'type "one\\two\\three"').args["text"] == r"one\two\three"
    assert parse_action_line('type "abc\\\\"').args["text"] == "abc\\"
    assert parse_action_line("type 'a\nb'").args["text"] == "a\nb"
    assert parse_action_line("type ''") is None


def test_random_chunking_and_quoted_unicode_round_trips():
    rng = random.Random(3197)
    for index in range(1200):
        text = "".join(rng.choices("aX 天易☁️“” '\"\\\t\n#山🙂|:0123", k=rng.randrange(1, 121)))
        encoded = json.dumps(text, ensure_ascii=False)
        if index % 2:
            encoded = '"' + "\n".join(json.dumps(s, ensure_ascii=False)[1:-1] for s in text.split("\n")) + '"'
        raw = "type " + encoded + "\npress return\n"
        stream, segments = CandidateStreamFilter(), []
        while raw:
            size = rng.randrange(1, 13)
            segments.append(stream.feed(raw[:size]))
            raw = raw[size:]
        tail, candidate, _ = stream.flush()
        pasted, key = parse(segments + [tail])
        assert candidate is None
        assert (pasted.verb, pasted.args["text"], key.verb) == ("type", text, "press")
