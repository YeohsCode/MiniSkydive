"""Isolated planner process with optional task-scoped persistent conversations."""

import asyncio
import json
import os
import tempfile
import time
import tomllib
from pathlib import Path


def isolated_flags():
    flags = ["-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0"]
    for name in (
        "apps",
        "shell_tool",
        "plugins",
        "computer_use",
        "hooks",
        "memories",
        "multi_agent",
    ):
        flags.extend(["--disable", name])
    # The app server has no --ignore-user-config. Disable configured MCP servers
    # for this child only. Never pass their commands, URLs or secrets on argv.
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    config = home / "config.toml"
    if config.is_file():
        for name in tomllib.loads(config.read_text()).get("mcp_servers", {}):
            if not name.replace("-", "").replace("_", "").isalnum():
                raise ValueError("Unsupported MCP server name")
            flags.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    return flags


def require_text_input(content):
    if not content or any(
        set(item) != {"type", "text"}
        or item["type"] != "text"
        or not isinstance(item["text"], str)
        for item in content
    ):
        raise ValueError("This Codex state adapter accepts text only")


class CodexStdio:
    def __init__(self, binary, model):
        self.binary, self.model = binary, model
        self.proc = self.temp = None
        self.on_turn_started = None
        self.seq = 0
        self.usage = {}
        self.thread_id = self.thread_key = None
        self.turns = 0

    async def close(self):
        self.thread_id = self.thread_key = None
        self.turns = 0
        if self.proc:
            if self.proc.returncode is None:
                self.proc.kill()
            await self.proc.communicate()
            self.proc = None
        if self.temp:
            self.temp.cleanup()
            self.temp = None

    async def send(self, message):
        if message.get("method") == "turn/start":
            require_text_input(message["params"]["input"])
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    async def receive(self):
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError(
                "Codex app-server disconnected. Check CLI version and model access."
            )
        msg = json.loads(line)
        if "id" in msg and "method" in msg:
            raise RuntimeError("Unexpected Codex server request. Action cancelled.")
        return msg

    async def request(self, method, params):
        self.seq += 1
        await self.send({"id": self.seq, "method": method, "params": params})
        while True:
            msg = await self.receive()
            if msg.get("id") == self.seq:
                if "error" in msg:
                    code = msg["error"].get("code")
                    raise RuntimeError(f"Codex {method} failed ({code})")
                return msg["result"]

    async def start(self):
        self.temp = tempfile.TemporaryDirectory(prefix="hj-planner-")
        self.proc = await asyncio.create_subprocess_exec(
            self.binary,
            "app-server",
            "--stdio",
            *isolated_flags(),
            cwd=self.temp.name,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=32 * 1024**2,
        )
        await self.request(
            "initialize", {"clientInfo": {"name": "helljumper", "version": "0.1.0"}}
        )
        await self.send({"method": "initialized"})

    async def _ensure_thread(self, rules, schema, session_key):
        if not self.proc:
            await self.start()
        key = (session_key, rules, json.dumps(schema, sort_keys=True))
        if self.thread_id is None or self.thread_key != key:
            if self.thread_id:
                await self.request("thread/unsubscribe", {"threadId": self.thread_id})
            thread = await self.request(
                "thread/start",
                {
                    "model": self.model,
                    "sandbox": "read-only",
                    "approvalPolicy": "never",
                    "baseInstructions": rules,
                    "ephemeral": True,
                    "cwd": self.temp.name,
                },
            )
            if thread["model"] != self.model:
                raise RuntimeError("Codex returned a different decision model")
            self.reported_model = thread["model"]
            self.thread_id, self.thread_key, self.turns = (
                thread["thread"]["id"],
                key,
                0,
            )

    async def prepare(self, rules, schema, *, session_key=None):
        """Open an empty thread without sending a turn. Serialize with complete()."""
        try:
            if self.thread_id and self.turns:
                raise RuntimeError("Cannot prepare an active conversation")
            await self._ensure_thread(rules, schema, session_key)
        except BaseException:
            await self.close()
            raise

    async def complete(self, context, rules, schema, *, session_key=None):
        """A state-only task session has no image input and reuses its thread."""
        try:
            persistent = session_key is not None
            self.usage = {}
            await self._ensure_thread(rules, schema, session_key)
            tid = self.thread_id
            content = [
                {"type": "text", "text": json.dumps(context, ensure_ascii=False)}
            ]
            result = await self.request(
                "turn/start",
                {
                    "threadId": tid,
                    "effort": "low",
                    "outputSchema": schema,
                    "input": content,
                },
            )
            turn_id = result["turn"]["id"]
            inputs = {
                "reported_model": self.reported_model,
                "image_inputs": sum(item["type"] == "image" for item in content),
                "input_types": [item["type"] for item in content],
            }
            if self.on_turn_started:
                self.on_turn_started(
                    {"event": "turn_started", "time_ns": time.monotonic_ns(), **inputs}
                )
            answer = None
            while True:
                message = await self.receive()
                p = message.get("params") or {}
                if p.get("threadId") != tid or p.get("turnId", turn_id) != turn_id:
                    continue
                method = message.get("method")
                if method == "thread/tokenUsage/updated":
                    self.usage = p["tokenUsage"]["last"]
                elif method == "item/completed" and p["item"]["type"] == "agentMessage":
                    answer = p["item"]["text"]
                elif method == "turn/completed" and p["turn"]["id"] == turn_id:
                    if p["turn"]["status"] != "completed" or not answer:
                        raise RuntimeError(
                            "Codex returned no completed decision. Check model access."
                        )
                    break
            self.turns += 1
            self.last_call = {
                "thread_id": tid,
                **inputs,
                "turn_id": turn_id,
                "session_turn": self.turns,
                "persistent": persistent,
            }
            if not persistent:
                await self.request("thread/unsubscribe", {"threadId": tid})
                self.thread_id = self.thread_key = None
            return answer
        except BaseException:
            await self.close()
            raise
