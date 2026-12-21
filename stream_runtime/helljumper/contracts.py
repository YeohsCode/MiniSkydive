from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Protocol

from PIL.Image import Image


@dataclass(frozen=True)
class Frame:
    frame: int
    pts_ms: int
    pixels: Image = field(repr=False)
    duration_ms: int = 0
    window: int = 0
    scale: float = 1.0
    discontinuity: str | None = None
    idle: bool = False
    callback_ns: int | None = None


@dataclass(frozen=True)
class VideoChunk:
    start_ms: int
    end_ms: int
    frames: tuple[Frame, ...]
    complete: bool
    reset: str | None = None


@dataclass(frozen=True)
class SessionConfig:
    session: str
    capacity: int = 4
    window_ms: int = 8000


@dataclass(frozen=True)
class UserCommand:
    generation: int
    text: str
    # Local harness configuration, never supplied by the observed screen.
    stream_system: str | None = field(default=None, repr=False)
    change_question: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class VisualEvent:
    session: str
    generation: int
    backend: str
    event: str
    window: int
    frame: int
    pts_ms: int
    start_ms: int
    end_ms: int
    metrics: dict = field(default_factory=dict)
    raw: str | None = field(default=None, repr=False)
    target: str | None = None
    bbox_norm: tuple[float, float, float, float] | None = None
    comparison: dict | None = field(default=None, repr=False)

    def record(self, include_text=False):
        hidden = set() if include_text else {"raw", "comparison"}
        return {
            k: v for k, v in vars(self).items() if k not in hidden and v is not None
        }


class StreamingBackend(Protocol):
    async def start(self, config: SessionConfig) -> None: ...
    async def append(self, chunk: VideoChunk) -> None: ...
    async def instruct(self, command: UserCommand) -> None: ...
    def events(self) -> AsyncIterator[VisualEvent]: ...
    async def cancel(self, generation: int) -> None: ...
    async def close(self) -> None: ...
