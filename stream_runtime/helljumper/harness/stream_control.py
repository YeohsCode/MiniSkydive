"""Continuous video state -> persistent text plans -> guarded real input.

No screenshot is sent to the planner. All visual queries use committed cache.
"""

import asyncio
import time
from dataclasses import asdict

from ..models.weights import DEFAULT_OBSERVER, MINICPM
from ..streaming.state import VideoState
from .control import consistent, visible_change
from .decision import Decision
from .plan import plan_state

# Initial orientation must also work on screens without inputs or open menus.
# The planner can follow up with LOOK on this same cache.
ORIENTATION = (
    "Quote up to six short visible headings or control labels from the current screen. "
    "Use only text you can read. If unreadable, answer UNKNOWN."
)

INPUT_KINDS = {"CLICK", "TYPE", "PRESS", "HOTKEY", "SCROLL"}


def completion_allowed(receipts):
    """Receipt invariant, not a judgment that the user's goal was achieved."""
    inputs = [r for r in receipts if r.get("kind") in INPUT_KINDS]
    return (
        bool(inputs)
        and all(
            r.get("status") == "model_confirmed" and r.get("posted") is True
            for r in inputs
            if r.get("posted") is True
        )
        and any(r.get("posted") is True for r in inputs)
        and inputs[-1].get("status") == "model_confirmed"
    )


