"""Admission of streamed commands within one fast decision."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass

from ..types import ActionCommand, ActionResult

BatchGuard = Callable[[ActionCommand, int, list[ActionResult]], Awaitable[str | None] | str | None]
OVERLAYS = frozenset({"pen", "marker", "label", "caption", "clear"})
_NON_INPUT = OVERLAYS | {"say", "noop", "done", "escalate"}


@dataclass
class BatchTurn:
    """A guard can reject the next command. It cannot generate or execute one."""

    limit: int
    guard: BatchGuard | None
    timeout_s: float
    failure: str = ""

    async def check_next(self, cmd: ActionCommand, results: list[ActionResult]) -> str:
        if not results:
            return ""
        if not results[-1].ok:
            return "previous_action_failed"
        verbs = {r.command.verb for r in results}
        if cmd.verb in OVERLAYS and verbs <= OVERLAYS:
            return ""
        if cmd.verb == "done" and verbs <= OVERLAYS | {"say"}:
            return ""
        if cmd.verb in _NON_INPUT or verbs & _NON_INPUT:
            return "separate_turn_required"
        if self.guard is None:
            return "batch_guard_unavailable"
        if len(results) >= self.limit:
            return "batch_limit"
        # The callback reads already available evidence. Never sleep to give a
        # detector time to catch up, or use a timeout as permission to dispatch.
        try:
            # A synchronous probe can outlive its deadline in a worker. Give it
            # its own copy, including the command's mutable args. The live queue
            # and the intent checks stay on the event loop.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.timeout_s
            async with asyncio.timeout_at(deadline):
                args = deepcopy(cmd), len(results), deepcopy(results)
                if inspect.iscoroutinefunction(self.guard):
                    reason = self.guard(*args)
                else:
                    reason = await asyncio.to_thread(self.guard, *args)
                if inspect.isawaitable(reason):
                    reason = await reason
            if loop.time() >= deadline:
                return "batch_guard_timeout"
        except TimeoutError:
            return "batch_guard_timeout"
        except Exception as exc:  # noqa: BLE001 - a failed guard must stop dispatch
            return f"batch_guard_error:{type(exc).__name__}"
        if reason is not None and not isinstance(reason, str):
            return "invalid_guard_response"
        return reason or ""
