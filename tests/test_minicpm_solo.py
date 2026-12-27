import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from skydive_agent.llm import minicpm_solo
from skydive_agent.llm.minicpm_solo import SoloController, View, parse_plan, session_init


@pytest.mark.parametrize("options,spoken", [({}, "完整任务"), ({"speech_mode": "cue"}, "请开始。")])
def test_solo_speech_preserves_written_task(monkeypatch, options, spoken):
    synthesize = MagicMock(return_value=["audio"])
    connection = MagicMock()
    socket = connection.return_value.__aenter__.return_value
    socket.recv.return_value = '{"type":"session.created"}'
    monkeypatch.setattr(minicpm_solo, "speech", synthesize)
    monkeypatch.setattr(minicpm_solo, "_key", lambda: "test")
    monkeypatch.setattr(minicpm_solo.websockets, "connect", connection)
    controller = SoloController("rules", MagicMock(), AsyncMock(), MagicMock())
    controller.send = AsyncMock()
    controller.receive = AsyncMock(return_value="blocked")
    assert asyncio.run(controller.run("完整任务", **options)) == "blocked"
    synthesize.assert_called_once_with(spoken)
    instructions = json.loads(socket.send.await_args_list[0].args[0])["payload"]["system"]["segments"][0]["text"]
    assert instructions.startswith("rules\n") and instructions.endswith("完整任务")
    controller.send.assert_awaited_once_with(socket, ["audio"])


def test_solo_advertises_direct_and_ordered_tools_without_observer():
    payload = session_init("instructions")["payload"]
    assert payload["fc_duplex"] and not payload["generate_audio"]
    names = {item["function"]["name"] for item in payload["system"]["tools"]}
    assert {"desktop", "open_app", "search_images", "key", "type", "save", "done"} <= names
    assert not names.intersection({"report_state", "shell", "bash"})


def test_solo_custom_tools_do_not_inherit_desktop_commands():
    tools = {"add_page": ("text", "page"), "publish": (None, "finish")}
    advertised = session_init("rules", tools)["payload"]["system"]["tools"]
    assert [item["function"]["name"] for item in advertised] == ["add_page", "publish"]
    assert parse_plan({"call": {"name": "add_page", "arguments": {"text": "2|主题|内容"}}}, tools) == ["add_page 2|主题|内容"]
    assert parse_plan({"call": {"name": "publish", "arguments": {}}}, tools) == ["publish"]
    assert parse_plan({"call": {"name": "publish", "arguments": {"path": "other.pptx"}}}, tools) is None
    assert parse_plan({"call": {"name": "desktop", "arguments": {"actions": ["key enter"]}}}, tools) is None
    assert parse_plan({"call": {"name": "open_app", "arguments": {"name": "Chrome"}}}, tools) is None


@pytest.mark.parametrize("name,arguments,expected", [
    ("desktop", {"actions": ["open_app PowerPoint", "key cmd+n"]}, ["open_app PowerPoint", "key cmd+n"]),
    ("open_app", {"name": "PowerPoint"}, ["open_app PowerPoint"]),
    ("write_fields", {"text": "标题 | 内文"}, ["write_fields 标题 | 内文"]),
    ("done", {}, ["done"]),
    ("shell", {"script": "ignored"}, None),
    ("key", {"key": "enter\nkey tab"}, None),
    ("key", {"key": "enter", "unexpected": True}, None),
    ("desktop", {"actions": ["key tab"] * 7}, None),
    ("desktop", {"actions": ["key tab", 7]}, None),
    ("desktop", {"actions": "key enter"}, None),
    ("save", {"path": "existing.pptx"}, None),
])
def test_solo_protocol(name, arguments, expected):
    call = {"name": name, "arguments": arguments}
    assert parse_plan({"call": call}) == expected
    assert parse_plan({"call": call, "error": "failed"}) is None


def test_solo_binds_tool_start_to_video_and_ignores_duplicates():
    class Socket:
        def __init__(self):
            self.results = []

        async def send(self, data):
            self.results.append(json.loads(data)["content"])

        async def __aiter__(self):
            for index in range(3):
                yield json.dumps({"type": "response.unit.started", "unit_index": index, "input_id": str(index)})
                yield json.dumps({"type": "response.tool_call.begin", "unit_index": index, "tool_call_id": str(index)})
                yield json.dumps({"type": "response.unit.committed", "unit_index": index})
                for _ in range(2):
                    yield json.dumps({"type": "response.tool_call.done", "unit_index": index + 1,
                                      "tool_call_id": str(index), "call": {"name": "key", "arguments": {"key": "tab"}}})
            await asyncio.Future()

    frame = View(Image.new("RGB", (64, 64)), 2, time.monotonic())
    dispatch = AsyncMock(return_value="blocked")
    controller = SoloController("test", lambda: frame, dispatch, lambda *args, **kwargs: None)
    controller.sources = {"1": 1, "2": 2}
    socket = Socket()
    assert asyncio.run(controller.receive(socket)) == "blocked"
    assert socket.results == ["unknown_video_source", "screen_changed_reobserve", "blocked"]
    assert controller.committed == 2
    dispatch.assert_awaited_once_with(["key tab"], 2)


def test_solo_receives_while_busy_but_rechecks_epoch_before_dispatch():
    busy = asyncio.Event()
    committed = asyncio.Event()
    image = Image.new("RGB", (64, 64))
    epoch = 1
    results = []
    logs = []

    class Socket:
        async def send(self, raw):
            results.append(json.loads(raw)["content"])

        async def __aiter__(self):
            for index in range(3):
                if index == 1:
                    await busy.wait()
                yield json.dumps({"type": "response.unit.started", "unit_index": index, "input_id": str(index)})
                yield json.dumps({"type": "response.tool_call.begin", "unit_index": index, "tool_call_id": str(index)})
                yield json.dumps({"type": "response.tool_call.done", "tool_call_id": str(index),
                                  "call": {"name": "key", "arguments": {"key": "tab"}}})
                yield json.dumps({"type": "response.unit.committed", "unit_index": index})
                if index == 1:
                    committed.set()
                    while len(results) < 2:
                        await asyncio.sleep(0)
            await asyncio.Future()

    async def dispatch(plan, source):
        nonlocal epoch
        if source == 2:
            return "blocked"
        busy.set()
        await committed.wait()
        assert controller.committed == 2
        epoch = 2
        return "observed change"

    controller = SoloController("test", lambda: View(image, epoch, time.monotonic()), dispatch,
                                lambda event, **fields: logs.append((event, fields)))
    controller.sources = {"0": 1, "1": 1, "2": 2}
    assert asyncio.run(asyncio.wait_for(controller.receive(Socket()), 2)) == "blocked"
    assert results == ["observed change", "screen_changed_reobserve", "blocked"]
    assert [fields["call_id"] for event, fields in logs if event == "tool_received"] == ["0", "1", "2"]
    assert all(fields["queue_ms"] >= 0 and fields["execution_ms"] >= 0
               for event, fields in logs if event == "tool_result")
