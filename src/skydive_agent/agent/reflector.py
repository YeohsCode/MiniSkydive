"""Post-action JSON reflector sharing the session history with the fast model."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..actions.bash_tool import BashExecResult
from ..context.history_store import HistoryRecallResult
from ..context.memory import SharedKVCacheMemory32K
from ..llm.client import DualModeLLM, LLMCallResult
from ..types import ActionResult, ReflectionDecision, ScreenFrame, format_ts
from .json_fields import unique_fields

_JSON_OBJ = re.compile(r"\{.*\}", re.S)


def _extract_json_dict(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        obj = json.loads(text, object_pairs_hook=unique_fields)
    except json.JSONDecodeError:
        m = _JSON_OBJ.search(text)
        if not m:
            raise ValueError(f"reflection did not return JSON: {raw[:200]!r}") from None
        obj = json.loads(m.group(0), object_pairs_hook=unique_fields)
    if not isinstance(obj, dict):
        raise ValueError("reflection JSON must be an object")
    return obj


def parse_reflection_json(raw: str) -> ReflectionDecision:
    obj = _extract_json_dict(raw)
    if "need_continue" in obj and "should_continue" not in obj:
        obj["should_continue"] = obj.pop("need_continue")
    if "next_step" in obj and "next_action_plan" not in obj:
        obj["next_action_plan"] = obj.pop("next_step")
    decision = ReflectionDecision.model_validate(obj, strict=True)
    if decision.task_completed and decision.should_continue:
        raise ValueError("Conflicting reflection verdicts")
    return decision


@dataclass
class ProactiveStateCleanup:
    resolved_items: list[str]
    remaining_active_watches: list[str]
    should_keep_watching: bool
    elapsed_ms: float = 0.0


def parse_proactive_cleanup_json(raw: str) -> ProactiveStateCleanup:
    obj = _extract_json_dict(raw)
    as_list = lambda v: [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else ([v.strip()] if isinstance(v, str) and v.strip() else [])
    resolved = as_list(obj.get("resolved_items") or obj.get("completed_items"))
    remaining = as_list(obj.get("remaining_active_watches") or obj.get("remaining_tasks") or obj.get("active_watches"))
    keep = bool(obj["should_keep_watching"]) if "should_keep_watching" in obj else (True if remaining else not bool(obj.get("task_completed", True)))
    return ProactiveStateCleanup(resolved_items=resolved, remaining_active_watches=remaining, should_keep_watching=keep)


@dataclass
class ReflectionReport:
    decision: ReflectionDecision
    raw_content: str
    reasoning_content: str
    elapsed_ms: float
    usage: dict[str, Any]
    messages_sent: int
    evicted_before_call: bool


class PostActionReflector:
    def __init__(self, llm: DualModeLLM):
        self.llm = llm

    async def evaluate(
        self,
        *,
        goal: str,
        step: int,
        action_results: list[ActionResult],
        memory: SharedKVCacheMemory32K,
        post_action_frame: ScreenFrame | None,
        history_path: str,
        loop_note: str = "",
        history_bounds: tuple[str, str] | None = None,
        session_index: str = "",
        frame_warning: str = "",
        stage_frames: list[ScreenFrame] | None = None,
        allow_slow_bash: bool = False,
        decision_guard: Callable[[ReflectionDecision], ReflectionDecision] | None = None,
    ) -> ReflectionReport:
        executed = "\n".join(
            f"- [{format_ts(r.finished_at)}] {r.command.raw} -> {'ok' if r.ok else 'error: ' + (r.error or 'unknown')}"
            for r in action_results
        ) or "- (no commands executed)"

        frame_note = (
            f"Post-action screenshot seq={post_action_frame.seq} ({post_action_frame.width}x{post_action_frame.height} px; "
            f"use pixel coordinates X in 0..{post_action_frame.width}, Y in 0..{post_action_frame.height}) "
            f"captured at {post_action_frame.ts_str} (saved in {history_path})."
            if post_action_frame is not None
            else f"No new screenshot attached (full history archived in {history_path})."
        )
        if frame_warning:
            frame_note = f"{frame_note}\n{frame_warning.strip()}"
        if stage_frames:
            frame_note += "\nPreceding stage frames in order: " + ", ".join(str(frame.seq) for frame in stage_frames) + ". Check each result. The final image is the current screen."
        bounds_note = session_index
        if not bounds_note and history_bounds is not None:
            bounds_note = f"Archived history time range: {history_bounds[0]} .. {history_bounds[1]}"
        if bounds_note:
            bounds_note = (
                f"\n{bounds_note}\n"
                "Only request recall_history if the goal needs past information missing from this context. "
                "For current desktop work use the latest screen and recent actions."
            )
        if allow_slow_bash:
            bounds_note += "\nFor requested local inspection only, you can use `run_bash <cmd>`."
        loop_block = f"\nWARNING: {loop_note}\n" if loop_note else "\n"
        reflect_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"Completed step: {step}\n"
            f"Actions executed:\n{executed}\n"
            f"{frame_note}"
            f"{bounds_note}"
            f"{loop_block}"
            "Critically verify from the screenshot whether the ENTIRE goal (including visual quality and completeness) is truly achieved. "
            "If work remains, give a concrete next_action_plan grounded in the latest screen. "
            "Return strict JSON with exact keys: task_completed, should_continue, next_action_plan."
        )
        return await self._run_reflect_turn(
            decision_guard=decision_guard,
            prompt=reflect_prompt,
            memory=memory,
            frame=stage_frames[0] if stage_frames else post_action_frame,
            extra_frames=[*stage_frames[1:], post_action_frame] if stage_frames and post_action_frame else None,
            tag_prefix=f"reflect_step_{step}",
        )

    async def evaluate_with_recall(
        self,
        *,
        goal: str,
        step: int,
        memory: SharedKVCacheMemory32K,
        recalled: HistoryRecallResult,
        history_path: str,
        recall_index: int = 1,
        current_frame: ScreenFrame | None = None,
        decision_guard: Callable[[ReflectionDecision], ReflectionDecision] | None = None,
    ) -> ReflectionReport:
        """Feed recalled past actions AND screenshots from a requested interval back to the slow model."""
        frames = list(recalled.frames)
        screen_note = "Recalled images are historical. Do not use them as evidence of the current UI."
        if current_frame is not None:
            # A follow-up FAST_ACTION may reuse this turn without any new
            # attachment if the UI stays still. Keep the live basis last.
            if not frames or frames[-1].jpeg_bytes != current_frame.jpeg_bytes:
                frames.append(current_frame)
            else:
                frames[-1] = current_frame
            screen_note = (
                f"The final image is the latest observed screen, seq={current_frame.seq} "
                f"at {current_frame.ts_str}. All preceding recalled images are historical. "
                "Ground desktop actions and verification in the final image."
            )
        recall_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[RECALLED HISTORY FROM {history_path}]\n"
            f"{recalled.format_text()}\n"
            f"{screen_note}\n"
            "Use the requested history to answer the user or provide the next step. "
            "Keep reasoning concise and emit strict JSON immediately with exact keys: task_completed, should_continue, next_action_plan."
        )
        primary = frames[0] if frames else None
        extras = frames[1:] or None
        return await self._run_reflect_turn(
            decision_guard=decision_guard,
            prompt=recall_prompt,
            memory=memory,
            frame=primary,
            extra_frames=extras,
            tag_prefix=f"reflect_recall_{recall_index}_step_{step}",
        )

    async def evaluate_with_bash(
        self,
        *,
        goal: str,
        step: int,
        memory: SharedKVCacheMemory32K,
        bash_result: BashExecResult,
        tool_index: int = 1,
        decision_guard: Callable[[ReflectionDecision], ReflectionDecision] | None = None,
    ) -> ReflectionReport:
        """Feed slow-model bash stdout/stderr/exit_code back into the shared append-only memory."""
        bash_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[BASH TOOL RESULT]\n"
            f"{bash_result.format_text()}\n"
            "Use the command result above to decide whether the goal is now complete, invoke another `run_bash ...` / `recall_history ...`, "
            "or provide the next concrete action plan (including `say \"...\"` if the user needs the result shown on screen). "
            "Return strict JSON with exact keys: task_completed, should_continue, next_action_plan."
        )
        return await self._run_reflect_turn(
            decision_guard=decision_guard,
            prompt=bash_prompt,
            memory=memory,
            frame=None,
            extra_frames=None,
            tag_prefix=f"reflect_bash_{tool_index}_step_{step}",
        )

    async def cleanup_proactive_state(
        self,
        *,
        spoken_summary: str,
        current_watches: list[str],
        memory: SharedKVCacheMemory32K,
        step: int = 1,
    ) -> ProactiveStateCleanup:
        """Low-think System 2 cleanup after a proactive alert: drop only resolved items, keep outer watches."""
        watch_block = "\n".join(f"- {w}" for w in current_watches) or "(infer active monitoring/nested tasks from conversation)"
        prompt = (
            f"[MODE: LOW_THINK_STATE_CLEANUP]\nTimestamp: {format_ts()}\n"
            f"Proactive alert just delivered:\n{spoken_summary}\nPreviously tracked watches:\n{watch_block}\n"
            "1. Put ONLY the specific alert/request JUST fulfilled into `resolved_items`.\n"
            "2. Keep EVERY OTHER unfinished outer/nested user request or narration rule verbatim in `remaining_active_watches`.\n"
            "3. Set `should_keep_watching` to true iff at least one unfinished watch remains.\n"
            "Return strict JSON ONLY with keys: resolved_items, remaining_active_watches, should_keep_watching."
        )
        memory.append_user(prompt, frame=None, tag=f"state_cleanup_step_{step}_prompt")
        try:
            res: LLMCallResult = await self.llm.reflect_low_thinking(memory.messages())
        except BaseException:
            fallback = {"resolved_items": [], "remaining_active_watches": list(current_watches), "should_keep_watching": bool(current_watches)}
            memory.append_assistant(json.dumps(fallback, ensure_ascii=False), tag=f"state_cleanup_step_{step}_interrupted")
            raise
        memory.record_usage(res.usage)
        try:
            cleanup = parse_proactive_cleanup_json(res.content)
        except Exception:
            cleanup = ProactiveStateCleanup([], list(current_watches), bool(current_watches))
        cleanup.elapsed_ms = res.elapsed_ms
        reply = res.content.strip() or json.dumps(
            {"resolved_items": cleanup.resolved_items, "remaining_active_watches": cleanup.remaining_active_watches, "should_keep_watching": cleanup.should_keep_watching},
            ensure_ascii=False,
        )
        memory.append_assistant(reply, tag=f"state_cleanup_step_{step}_reply")
        return cleanup

    async def _run_reflect_turn(
        self,
        *,
        prompt: str,
        memory: SharedKVCacheMemory32K,
        frame: ScreenFrame | None,
        extra_frames: list[ScreenFrame] | None,
        tag_prefix: str,
        decision_guard: Callable[[ReflectionDecision], ReflectionDecision] | None = None,
    ) -> ReflectionReport:
        # Image pruning and history rollover may shorten the reusable prefix.
        evicted = memory.append_user(
            prompt,
            frame=frame,
            extra_frames=extra_frames,
            tag=f"{tag_prefix}_prompt",
        )
        if memory.cfg.recent_image_limit > 0:
            memory.prune_old_images(keep_recent_frames=memory.cfg.recent_image_limit)
        messages = memory.messages()
        try:
            res: LLMCallResult = await self.llm.reflect_low_thinking(messages)
        except BaseException as exc:
            # Preserve alternation without assigning a transport failure to the user.
            interrupted_json = json.dumps(
                {
                    "task_completed": False,
                    "should_continue": False,
                    "next_action_plan": "interrupted by user" if isinstance(exc, asyncio.CancelledError) else "review failed",
                }
            )
            memory.append_assistant(interrupted_json, tag=f"{tag_prefix}_interrupted")
            raise
        memory.record_usage(res.usage)

        try:
            decision = parse_reflection_json(res.content)
        except Exception as exc:
            if not res.content.strip() and res.reasoning_content:
                decision = ReflectionDecision(
                    task_completed=False,
                    should_continue=True,
                    next_action_plan="Inspect the latest live screenshot directly and execute the immediate next action now.",
                )
            else:
                decision = ReflectionDecision(
                    task_completed=False,
                    should_continue=False,
                    next_action_plan=f"invalid reflection JSON: {exc}",
                )

        # Preserve the original prefix when accepted. A rejected completion
        # must not silently survive as a successful action in later history.
        raw = res.content.strip() or decision.model_dump_json()
        accepted = decision_guard(decision) if decision_guard else decision
        memory.append_assistant(
            raw if accepted == decision else accepted.model_dump_json(), tag=f"{tag_prefix}_reply"
        )

        return ReflectionReport(
            decision=accepted,
            raw_content=raw,
            reasoning_content=res.reasoning_content,
            elapsed_ms=res.elapsed_ms,
            usage=res.usage,
            messages_sent=len(messages),
            evicted_before_call=evicted,
        )
