"""路线 B 流式候选提示词与 SSE 行级分离器。"""

from __future__ import annotations

import json
import re
from typing import AsyncIterator

from protocol import CANDIDATE_PREFIX, split_action_and_candidate

UPSTREAM_FAST_OUTPUT = (
    "Emit exactly one GUI command, or stream the full sequence of screen overlay lines followed by done, "
    'or reply with `say "..."` + `done` (never output `noop` to a direct user request). No thinking or prose.'
)

STREAMING_FAST_OUTPUT = (
    "Output format (no thinking or prose):\n"
    "Line 1: exactly one executable GUI command (or `say \"...\"` + `done`).\n"
    "Line 2 (REQUIRED whenever the next single safe step does NOT need unknown pixel coordinates "
    "or unread text; otherwise omit Line 2): "
    "CANDIDATE: {\"candidate_id\":\"<short_id>\",\"action_raw\":\"<single command line>\","
    "\"precondition\":{\"app_frontmost\":\"<App>\",\"window_title_contains\":\"<substr_or_null>\","
    "\"requires_focus\":false,\"focus_role\":null,\"min_change_since_basis\":null,"
    "\"require_no_modal\":true},\"expected_feedback\":\"<visible result>\",\"ttl_ms\":6000,"
    "\"risk\":\"safe_nav\"|\"safe_focus\"|\"reversible_edit\"|\"wait_probe\"}\n"
    "Examples:\n"
    "- Line 1: open_app \"Safari\"\n"
    '  Line 2: CANDIDATE: {"candidate_id":"c_priv","action_raw":"hotkey CMD+SHIFT+N",'
    '"precondition":{"app_frontmost":"Safari","require_no_modal":true},'
    '"expected_feedback":"New Private window opens","ttl_ms":8000,"risk":"safe_nav"}\n'
    "- Line 1: open_app \"Maps\"\n"
    '  Line 2: CANDIDATE: {"candidate_id":"c_find","action_raw":"hotkey CMD+F",'
    '"precondition":{"app_frontmost":"Maps","require_no_modal":true},'
    '"expected_feedback":"Search field focused","ttl_ms":8000,"risk":"safe_focus"}\n'
    "- Line 1: open_app \"Reminders\"\n"
    '  Line 2: CANDIDATE: {"candidate_id":"c_new","action_raw":"hotkey CMD+N",'
    '"precondition":{"app_frontmost":"Reminders","require_no_modal":true},'
    '"expected_feedback":"New reminder input created","ttl_ms":8000,"risk":"safe_nav"}\n'
    "Safety rules: NEVER emit CANDIDATE for done, say, escalate, delete, send, publish, pay, login, "
    "or multi-step sequences. Non-destructive clicks/drags are allowed only when the target is already "
    "visible and verifiable preconditions hold. For reversible_edit (e.g. typing), set focus_role to "
    "the expected AXRole (such as \"AXTextField\" or \"AXTextArea\") or omit Line 2."
)

# 兼容旧引用名
CANDIDATE_PROMPT = STREAMING_FAST_OUTPUT


def replace_fast_output_text(text: str) -> str:
    """将单个文本块中的上游 _FAST_OUTPUT 替换为 STREAMING_FAST_OUTPUT。"""
    if UPSTREAM_FAST_OUTPUT in text:
        return text.replace(UPSTREAM_FAST_OUTPUT, STREAMING_FAST_OUTPUT)
    if "[MODE: FAST_ACTION]" in text:
        return text + "\n" + STREAMING_FAST_OUTPUT
    return text


class CandidateStreamFilter:
    """逐行过滤 SSE 文本流：立即可执行行即时透传，CANDIDATE 行只缓冲不透传。"""

    def __init__(self) -> None:
        self._line_buf = ""
        self._suppressing_line = False
        self._captured: list[str] = []
        self._visible_parts: list[str] = []

    def feed(self, delta: str) -> str:
        out: list[str] = []
        for ch in delta:
            if self._suppressing_line:
                self._line_buf += ch
                if ch == "\n":
                    self._captured.append(self._line_buf.strip())
                    self._line_buf = ""
                    self._suppressing_line = False
                continue

            self._line_buf += ch
            stripped = self._line_buf.lstrip()
            # 一旦当前行确认以 CANDIDATE: 开头，立即吞掉整行
            if stripped.startswith(CANDIDATE_PREFIX):
                self._suppressing_line = True
                if ch == "\n":
                    self._captured.append(self._line_buf.strip())
                    self._line_buf = ""
                    self._suppressing_line = False
                continue
            # 若仍可能是 CANDIDATE: 的前缀，暂缓释放；否则立刻流式透传！
            if stripped and CANDIDATE_PREFIX.startswith(stripped):
                continue
            out.append(self._line_buf)
            self._visible_parts.append(self._line_buf)
            self._line_buf = ""
        return "".join(out)

    def flush(self) -> tuple[str, dict | None, str]:
        """返回 (剩余可见文本, 解析出的首个候选dict或None, 完整可见回复)。"""
        rest = ""
        if self._line_buf:
            if self._suppressing_line or self._line_buf.lstrip().startswith(CANDIDATE_PREFIX):
                self._captured.append(self._line_buf.strip())
            else:
                rest = self._line_buf
                self._visible_parts.append(self._line_buf)
            self._line_buf = ""
            self._suppressing_line = False
        candidate = None
        for line in self._captured:
            _, cand = split_action_and_candidate(line)
            if cand is not None:
                candidate = cand
                break
        return rest, candidate, "".join(self._visible_parts).strip()


def is_fast_action_request(messages: list[dict]) -> bool:
    for msg in reversed(messages or ()):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return "[MODE: FAST_ACTION]" in content
        txt = "\n".join(
            item.get("text", "") for item in (content or ()) if item.get("type") == "text"
        )
        return "[MODE: FAST_ACTION]" in txt
    return False