class StreamControl:
    def __init__(self, planner, goal, record, observer, *, start_only=False):
        if observer is None or observer.name not in (DEFAULT_OBSERVER, MINICPM):
            raise ValueError("Stream control requires the real streaming cache")
        if planner.session is None:
            raise ValueError("Stream control requires persistent Codex stdio planning")
        self.planner, self.goal, self.record = planner, goal, record
        self.config, self.observer = planner.config, observer
        self.state = VideoState(observer, record, judge=self.verify_condition)
        self.calls = 0
        self.grounding_failures = 0
        self.history = []
        self.start_only = start_only
        self.pending = None
        self.floor = 0
        self.task_number = 0
        self.begin(goal)

    def begin(self, goal):
        """A new instruction replaces the planning thread, not the video stream."""
        self.goal = goal
        self.task_number += 1
        self.goal_thread = None
        self.grounding_failures = 0
        self.history.clear()
        self.key = f"stream:{self.observer.config.session}:{self.observer.command.generation}:{self.task_number}"

    def invalidate(self, minimum_frame, reason):
        # A pixel change can fence off an old action. Only the actual video
        # model updates the page and produces the replacement evidence.
        self.floor = max(self.floor, minimum_frame)
        if self.pending:
            frame, task = self.pending
            if frame < self.floor and not task.done() and not task.cancelling():
                self.record(
                    {
                        "event": "plan_interrupted",
                        "reason": reason,
                        "frame": frame,
                        "minimum_frame": self.floor,
                        "call": self.calls,
                        "time_ns": time.monotonic_ns(),
                    }
                )
                task.cancel()

    async def request(self, context, evidence):
        if (
            evidence.frame < self.floor
            or evidence.generation != self.observer.command.generation
            or evidence.additional_vision_calls
        ):
            return None
        self.calls += 1
        self.record(
            {
                "event": "plan_requested",
                "call": self.calls,
                "frame": evidence.frame,
                "commit": evidence.commit,
                "task": self.task_number,
                "goal_included": "goal" in context,
                "time_ns": time.monotonic_ns(),
            }
        )
        task = asyncio.create_task(plan_state(self.planner, context, self.key))
        self.pending = evidence.frame, task
        try:
            result = await task
            if evidence.frame >= self.floor:
                return result
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling() or evidence.frame >= self.floor:
                raise
        finally:
            self.pending = None
        return None

    async def verify_condition(self, condition, evidence):
        if self.calls >= self.config.max_calls:
            return None
        began = time.monotonic_ns()
        result = await self.request(
            {
                "request_type": "verify_condition",
                "condition": condition,
                "video_state": evidence.record(),
            },
            evidence,
        )
        if result is None:
            return False
        steps, raw = result
        confirmed = steps[0].kind == "CONFIRMED"
        self.record(
            {
                "event": "condition_judgment",
                "call": self.calls,
                "condition": condition,
                "evidence_frame": evidence.frame,
                "confirmed": confirmed,
                "raw": raw,
                "transport": self.planner.session.last_call,
                "usage": self.planner.usage,
                "latency_ms": (time.monotonic_ns() - began) / 1e6,
            }
        )
        return confirmed

    def update(self, snapshot):
        self.state.update(snapshot)
        previews = self.state.frames
        if len(previews) > 1 and visible_change(previews[-2][1], previews[-1][1]):
            self.invalidate(snapshot.number, "visible_change")

    def observe(self, event):
        if event.generation != self.observer.command.generation:
            return
        metrics = event.metrics
        if metrics.get("dropped"):
            self.invalidate(event.frame + 1, "backpressure")
        elif metrics.get("reset"):
            self.invalidate(event.frame, "stream_reset")
            self.record(
                {
                    "event": "stream_reset",
                    "frame": event.frame,
                    "reason": metrics["reset"],
                }
            )
        elif metrics.get("page_refresh"):
            self.invalidate(event.frame, "page_refresh")

    async def _new_capture(self, after):
        while self.state.latest is None or self.state.latest.number <= after:
            self.state.changed.clear()
            await self.state.changed.wait()
        return self.state.latest

    async def run(self, send):
        await self._new_capture(-1)
        failures = 0
        while self.calls < self.config.max_calls:
            state = await self.state.query(ORIENTATION, timeout=4)
            if (
                state.status != "available"
                or state.frame < self.floor
                or state.answer.strip().upper().rstrip(".") == "UNKNOWN"
            ):
                failures += 1
                if failures >= 3:
                    self.record(
                        {
                            "event": "stream_unavailable",
                            "reason": state.reason or "unknown_or_changed",
                        }
                    )
                    await send(self.state.latest, "UNAVAILABLE")
                    return
                await self._new_capture(self.state.latest.number)
                continue
            failures = 0
            context = {
                "goal": self.goal,
                "platform": "macOS",
                "video_state": state.record(),
                "receipts": self.history[-8:],
                "screen_size": list(self.state.latest.pixels.size),
            }
            if self.goal_thread and self.goal_thread == self.planner.session.thread_id:
                context.pop("goal")
            began = time.monotonic_ns()
            result = await self.request(context, state)
            if result is None:
                continue
            self.goal_thread = self.planner.session.thread_id
            steps, raw = result
            basis = state.frame
            self.record(
                {
                    "event": "state_plan",
                    "call": self.calls,
                    "frame": state.frame,
                    "request_ns": began,
                    "reply_ns": time.monotonic_ns(),
                    "latency_ms": (time.monotonic_ns() - began) / 1e6,
                    "transport": self.planner.session.last_call,
                    "usage": self.planner.usage,
                    "steps": [asdict(step) for step in steps],
                    "raw": raw,
                }
            )
            if self.start_only:
                await send(self.state.latest, "STARTED")
                return
            for step in steps:
                if basis < self.floor:
                    break
                if step.kind == "STOP":
                    self.record(
                        {
                            "event": "task_stopped",
                            "reason": step.text,
                            "completed": False,
                        }
                    )
                    await send(self.state.latest, "UNAVAILABLE")
                    return
                if step.kind == "LOOK":
                    reply = await self.state.query(step.text)
                    self.history.append({"kind": "LOOK", "result": reply.record()})
                    break
                if step.kind in ("WAIT", "DONE"):
                    if step.kind == "DONE" and not completion_allowed(self.history):
                        self.record(
                            {
                                "event": "completion_rejected",
                                "reason": "no_confirmed_input_or_unresolved_failure",
                            }
                        )
                        self.history.append(
                            {
                                "kind": "DONE",
                                "status": "rejected",
                                "reason": "no_confirmed_input_or_unresolved_failure",
                            }
                        )
                        break
                    reply = await self.state.wait(
                        step.expect, minimum_frame=self.state.latest.number
                    )
                    self.history.append(
                        {
                            "kind": step.kind,
                            "status": "model_confirmed" if reply else "unavailable",
                        }
                    )
                    if step.kind == "DONE" and reply:
                        second = await self.state.wait(
                            step.expect, minimum_frame=reply.frame + 1
                        )
                        if second:
                            await send(self.state.latest, "DONE")
                            return
                    break
                if step.kind == "CLICK":
                    located = await self.state.locate(step.target)
                    if located is None:
                        self.grounding_failures += 1
                        self.history.append(
                            {
                                "kind": "CLICK",
                                "target": step.target,
                                "status": "unavailable",
                            }
                        )
                        if self.grounding_failures >= 2:
                            self.record(
                                {
                                    "event": "task_stopped",
                                    "reason": "grounding_unavailable_twice",
                                    "completed": False,
                                }
                            )
                            await send(self.state.latest, "UNAVAILABLE")
                            return
                        break
                    self.grounding_failures = 0
                    command, original = located
                else:
                    # Inputs after a preceding action are gated by its actual
                    # visible postcondition. A first text/key step additionally
                    # requires current evidence of its intended focused control.
                    if step.kind in ("TYPE", "PRESS", "HOTKEY") and (
                        not step.target
                        or not await self.state.wait(
                            step.target + " is visibly focused", timeout=4
                        )
                    ):
                        self.history.append(
                            {"kind": step.kind, "status": "focus_unverified"}
                        )
                        break
                    original = self.state.latest
                    command = step.kind + " " + step.text
                if basis < self.floor:
                    break
                current = self.state.latest
                verb, _, args = command.partition(" ")
                if time.monotonic() - self.state.received > 1.5 or not consistent(
                    original.pixels, current.pixels, Decision(verb, args, "")
                ):
                    self.history.append({"kind": step.kind, "status": "target_changed"})
                    break
                posting_ns = time.monotonic_ns()
                result = await send(current, command)
                receipt = {
                    "kind": step.kind,
                    "status": result,
                    "frame": current.number,
                    "posted": result in ("input_posted", "executed"),
                }
                self.history.append(receipt)
                if result not in ("input_posted", "executed"):
                    break
                confirmation = await self.state.wait(
                    step.expect,
                    minimum_frame=self.state.latest.number + 1,
                    after_ns=time.monotonic_ns(),
                    changed_after_ns=posting_ns,
                )
                receipt["confirmation"] = (
                    confirmation.record() if confirmation else None
                )
                receipt["status"] = (
                    "model_confirmed" if confirmation else "unverified_input"
                )
                self.record({"event": "input_confirmation", **receipt})
                if confirmation is None:
                    await send(self.state.latest, "UNAVAILABLE")
                    return
                basis = confirmation.frame
            if self.calls < self.config.max_calls and self.state.latest.number <= basis:
                await self._new_capture(basis)
        await send(self.state.latest, None)
