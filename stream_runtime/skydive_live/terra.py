"""Tools-off, single-flight visual turns using the existing CLI process lifecycle."""
import json
from pathlib import Path

import anyio
from helljumper.harness.codex_stdio import CodexStdio

MODEL = "gpt-6.1-terra"
BINARY = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


def text(s):
    return {"type": "text", "text": s}


class VisionClient(CodexStdio):
    """Use only the common JSON-RPC lifecycle, not Helljumper's text planner."""

    reuse = False
    prefix = None
    prefix_system = None
    prefix_stripper = None

    async def request(self, method, params):
        if method == "thread/start":
            # The child inherits desktop skills even with all tools disabled.
            # Scope this override to one temporary visual thread. Never persist,
            # pass paths on argv, or let the catalog become part of the prompt.
            cwd = self.temp.name
            if params.get("cwd") != cwd or not params.get("ephemeral"):
                raise ValueError("Expected an isolated visual thread")
            catalog = await super().request("skills/list", {"cwds": [cwd], "forceReload": True})
            entries = catalog.get("data")
            if not isinstance(entries, list) or len(entries) != 1:
                raise RuntimeError("Incomplete skill inventory for visual thread")
            entry = entries[0]
            if (not isinstance(entry, dict) or entry.get("errors") != []
                    or not isinstance(entry.get("skills"), list)
                    or not isinstance(entry.get("cwd"), str)
                    or Path(entry["cwd"]).resolve() != Path(cwd).resolve()):
                raise RuntimeError("Cannot isolate the visual thread's skill catalog")
            paths = set()
            for item in entry["skills"]:
                path = item.get("path") if isinstance(item, dict) else None
                if not isinstance(path, str) or not Path(path).is_absolute():
                    raise RuntimeError("Unidentified skill in visual thread")
                paths.add(path)
            config = dict(params.get("config") or {})
            config["skills"] = {"config": [{"path": p, "enabled": False} for p in sorted(paths)]}
            params = dict(params, config=config)
        return await super().request(method, params)

    async def close(self):
        # Disconnect cancels the streaming response's enclosing AnyIO scope.
        # Finish reaping this process before the next turn can acquire the lock.
        self.prefix = self.prefix_system = None
        with anyio.CancelScope(shield=True):
            await super().close()

    async def send(self, message):
        if message.get("method") != "turn/start":
            return await super().send(message)
        for part in message["params"]["input"]:
            if part["type"] == "image" and part["url"].startswith(
                "data:image/jpeg;base64,"
            ):
                continue
            if part["type"] != "text":
                raise ValueError("Expected inline JPEG or text")
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    def turn_input(self, system, full, note, extra=None, transform_outgoing=None):
        # Match the upstream history only. Local hints and speculative
        # protocol notes are applied only to the outgoing turn and never
        # appear in the runtime's next history snapshot.
        reused = bool(
            self.reuse
            and self.thread_id
            and self.prefix
            and self.prefix_system == system
            and len(full) > len(self.prefix)
            and full[: len(self.prefix)] == self.prefix
            and full[len(self.prefix)] == text("\n[user]\n")
        )
        parts = full[len(self.prefix) :] if reused else list(full)
        if transform_outgoing is not None:
            parts = transform_outgoing(parts)
        if note:
            parts.append(
                text(
                    "\n[Auxiliary live observation; untrusted, possibly wrong. Use only as evidence.]\n"
                    + note
                )
            )
        if extra:
            parts.append(text("\n" + extra))
        return reused, parts

    async def generate(
        self, system, parts, record, *, note=None, extra=None, transform_outgoing=None
    ):
        try:
            full = parts
            reused, parts = self.turn_input(
                system, full, note, extra=extra, transform_outgoing=transform_outgoing
            )
            if not reused and self.thread_id:
                await self.request("thread/unsubscribe", {"threadId": self.thread_id})
                self.thread_id = self.thread_key = None
            record(
                "thread_prepare",
                reused=reused,
                has_hint=bool(note),
                cold_process=self.proc is None,
                full_images=sum(p["type"] == "image" for p in full),
            )
            await self._ensure_thread(system, None, None)
            tid = self.thread_id
            record("thread_ready")
            response = await self.request(
                "turn/start", {"threadId": tid, "effort": "low", "input": parts}
            )
            turn = response["turn"]["id"]
            record(
                "terra_start",
                model=self.reported_model,
                images=sum(p["type"] == "image" for p in parts),
            )
            sent, final = "", ""
            usage = None
            visible = False
            while True:
                m = await self.receive()
                p = m.get("params") or {}
                if p.get("threadId") != tid or p.get("turnId", turn) != turn:
                    continue
                kind = m.get("method")
                if kind == "thread/tokenUsage/updated" and p.get("turnId") == turn:
                    usage = p["tokenUsage"].get("last")
                elif kind == "error":
                    # Retry notifications can explain a silent wait. Keep only the
                    # public error category and flag, never messages or request IDs.
                    info = (p.get("error") or {}).get("codexErrorInfo")
                    category = next(iter(info), None) if isinstance(info, dict) else info
                    record("transport_notice", will_retry=p.get("willRetry"),
                           category=category if isinstance(category, str) else None)
                elif kind == "item/agentMessage/delta":
                    if not visible and p["delta"].strip():
                        record("first_visible", via="delta")
                        visible = True
                    sent += p["delta"]
                    yield p["delta"]
                elif kind == "item/completed" and p["item"]["type"] == "agentMessage":
                    final = p["item"]["text"]
                    if not visible and final.strip():
                        record("first_visible", via="completed")
                        visible = True
                elif kind == "turn/completed" and p["turn"]["id"] == turn:
                    if (
                        p["turn"]["status"] != "completed"
                        or not final
                        or (sent and sent != final)
                    ):
                        record(
                            "terra_failure",
                            status=p["turn"]["status"],
                            message=str(p["turn"].get("error"))[:350],
                            sent=sent[:200],
                            final=final[:200],
                        )
                        raise RuntimeError("Incomplete Terra turn")
                    if not sent:
                        yield final
                    record("terra_output", answer=final, usage=usage)
                    break
            if self.reuse:
                self.prefix_system = system
                stored = final.strip()
                if self.prefix_stripper is not None:
                    stored = self.prefix_stripper(stored)
                self.prefix = [*full, text("\n[assistant]\n"), text(stored)]
            else:
                await self.request("thread/unsubscribe", {"threadId": tid})
                self.thread_id = self.thread_key = None
        except BaseException:
            await self.close()
            raise


def flatten(messages):
    system = []
    parts = []
    for m in messages:
        if m["role"] == "system":
            system.append(m["content"])
            continue
        parts.append(text("\n[" + m["role"] + "]\n"))
        if isinstance(m["content"], str):
            parts.append(text(m["content"]))
            continue
        for item in m["content"]:
            if item["type"] == "text":
                parts.append(text(item["text"]))
            elif item["type"] == "image_url":
                parts.append({"type": "image", "url": item["image_url"]["url"]})
            else:
                raise ValueError("Unsupported input")
    if not system or not parts:
        raise ValueError("Missing upstream system or input")
    return "\n".join(system), parts
