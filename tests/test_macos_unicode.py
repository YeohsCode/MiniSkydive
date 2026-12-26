"""macOS input checks use synthetic events and never post to the host."""
import asyncio
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from skydive_agent.actions import unicode_input as unicode_keys
from skydive_agent.actions.executor import MacOSExecutor


@pytest.fixture
def events(monkeypatch):
    posted = []
    fake = SimpleNamespace(
        CGEventCreateKeyboardEvent=lambda _, key, down: SimpleNamespace(down=down),
        CGEventSetIntegerValueField=lambda e, field, value: setattr(e, "tag", value),
        CGEventSetFlags=lambda event, value: setattr(event, "flags", value),
        CGEventKeyboardSetUnicodeString=lambda event, size, text: setattr(event, "payload", (size, text)),
        CGEventPost=lambda _, event: posted.append(event),
        kCGHIDEventTap=0, kCGEventSourceUserData=0,
    )
    monkeypatch.setitem(sys.modules, "Quartz", fake)
    monkeypatch.setattr(unicode_keys, "_focused_element", Mock(return_value=object()))
    monkeypatch.setattr(unicode_keys, "time", SimpleNamespace(sleep=lambda _: None))
    return posted


def test_unicode_pairs_preflight_and_tags(events, monkeypatch):
    import subprocess

    def no_clipboard(*a, **kwargs):
        raise AssertionError("Unexpected subprocess")

    monkeypatch.setattr(subprocess, "run", no_clipboard)
    monkeypatch.setattr(subprocess, "check_output", no_clipboard)
    unicode_keys.type_unicode("山🌍\n", 213)
    assert [(e.down, e.flags, e.tag, e.payload) for e in events] == [
        (down, 0, 213, (4, "山🌍\n")) for down in (True, False)
    ]
    events.clear()
    monkeypatch.setattr(sys.modules["Quartz"], "CGEventCreateKeyboardEvent", Mock(side_effect=[object(), None]))
    with pytest.raises(RuntimeError, match="event pair"):
        unicode_keys.type_unicode("ok", 213)
    assert not events


@pytest.mark.parametrize("symbol", ["🌍", "e\u0301", "👩🏽‍💻", "🇭🇰", "\r\n"])
def test_extended_grapheme_boundaries(events, symbol):
    pytest.importorskip("Foundation")
    prefix = "中" * 15
    value = prefix + symbol + "x" * 39
    chunks = unicode_keys.unicode_chunks(value)
    assert chunks[0] == (prefix, 15)
    assert chunks[1][0].startswith(symbol)
    assert "".join(chunk for chunk, _ in chunks) == value
    assert all(0 < count <= 16 and len(chunk.encode("utf-16-le")) == count * 2 for chunk, count in chunks)
    with pytest.raises(ValueError, match="character"):
        unicode_keys.type_unicode(prefix + "z" + "\u0305" * 16, 213)
    assert not events


def test_stop_on_new_focus_and_balance_keyup(events, monkeypatch):
    monkeypatch.setattr(unicode_keys, "unicode_chunks", lambda _: [("a", 1), ("b", 1)])
    monkeypatch.setattr(unicode_keys, "_focused_element", Mock(side_effect=[object(), object()]))
    with pytest.raises(RuntimeError, match="focus changed"):
        unicode_keys.type_unicode("ab", 213)
    assert [(e.down, e.payload) for e in events] == [(True, (1, "a")), (False, (1, "a"))]
    events.clear()
    monkeypatch.setattr(unicode_keys, "_focused_element", Mock(return_value=object()))
    monkeypatch.setattr(unicode_keys.time, "sleep", Mock(side_effect=InterruptedError))
    with pytest.raises(InterruptedError):
        unicode_keys.type_unicode("a", 213)
    assert [e.down for e in events] == [True, False]


def test_cancelled_typing_stops_before_next_chunk(events, monkeypatch):
    monkeypatch.setattr(unicode_keys, "unicode_chunks", lambda _: [("x", 1), ("y", 1)])
    entered = threading.Event()
    release = threading.Event()

    def pause(_):
        entered.set()
        assert release.wait(timeout=3)

    monkeypatch.setattr(unicode_keys.time, "sleep", pause)

    async def run():
        pending = asyncio.create_task(MacOSExecutor()._type_text("xy"))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            pending.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert [(e.down, e.payload) for e in events] == [(True, (1, "x")), (False, (1, "x"))]

    asyncio.run(run())
