"""桌面客户端可选「提前准备下一步」加速开关的单元测试。

覆盖核心契约：
1. 默认关闭（speculative_next_step = False）时，提示词与调用链 100% 保持原版，不调用系统探针。
2. 开启后，流式过滤器实时剥离 CANDIDATE 行，绝不污染动作解析器与对话历史。
3. 前置条件全部满足时，跳过本轮大模型调用直接派发下一步，仍占正式步数，回执不等于已核实。
4. 遇到弹窗、切换前台应用、高风险动词、上一步失败、超时过期或用户中断时，立即拦截/取消并回退大模型。
5. 放开非高风险坐标点击与拖动进入校验，同时拦截删除/发送/付款/登录等不可逆操作。
6. 状态探针在首次检查无结果时最多重查一次（max_wait_probes = 1），避免重复空查。
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from pathlib import Path

from PIL import Image

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.agent.speculative import (
    STREAMING_FAST_OUTPUT,
    CandidateState,
    CandidateStreamFilter,
    RealStateSnapshot,
    StreamingScheduler,
    build_candidate,
    checked_probe,
    is_high_risk_action,
    split_action_and_candidate,
)
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AgentConfig, AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame


def _make_frame(seq: int, color: tuple[int, int, int]) -> ScreenFrame:
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), color).save(buf, format="JPEG", quality=80)
    return ScreenFrame(jpeg_bytes=buf.getvalue(), width=320, height=200, seq=seq, ts=time.time())


def _base_config(*, speculative: bool) -> AppConfig:
    return AppConfig(
        vad=VADConfig(backend="energy"),
        agent=AgentConfig(
            dry_run=False,
            auto_capture_screen=False,
            post_action_settle_ms=0,
            fast_burst_max_steps=6,
            max_steps_per_task=6,
            speculative_next_step=speculative,
            speculative_max_wait_probes=1,
        ),
    )


def _reflect_done() -> LLMCallResult:
    return LLMCallResult(
        content=json.dumps(
            {
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "done",
                "confidence": 0.99,
            }
        ),
        elapsed_ms=2.0,
    )


def test_stream_filter_strips_candidate_without_delaying_action() -> None:
    flt = CandidateStreamFilter()
    chunks = [
        'open_app "Safari"\n',
        "CAND",
        'IDATE: {"candidate_id":"c1","action_raw":"hotkey CMD+T",',
        '"precondition":{"app_frontmost":"Safari","require_no_modal":true},',
        '"expected_feedback":"new tab","ttl_ms":6000,"risk":"safe_nav"}\n',
    ]
    visible_out = []
    for ch in chunks:
        visible_out.append(flt.feed(ch))
    rest, cand, full_visible = flt.flush()
    visible_out.append(rest)
    joined = "".join(visible_out)
    assert 'open_app "Safari"' in joined
    assert "CANDIDATE" not in joined
    assert full_visible == 'open_app "Safari"'
    assert cand is not None
    assert cand["candidate_id"] == "c1"


def test_high_risk_filter_and_non_destructive_click_allowed() -> None:
    assert is_high_risk_action('replace_text 100 200 "value"', "reversible_edit") is True
    # 不可逆高风险动作必须拦截
    assert is_high_risk_action("click 100 200 delete", "safe_nav") is True
    assert is_high_risk_action('type "hello"', "send") is True
    assert is_high_risk_action('done "ok"', "safe_nav") is True
    assert is_high_risk_action("hotkey CMD+BACKSPACE", "delete") is True
    assert is_high_risk_action("click 10 20 pay now", "safe_nav") is True
    assert is_high_risk_action("click 10 20 sign in", "safe_nav") is True
    # 非高风险导航、快捷键、坐标点击与拖动允许进入后续真实状态校验
    assert is_high_risk_action("hotkey CMD+SHIFT+N", "safe_nav") is False
    assert is_high_risk_action("click 150 240", "safe_nav") is False
    assert is_high_risk_action("drag 100 200 300 200", "safe_nav") is False


def test_candidate_ttl_includes_time_spent_waiting_for_model_and_parent() -> None:
    candidate = build_candidate(
        {"candidate_id": "late", "action_raw": "click 25 32", "risk": "safe_nav",
         "precondition": {"app_frontmost": "Notes"}, "expected_feedback": "note selected", "ttl_ms": 500},
        task_id="test", intent_version=1, depends_on="step_1", basis_frame=1,
        now_ns=1_000_000_000, basis_ns=100_000_000,
    )
    assert candidate is not None
    assert candidate.expires_ns == 600_000_000
    scheduler = StreamingScheduler(task_id="test")
    scheduler.record_parent_result("step_1", True, done_frame=1, now_ns=1_000_000_000)
    assert scheduler.register(candidate)
    result = scheduler.try_dispatch(
        RealStateSnapshot(frame=2, observed_ns=1_000_000_000, intent_version=1, app_frontmost="Notes"),
        lambda _: False, 1_000_000_000,
    )
    assert result.reason == "ttl_expired"


def test_scheduler_modal_app_switch_expiry_and_max_wait_probes() -> None:
    now = 1_000_000_000
    sched = StreamingScheduler(task_id="t1", max_wait_probes=1)
    sched.record_parent_result("step_1", True, done_frame=1, now_ns=now)

    # 1. 弹窗拦截
    c_modal = build_candidate(
        {
            "candidate_id": "c_modal",
            "action_raw": "hotkey CMD+N",
            "precondition": {"app_frontmost": "Notes", "require_no_modal": True},
            "expected_feedback": "new note",
            "ttl_ms": 5000,
            "risk": "safe_nav",
        },
        task_id="t1",
        intent_version=sched.intent_version,
        depends_on="step_1",
        basis_frame=1,
        now_ns=now,
    )
    assert sched.register(c_modal)
    r_modal = sched.try_dispatch(
        RealStateSnapshot(frame=2, observed_ns=now + 100, intent_version=1, app_frontmost="Notes", modal_visible=True),
        lambda _c: True,
        now + 100,
    )
    assert r_modal.decision == "cancel" and r_modal.reason == "modal_intercepted"

    # 2. 应用切走拦截
    c_app = build_candidate(
        {
            "candidate_id": "c_app",
            "action_raw": "hotkey CMD+N",
            "precondition": {"app_frontmost": "Notes", "require_no_modal": True},
            "expected_feedback": "new note",
            "ttl_ms": 5000,
            "risk": "safe_nav",
        },
        task_id="t1",
        intent_version=sched.intent_version,
        depends_on="step_1",
        basis_frame=1,
        now_ns=now,
    )
    assert sched.register(c_app)
    r_app = sched.try_dispatch(
        RealStateSnapshot(frame=2, observed_ns=now + 100, intent_version=1, app_frontmost="Finder", modal_visible=False),
        lambda _c: True,
        now + 100,
    )
    assert r_app.decision == "cancel" and r_app.reason == "wrong_app:Finder"

    # 3. 过期拦截
    c_exp = build_candidate(
        {
            "candidate_id": "c_exp",
            "action_raw": "hotkey CMD+N",
            "precondition": {"app_frontmost": "Notes", "require_no_modal": True},
            "expected_feedback": "new note",
            "ttl_ms": 500,
            "risk": "safe_nav",
        },
        task_id="t1",
        intent_version=sched.intent_version,
        depends_on="step_1",
        basis_frame=1,
        now_ns=now,
    )
    assert sched.register(c_exp)
    r_exp = sched.try_dispatch(
        RealStateSnapshot(frame=2, observed_ns=now + 900_000_000, intent_version=1, app_frontmost="Notes"),
        lambda _c: True,
        now + 900_000_000,
    )
    assert r_exp.decision == "expire"

    # 4. 窗口标题不匹配时最多等 1 次（max_wait_probes=1）直接取消避免重复空查
    c_wait = build_candidate(
        {
            "candidate_id": "c_wait",
            "action_raw": "hotkey CMD+N",
            "precondition": {
                "app_frontmost": "Notes",
                "window_title_contains": "All iCloud",
                "require_no_modal": True,
            },
            "expected_feedback": "new note",
            "ttl_ms": 5000,
            "risk": "safe_nav",
        },
        task_id="t1",
        intent_version=sched.intent_version,
        depends_on="step_1",
        basis_frame=1,
        now_ns=now,
    )
    assert sched.register(c_wait)
    r_wait = sched.try_dispatch(
        RealStateSnapshot(
            frame=2,
            observed_ns=now + 100,
            intent_version=1,
            app_frontmost="Notes",
            window_title="Welcome",
            modal_visible=False,
        ),
        lambda _c: True,
        now + 100,
    )
    assert r_wait.decision == "wait"
    assert c_wait is not None and c_wait.state == CandidateState.CANCELLED
    assert c_wait.cancel_reason == "stale_after_recheck:window_title_mismatch"


def test_runtime_default_disabled_keeps_upstream_behavior(tmp_path: Path) -> None:
    seen_prompts: list[str] = []
    probe_calls = 0

    def fake_probe():
        nonlocal probe_calls
        probe_calls += 1
        return {"app_frontmost": "Safari", "window_title": "Start", "modal_visible": False, "focus_role": None}

    class RecordingLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 1.0

        async def stream_fast_action(self, messages):
            content = messages[-1]["content"]
            text = content if isinstance(content, str) else " ".join(
                p.get("text", "") for p in content if isinstance(p, dict)
            )
            seen_prompts.append(text)
            yield 'done "ok"\n'

        async def reflect_low_thinking(self, messages):
            return _reflect_done()

        async def aclose(self):
            return None

    async def exec_cb(cmd, frame):
        return ActionResult(command=cmd, ok=True, simulated=True)

    rt = SkyDiveRuntime(
        _base_config(speculative=False),
        llm=RecordingLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id="spec-off"),
        frame_provider=lambda seq: _make_frame(seq, (10, 20, 30)),
        state_probe=fake_probe,
    )
    res = asyncio.run(rt.submit_text("open safari", wait=True))
    assert res["status"] == "completed"
    assert probe_calls == 0
    assert seen_prompts and "CANDIDATE:" not in seen_prompts[0]


def test_runtime_speculative_dispatch_skips_llm_and_keeps_clean_history(tmp_path: Path) -> None:
    events: list[tuple[str, dict]] = []
    executed_cmds: list[str] = []
    fast_calls = 0
    seen_prompt_has_streaming = False

    def frame_provider(seq: int) -> ScreenFrame:
        return _make_frame(seq, ((seq * 50) % 255, (seq * 30) % 255, (seq * 70) % 255))

    async def fresh_frame_provider(seq: int) -> ScreenFrame:
        return frame_provider(seq)

    def fake_probe():
        return {
            "app_frontmost": "Safari",
            "window_title": "Start Page",
            "modal_visible": False,
            "focus_role": None,
            "probe_ms": 12.3,
        }

    class SpecLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 5.0

        async def stream_fast_action(self, messages):
            nonlocal fast_calls, seen_prompt_has_streaming
            fast_calls += 1
            content = messages[-1]["content"]
            text = content if isinstance(content, str) else " ".join(
                p.get("text", "") for p in content if isinstance(p, dict)
            )
            if "CANDIDATE:" in text:
                seen_prompt_has_streaming = True
            if fast_calls == 1:
                yield 'open_app "Safari"\n'
                yield (
                    'CANDIDATE: {"candidate_id":"c_priv","action_raw":"hotkey CMD+SHIFT+N",'
                    '"precondition":{"app_frontmost":"Safari","require_no_modal":true},'
                    '"expected_feedback":"New Private window opens","ttl_ms":8000,"risk":"safe_nav"}\n'
                )
            else:
                yield 'done "opened private window"\n'

        async def reflect_low_thinking(self, messages):
            return _reflect_done()

        async def aclose(self):
            return None

    async def exec_cb(cmd, frame):
        executed_cmds.append(cmd.raw)
        return ActionResult(command=cmd, ok=True, simulated=True)

    rt = SkyDiveRuntime(
        _base_config(speculative=True),
        llm=SpecLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id="spec-on"),
        frame_provider=frame_provider,
        fresh_frame_provider=fresh_frame_provider,
        state_probe=fake_probe,
    )
    rt.on_event(lambda ev: events.append((ev.type, ev.data)))

    res = asyncio.run(rt.submit_text("open safari private window", wait=True))
    assert res["status"] == "completed"
    assert seen_prompt_has_streaming is True
    history = rt.memory.messages()
    assert history[0]["content"].count(STREAMING_FAST_OUTPUT) == 1
    assert all(STREAMING_FAST_OUTPUT not in str(message["content"]) for message in history[1:])
    # 总计 3 步：第 1 步 LLM 打开 Safari，第 2 步零 LLM 直接派发 hotkey，第 3 步 LLM 完成
    assert fast_calls == 2
    assert executed_cmds == ['open_app "Safari"', "hotkey CMD+SHIFT+N", 'done "opened private window"']
    ev_types = [t for t, _ in events]
    assert "speculative.registered" in ev_types
    assert "speculative.dispatch" in ev_types
    assert "speculative.verified" not in ev_types
    assert "speculative.acknowledged" in ev_types
    # 对话历史中绝不能混入 CANDIDATE 行
    for msg in rt.memory.messages():
        if msg.get("role") == "assistant":
            assert "CANDIDATE:" not in str(msg.get("content", ""))


def test_runtime_speculative_modal_cancels_and_falls_back_to_llm(tmp_path: Path) -> None:
    events: list[tuple[str, dict]] = []
    executed_cmds: list[str] = []
    fast_calls = 0

    def frame_provider(seq: int) -> ScreenFrame:
        return _make_frame(seq, (seq * 20 % 255, 50, 90))

    async def fresh_frame_provider(seq: int) -> ScreenFrame:
        return _make_frame(seq, (seq * 20 % 255, 50, 90))

    def modal_probe():
        return {
            "app_frontmost": "Maps",
            "window_title": "Maps",
            "modal_visible": True,
            "focus_role": None,
            "probe_ms": 9.1,
        }

    class ModalLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 5.0

        async def stream_fast_action(self, messages):
            nonlocal fast_calls
            fast_calls += 1
            if fast_calls == 1:
                yield 'open_app "Maps"\n'
                yield (
                    'CANDIDATE: {"candidate_id":"c_find","action_raw":"hotkey CMD+F",'
                    '"precondition":{"app_frontmost":"Maps","require_no_modal":true},'
                    '"expected_feedback":"Search focused","ttl_ms":8000,"risk":"safe_focus"}\n'
                )
            else:
                yield 'done "handled modal"\n'

        async def reflect_low_thinking(self, messages):
            return _reflect_done()

        async def aclose(self):
            return None

    async def exec_cb(cmd, frame):
        executed_cmds.append(cmd.raw)
        return ActionResult(command=cmd, ok=True, simulated=True)

    rt = SkyDiveRuntime(
        _base_config(speculative=True),
        llm=ModalLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id="spec-modal"),
        frame_provider=frame_provider,
        fresh_frame_provider=fresh_frame_provider,
        state_probe=modal_probe,
    )
    rt.on_event(lambda ev: events.append((ev.type, ev.data)))

    res = asyncio.run(rt.submit_text("search in maps", wait=True))
    assert res["status"] == "completed"
    assert "hotkey CMD+F" not in executed_cmds
    skipped = [p for t, p in events if t == "speculative.skipped"]
    assert skipped and skipped[0]["reason"] == "modal_intercepted"
    assert fast_calls == 2


def test_split_action_ignores_invalid_json_candidate() -> None:
    action, cand = split_action_and_candidate('open_app "Notes"\nCANDIDATE: {not-json')
    assert action == 'open_app "Notes"'
    assert cand is None


def test_ambiguous_metadata_never_replaces_or_supplies_an_action() -> None:
    action = 'move 17 20'
    for extra in (
        '{"id":1,"id":2}', '{"precondition":{"require_no_modal":true,"require_no_modal":false}}',
        '{}\nCANDIDATE: {}', 'invalid\nCANDIDATE: {"risk":"safe_nav"}',
    ):
        text = action + '\nCANDIDATE: ' + extra
        assert split_action_and_candidate(text) == (action, None)
        for size in (1, 7, 64):
            flt = CandidateStreamFilter()
            emitted = ''.join(flt.feed(text[i:i+size]) for i in range(0, len(text), size))
            tail, payload, visible = flt.flush()
            assert (emitted + tail).strip() == visible == action
            assert payload is None


def test_incomplete_or_failed_probe_cannot_be_read_as_a_clear_screen() -> None:
    state = {"app_frontmost": "Any application", "modal_visible": False}

    def broken():
        raise TimeoutError("offline")

    assert "error" in checked_probe(broken)
    for result in (None, {}, {"app_frontmost": "Any"}, state | {"modal_visible": 0},
                   state | {"focus_role": []}, state | {"error": ""}):
        assert "error" in checked_probe(lambda: result)
    assert checked_probe(lambda: state) == state


def test_candidate_cannot_opt_out_of_controls_or_supply_invalid_evidence() -> None:
    def build(condition, **edits):
        raw = {
            "candidate_id": "id", "action_raw": "press down", "precondition": condition,
            "expected_feedback": "selection changes", "ttl_ms": 4000, "risk": "safe_nav",
        }
        return build_candidate(raw | edits, task_id="t", intent_version=1, depends_on="p",
                               basis_frame=1, now_ns=1000)

    pre = {"app_frontmost": "Any Application"}
    assert build(pre)
    for invalid in (
        {}, {"app_frontmost": ["Any Application"]}, {"app_frontmost": "  "},
        {"focus_role": "AXTextArea"}, pre | {"require_no_modal": False},
        pre | {"requires_focus": "false"}, pre | {"window_title_contains": ""},
        pre | {"min_change_since_basis": -1}, pre | {"max_recent_change": float("nan")},
        pre | {"min_change_since_basis": True}, pre | {"check_title": "X"},
    ):
        assert build(invalid) is None
    for invalid in (
        {"candidate_id": None}, {"expected_feedback": ""}, {"ttl_ms": 500.5},
        {"action_raw": "click 8 9\rpress enter"}, {"action_raw": 'type "test"'},
        {"risk": "reversible_edit"},
    ):
        assert build(pre, **invalid) is None
    assert build(pre | {"focus_role": "AXTextField"}, action_raw='type "draft"', risk="reversible_edit")

    log = []
    scheduler = StreamingScheduler(task_id="t", log=lambda kind, **kw: log.append(kind))
    first = build(pre)
    assert scheduler.register(first)
    first.state = CandidateState.DISPATCHED
    assert scheduler.register(build(pre, candidate_id="new"))
    assert "cancel_after_dispatch" not in log


def test_debug_trace_writes_jsonl_and_emits_events_only_when_enabled(tmp_path: Path) -> None:
    # 1. 默认关闭时不发出 debug.trace、不写日志
    events_off: list[tuple[str, dict]] = []
    cfg_off = _base_config(speculative=True)
    assert cfg_off.agent.debug_trace_window is False

    class SimpleLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 7.5
            self.calls = 0

        async def stream_fast_action(self, messages):
            self.calls += 1
            if self.calls == 1:
                yield 'open_app "Safari"\n'
                yield (
                    'CANDIDATE: {"candidate_id":"c_dbg","action_raw":"hotkey CMD+T",'
                    '"precondition":{"app_frontmost":"Safari","require_no_modal":true},'
                    '"expected_feedback":"new tab","ttl_ms":8000,"risk":"safe_nav"}\n'
                )
            else:
                yield 'done "ok"\n'

        async def reflect_low_thinking(self, messages):
            return _reflect_done()

        async def aclose(self):
            return None

    async def exec_cb(cmd, frame):
        return ActionResult(command=cmd, ok=True, elapsed_ms=3.2, simulated=True)

    def fp(seq: int) -> ScreenFrame:
        return _make_frame(seq, ((seq * 40) % 255, 80, 120))

    async def ffp(seq: int) -> ScreenFrame:
        return fp(seq)

    rt_off = SkyDiveRuntime(
        cfg_off,
        llm=SimpleLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id="dbg-off"),
        frame_provider=fp,
        fresh_frame_provider=ffp,
        state_probe=lambda: {"app_frontmost": "Safari", "window_title": "Start", "modal_visible": False, "probe_ms": 5.5},
    )
    rt_off.on_event(lambda ev: events_off.append((ev.type, ev.data)))
    asyncio.run(rt_off.submit_text("open safari", wait=True))
    assert not any(t == "debug.trace" for t, _ in events_off)
    assert not rt_off.debug_trace_path.exists()

    # 2. 开启后发出 exec / predict / llm 事件并写入 duplex_trace.jsonl
    events_on: list[tuple[str, dict]] = []
    cfg_on = _base_config(speculative=True)
    cfg_on.agent.debug_trace_window = True
    rt_on = SkyDiveRuntime(
        cfg_on,
        llm=SimpleLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id="dbg-on"),
        frame_provider=fp,
        fresh_frame_provider=ffp,
        state_probe=lambda: {"app_frontmost": "Safari", "window_title": "Start", "modal_visible": False, "probe_ms": 5.5},
    )
    rt_on.on_event(lambda ev: events_on.append((ev.type, ev.data)))
    result = asyncio.run(rt_on.submit_text("open safari", wait=True))
    traces = [p for t, p in events_on if t == "debug.trace"]
    kinds = {tr["kind"] for tr in traces}
    assert {"exec", "predict", "llm"} <= kinds
    assert rt_on.debug_trace_path.is_file()
    lines = [json.loads(line) for line in rt_on.debug_trace_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == len(traces)
    assert lines[-1]["kind"] == "task"
    assert lines[-1]["duration_ms"] == result["elapsed_ms"] > 0
    assert lines[-1]["status"] == result["status"]
    assert any(row["label"] == "核验操作结果" and "最终验收" in row["detail"] for row in lines)
    assert any(row["kind"] == "predict" and row["status"] == "dispatch" and row["duration_ms"] == 5.5 for row in lines)


if __name__ == "__main__":
    import tempfile

    fns = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        with tempfile.TemporaryDirectory() as td:
            if "tmp_path" in fn.__code__.co_varnames[: fn.__code__.co_argcount]:
                fn(Path(td))
            else:
                fn()
        print(f"PASS {fn.__name__}")
    print(f"ALL {len(fns)} TESTS PASSED")
    sys.exit(0)
