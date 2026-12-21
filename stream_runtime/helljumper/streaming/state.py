"""Queries and conditions against real, committed streaming model state."""

import asyncio
import json
import time
from collections import deque
from dataclasses import asdict, dataclass

from ..harness.control import consistent, observation_current, wait_preview
from ..harness.decision import Decision
from .backend import PROBE_QUESTION


@dataclass(frozen=True)
class StateReply:
    status: str
    question: str
    answer: str = ""
    generation: int = 0
    frame: int = 0
    pts_ms: int = 0
    age_ms: int = 0
    commit: int = 0
    page: int = 0
    additional_vision_calls: int = 0
    latency_ms: float = 0
    reason: str = ""
    callback_to_answer_ms: float | None = None

    def record(self):
        return asdict(self)


def parse_location(text):
    """Validate model output syntax only; this does not establish correctness."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or set(data) != {"found", "x", "y", "evidence"}:
        return None
    if type(data["found"]) is not bool or not isinstance(data["evidence"], str):
        return None
    if not data["found"] or not data["evidence"].strip():
        return None
    if any(type(data[k]) is not int or not 0 <= data[k] <= 1000 for k in ("x", "y")):
        return None
    return data


class VideoState:
    def __init__(self, backend, record, *, max_age_ms=2500, judge=None):
        self.backend, self.record = backend, record
        self.max_age_ms = max_age_ms
        self.latest = None
        self.received = 0
        self.frames = deque(maxlen=128)
        # Four seconds at the 4 FPS capture cadence covers the 2.5 s source-age
        # bound. Keeping older full-resolution images only consumes headroom.
        self.images = deque(maxlen=16)
        self.changed = asyncio.Event()
        self.judge = judge

    def update(self, snapshot):
        self.latest = snapshot
        self.received = time.monotonic()
        self.frames.append((snapshot.number, wait_preview(snapshot.pixels)))
        self.images.append(snapshot)
        self.changed.set()

    async def query(self, question, *, minimum_frame=None, timeout=3, after_ns=None):
        if not isinstance(question, str) or not 0 < len(question) <= 2000:
            raise ValueError("Expected a bounded cache question")
        if self.latest is None:
            return StateReply("unavailable", question, reason="no_capture")
        minimum = self.latest.number if minimum_frame is None else minimum_frame
        try:
            answer = await self.backend.query(question, minimum, timeout=timeout)
        except TimeoutError:
            result = StateReply("unavailable", question, reason="cache_timeout")
        else:
            age = self.latest.ms - answer["pts_ms"]
            callback_ns = answer.get("callback_ns")
            elapsed = (
                (time.monotonic_ns() - callback_ns) / 1e6
                if callback_ns is not None
                else None
            )
            current = (
                answer["generation"] == self.backend.command.generation
                and answer["additional_vision_calls"] == 0
                and answer["commit"] > 0
                and answer["frame"] >= minimum
                and (
                    after_ns is None
                    or (callback_ns is not None and callback_ns > after_ns)
                )
                and 0 <= age <= self.max_age_ms
                and (elapsed is None or 0 <= elapsed <= self.max_age_ms)
                and time.monotonic() - self.received <= 1.5
                and observation_current(
                    answer["frame"], self.frames, self.latest.pixels
                )
            )
            result = StateReply(
                "available"
                if current
                and answer["finish_reason"] == "eos"
                and answer["text"].strip()
                else "unavailable",
                question,
                answer["text"],
                answer["generation"],
                answer["frame"],
                answer["pts_ms"],
                age,
                answer["commit"],
                answer["page"],
                answer["additional_vision_calls"],
                answer["latency_ms"],
                ""
                if current
                and answer["finish_reason"] == "eos"
                and answer["text"].strip()
                else "stale_or_incomplete",
                elapsed,
            )
        self.record({"event": "state_query", **result.record()})
        return result

    async def wait(self, condition, *, timeout=8, minimum_frame=None, after_ns=None):
        if (
            not isinstance(condition, str)
            or not condition.strip()
            or len(condition) > 1000
        ):
            raise ValueError("Expected a bounded visible condition")
        if not 0 < timeout <= 30:
            raise ValueError("Condition wait must be bounded")
        if self.judge is None:
            self.record(
                {
                    "event": "condition",
                    "status": "unavailable",
                    "condition": condition,
                    "reason": "no_text_evidence_judge",
                }
            )
            return None
        deadline = time.monotonic() + timeout
        minimum = minimum_frame
        while time.monotonic() < deadline:
            result = await self.query(
                PROBE_QUESTION,
                minimum_frame=minimum,
                after_ns=after_ns,
                timeout=min(3, max(0.01, deadline - time.monotonic())),
            )
            answered_at = time.monotonic()
            confirmed = False
            if result.status == "available":
                try:
                    async with asyncio.timeout(max(0.01, deadline - time.monotonic())):
                        confirmed = await self.judge(condition, result)
                except TimeoutError:
                    break
            current = (
                self.latest
                and 0 <= self.latest.ms - result.pts_ms <= self.max_age_ms
                and (
                    result.callback_to_answer_ms is None
                    or result.callback_to_answer_ms
                    + 1000 * (time.monotonic() - answered_at)
                    <= self.max_age_ms
                )
                and observation_current(result.frame, self.frames, self.latest.pixels)
            )
            if confirmed and current and time.monotonic() - self.received <= 1.5:
                self.record(
                    {
                        "event": "condition",
                        "status": "text_evidence_confirmed",
                        "condition": condition,
                        "frame": result.frame,
                    }
                )
                return result
            minimum = max(result.frame + 1, self.latest.number if self.latest else 0)
            self.changed.clear()
            try:
                await asyncio.wait_for(
                    self.changed.wait(),
                    min(0.5, max(0.01, deadline - time.monotonic())),
                )
            except TimeoutError:
                pass
        self.record(
            {
                "event": "condition",
                "status": "unavailable",
                "condition": condition,
                "reason": "timeout_or_unknown",
            }
        )
        return None

    async def locate(self, target):
        reply = await self.query(
            "Locate this visible clickable target: "
            + target
            + ". Use the current screen only. "
            "Return one complete JSON object with exactly four keys: found (boolean), x (integer), "
            "y (integer), evidence (the actual visible label). x and y are the target's center, "
            "normalized 0..1000 from the top-left of the full captured window. "
            "If absent or ambiguous set found=false and explain in evidence. "
            "Include the closing brace. Do not output prose or example coordinates.",
            timeout=3,
        )
        point = parse_location(reply.answer) if reply.status == "available" else None
        if not point:
            self.record(
                {
                    "event": "locate",
                    "target": target,
                    "status": "unavailable",
                    "frame": reply.frame,
                }
            )
            return None
        original = next(
            (s for s in reversed(self.images) if s.number == reply.frame), None
        )
        command = Decision("CLICK", f"{point['x']} {point['y']}", point["evidence"])
        if original is None or not consistent(
            original.pixels, self.latest.pixels, command
        ):
            self.record(
                {
                    "event": "locate",
                    "target": target,
                    "status": "unavailable",
                    "reason": "target_changed",
                }
            )
            return None
        self.record(
            {
                "event": "locate",
                "target": target,
                "status": "model_located",
                "frame": reply.frame,
                **point,
            }
        )
        return command.command, original
