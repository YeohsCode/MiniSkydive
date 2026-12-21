"""Text-only planning and local input validation."""

import json
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..models.weights import BACKENDS, DEFAULT_OBSERVER

VERBS = (
    "CLICK",
    "DOUBLE_CLICK",
    "RIGHT_CLICK",
    "DRAG",
    "PRESS",
    "HOTKEY",
    "SCROLL",
    "TYPE",
    "WAIT",
    "DONE",
)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": list(VERBS)},
        "args": {"type": "string"},
        "evidence": {"type": "string"},
    },
    "required": ["action", "args", "evidence"],
}

# Retained for importing historical benchmark analysis modules.
RULES = "The legacy image planning protocol has been retired."


@dataclass(frozen=True)
class Config:
    mode: str = "stream"
    provider: str = "codex"
    model: str = "gpt-6.1-terra"
    observer: str = DEFAULT_OBSERVER
    codex_bin: str = ""
    codex_transport: str = "stdio"
    timeout_s: float = 60
    max_calls: int = 16

    @classmethod
    def read(cls, path, **overrides):
        data = tomllib.loads(path.read_text())["decision"] if path else {}
        data.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**data)

    def __post_init__(self):
        if (
            self.codex_transport != "stdio"
            or not isinstance(self.codex_bin, str)
            or not isinstance(self.model, str)
            or type(self.max_calls) is not int
            or type(self.timeout_s) not in (int, float)
        ):
            raise ValueError("Invalid decision configuration types")
        if self.observer not in BACKENDS:
            raise ValueError("Unknown local observer")
        if self.mode not in ("stream", "direct") or self.provider != "codex":
            raise ValueError("Invalid decision mode or provider")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,119}", self.model):
            raise ValueError("Invalid decision model")
        if not (0 < self.timeout_s <= 300 and 2 <= self.max_calls <= 1000):
            raise ValueError("Invalid decision limits")


@dataclass(frozen=True)
class Decision:
    action: str
    args: str
    evidence: str

    @classmethod
    def parse(cls, raw):
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or set(data) != set(SCHEMA["required"])
            or not all(isinstance(v, str) for v in data.values())
        ):
            raise ValueError("Invalid decision fields")
        d = cls(**data)
        if d.action not in VERBS or len(d.args) > 512 or len(d.evidence) > 1024:
            raise ValueError("Invalid decision")
        if d.action in ("DONE", "WAIT") and d.args:
            raise ValueError("Unexpected arguments")
        return d

    @property
    def command(self):
        return self.action + (" " + self.args if self.args else "")


class Planner:
    def __init__(self, config):
        self.config = config
        self.session = None
        self.usage = {}
        if config.mode != "stream":
            raise ValueError("The planner requires stream mode")
        from .codex_stdio import CodexStdio

        bundled = Path(
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        )
        self.binary = shutil.which(
            config.codex_bin or (str(bundled) if bundled.is_file() else "codex")
        )
        if not self.binary:
            raise RuntimeError("Set decision.codex_bin to an installed Codex CLI")
        self.session = CodexStdio(self.binary, config.model)

    async def close(self):
        await self.session.close()
