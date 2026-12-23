"""路线 B 流式候选提示词与 SSE 行级分离器。"""

from __future__ import annotations

import json
import re
from typing import AsyncIterator

from protocol import CANDIDATE_PREFIX, split_action_and_candidate

CANDIDATE_PROMPT = (
    "\n[Speculative Next-Step Protocol]\n"
    "Output exactly ONE executable action line first (unchanged protocol).\n"
    "Optionally, on a SECOND line only when you can safely prepare one single next "
    "step that does NOT guess unknown coordinates or user-unspoken values, append:\n"
    'CANDIDATE: {"candidate_id":"<unique_id>","action_raw":"<single action line>",'
    '"precondition":{"app_frontmost":"<App>","window_title_contains":"<substr>",'
    '"requires_focus":true|false,"focus_role":"AXTextField"|"AXTextArea"|null,'
    '"min_change_since_basis":0.02|null,"require_no_modal":true},'
    '"expected_feedback":"<visible result>","ttl_ms":5000,'
    '"risk":"safe_nav"|"safe_focus"|"reversible_edit"|"wait_probe"}\n'
    "Rules: never propose CANDIDATE for done, say, escalate, delete, send, publish, "
    "pay, login, or multi-step sequences. Use only verifiable preconditions. "
    "If the next step depends on unknown coordinates or visual reading, omit CANDIDATE."
)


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
