"""Local owner of the private desktop and its interruptible decision session."""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

from storage import PROJECT, verify
from stream_decision.controls import parse
from .decision import operate
from .device import APPS, BROWSER, CALCULATOR, Device
from .weights import LocalWeights


def jpeg(pixels):
    buf = io.BytesIO()
    pixels.resize((960, 600)).save(buf, format="JPEG", quality=78)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def failures(exc):
    if isinstance(exc, BaseExceptionGroup):
        for child in exc.exceptions:
            yield from failures(child)
    else:
        yield type(exc).__name__


class Desktop:
    def __init__(self, send, config):
        self.send = send
        self.config = config
        self.device = None
        self.visible = False
        self.job = None
        self.last_shown = None
        self.shown_id = None
        self.preview_lock = asyncio.Lock()
        self.detail = "正在准备独立桌面…"

    def state(self, detail=None):
        if detail is not None:
            self.detail = detail
        d = self.device
        self.send(
            "state",
            detail=self.detail,
            ready=bool(d and d.ready),
            running=self.job is not None,
            active=(d.app or "") if d else "",
            apps=sorted(d.selected) if d else [],
            hasFile=bool(d and d.file),
            cloud=self.config.modelbest,
            warm=bool(d and d.weights),
        )

    def log(self, event, **fields):
        if event == "dispatch":
            self.send("action", **{k: fields[k] for k in ("verb", "frame", "x", "y") if k in fields})
        elif event == "engine":
            self.state("正在读取独立桌面的视频")
        elif event == "veto":
            self.state("画面已变化，已拦下旧指令")
        elif event == "observation_error" and self.job:
            self.job.cancel()

    async def publish(self, *, settle=False):
        """Send a recent frame before acknowledging a switch or manual edit.

        The normal preview loop may still be encoding the old surface. Serialize
        both writers so its JPEG cannot replace the new input reference.
        """
        async with self.preview_lock:
            if not self.visible:
                return
            view = self.device.current()
            if settle:
                self.last_shown = self.shown_id = None
                # Give short window or selection animations a chance to finish.
                # Continuously changing views retain the ordinary stale-input check.
                for _ in range(4):
                    await asyncio.sleep(0.08)
                    newer = self.device.current()
                    stable = newer.pixels is view.pixels or newer.pixels == view.pixels
                    view = newer
                    if stable:
                        break
            elif self.last_shown is view.pixels or self.last_shown == view.pixels:
                return
            data = await asyncio.to_thread(jpeg, view.pixels)
            if self.visible and self.send("preview", frame=view.frame, image=data):
                self.last_shown = view.pixels
                self.shown_id = view.frame

    async def preview(self):
        while True:
            if self.visible:
                try:
                    await self.publish()
                except RuntimeError:
                    if self.last_shown is not None:
                        self.last_shown = self.shown_id = None
                        self.send("paused")
                    await asyncio.sleep(0.25)
                    continue
            else:
                self.last_shown = None
            await asyncio.sleep(0.12)

    async def interrupt(self):
        """Invalidate new inputs before draining the one already inside the guest."""
        self.device.generation += 1
        self.device.observer = None
        job, self.job = self.job, None
        if job:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            if self.device.ready:
                try:
                    await self.device.after(time.monotonic_ns())
                except (TimeoutError, RuntimeError):
                    self.state("已打断，正在等待新的工作区画面")
                    return
        self.device.observer = None
        self.state("已打断，旧指令已作废" if job else "等待指令")

    async def run_goal(self, text, generation):
        start = time.monotonic()
        try:
            result = await operate(self.device, text, generation, self.config)
            status = {
                "claimed": "模型报告完成，请检查结果",
                "escalated": "模型需要帮助",
                "saved": "模型报告完成，文稿与磁盘一致",
                "modified": "文稿有未保存的修改",
                "source_mismatch": "原文核对失败，已拦下替换，请检查画面",
                "uncertain": "未能确认保存状态，请检查",
                "unconfirmed": "模型没有确认完成，请检查结果",
                "protection": "已拦截超出范围的操作",
                "decision_limit": "达到操作上限",
                "repeated": "模型重复操作，已停止",
            }.get(result, "操作已停止")
        except asyncio.CancelledError:
            if not self.device.observation_error:
                raise
            status = "任务已停止，视频读取失败"
        except TimeoutError:
            status = "任务超时，已停止"
        except Exception as exc:
            status = "任务已停止 · " + ", ".join(sorted(set(failures(exc))))
        finally:
            self.device.observation_error = None
        if generation == self.device.generation:
            self.job = None
            self.state(f"{status} · {time.monotonic() - start:.1f} 秒")

    async def command(self, msg):
        op = msg.get("op")
        if op == "visible":
            self.visible = msg.get("show") is True
            if not self.visible:
                self.last_shown = None
                self.shown_id = None
            return
        if op == "interrupt":
            await self.interrupt()
            return
        d = self.device
        if op in ("add", "remove", "submit", "export"):
            await self.interrupt()
        if op == "add":
            bundle = msg.get("bundle")
            await d.launch(bundle, msg.get("data"))
            await self.publish(settle=True)
            self.state("已切到 " + APPS[bundle] if bundle in APPS else "已加入独立实例，可点击、滚动和导航")
        elif op == "remove":
            await d.remove(msg.get("bundle"))
            self.state("已移出。原应用和来宾中的副本均保留")
        elif op == "submit":
            if d.app not in d.selected:
                raise ValueError("请先选择应用")
            if not self.config.modelbest and not self.config.model_dir:
                raise ValueError("请先配置 VISION_GGUF_HOME")
            text = msg.get("text")
            if not isinstance(text, str) or not text.strip() or len(text.encode()) > 2048:
                raise ValueError("指令不能为空或超过 2048 字节")
            self.job = asyncio.create_task(self.run_goal(text, d.generation))
            self.state("正在启动模型")
        elif op == "export":
            if not self.visible:
                raise ValueError("请显示工作区后导出")
            self.send("export", data=await d.export())
            self.state("已读出保存的副本，请选择存放位置")
        elif op == "manual":
            if not self.visible or d.app not in d.selected or self.job:
                raise ValueError("请先打断任务并选择应用")
            view = d.current()
            if (
                type(msg.get("frame")) is not int
                or msg["frame"] != self.shown_id
                or self.last_shown is None
                or self.last_shown != view.pixels
            ):
                raise ValueError("画面已变化，请重新操作")
            line = msg.get("command")
            if not isinstance(line, str):
                raise ValueError("无效指令")
            # Only a user action in this panel may copy from these apps.
            manual_keys = {BROWSER: ("cmd+c", "cmd+a"), CALCULATOR: ("cmd+c",)}
            cmd = parse(
                line,
                {"app": APPS.get(d.app, "Generic"), "id": "manual"},
                additional_keys=manual_keys.get(d.app, ("cmd+c",)),
            )
            if not cmd or cmd.verb not in {"click", "double_click", "scroll", "press", "type", "hotkey"}:
                raise ValueError("此输入暂不支持")
            await d.execute(cmd, view)
            await self.publish(settle=True)
            self.state("已送到独立桌面")
        else:
            raise ValueError("未知操作")

    async def serve(self, parts, receive):
        self.device = Device(*parts, self.log)
        if getattr(self.config, "keep_warm", False) and not self.config.modelbest:
            self.device.weights = LocalWeights(self.config.model_dir)
        async with asyncio.TaskGroup() as group:
            source = group.create_task(self.device.live())
            await self.device.after(0)
            preview = group.create_task(self.preview())
            self.state("拖入应用，或从左侧选择")
            try:
                while True:
                    msg = await receive()
                    if not msg or msg.get("op") == "quit":
                        break
                    try:
                        await self.command(msg)
                    except Exception as exc:
                        # Guest errors may contain document content. Never forward them.
                        self.state(
                            str(exc)
                            if type(exc) is ValueError and str(exc)[:1].isascii() is False
                            else "操作未完成，请检查应用、权限或画面"
                        )
            finally:
                try:
                    await self.interrupt()
                finally:
                    preview.cancel()
                    source.cancel()
                    if self.device.weights:
                        await self.device.weights.close()


async def start(config):
    # The native panel owns this subprocess. Only these two pipes connect
    # them. Keep library diagnostics off the channel used for UI messages.
    channel = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    from machine import guest

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=131072)
    incoming, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    outgoing, _ = await loop.connect_write_pipe(asyncio.Protocol, channel)

    def send(kind, **values):
        if outgoing.is_closing() or (kind == "preview" and outgoing.get_write_buffer_size()):
            return False
        outgoing.write((json.dumps(dict(kind=kind, **values), ensure_ascii=False) + "\n").encode())
        return True

    async def receive():
        line = await reader.readline()
        return json.loads(line) if line else None

    desktop = Desktop(send, config)
    desktop.state()
    try:
        verify()
        root = PROJECT / "runs/stream-decision"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root, prefix="desk-") as folder:
            session = guest(Path(folder), private_desktop=True)
            opening = asyncio.create_task(asyncio.to_thread(session.__enter__))
            try:
                parts = await asyncio.shield(opening)
                await asyncio.to_thread(parts[0].controller.verify_input)
                if not reader.at_eof():
                    await desktop.serve(parts, receive)
            finally:
                await asyncio.gather(opening, return_exceptions=True)
                if not opening.cancelled() and opening.exception() is None:
                    await asyncio.to_thread(session.__exit__, None, None, None)
    except Exception as exc:
        detail = "无法继续独立桌面，未接管本机 · " + ", ".join(sorted(set(failures(exc))))
        if isinstance(exc, BlockingIOError):
            detail = "已有一个独立桌面在使用，请从菜单栏进入"
        send("error", detail=detail)
        print("Workspace stopped:", *failures(exc), flush=True)
        raise SystemExit(1) from None
    finally:
        outgoing.close()
        incoming.close()


async def main(config):
    parent = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, parent.cancel)
    try:
        await start(config)
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--model-dir", type=Path, default=os.environ.get("VISION_GGUF_HOME") or None)
    p.add_argument(
        "--keep-warm",
        action="store_true",
        help="Keep local weights for up to 30 idle seconds. Clear context per task.",
    )
    p.add_argument(
        "--modelbest", action="store_true", help="Send guest video and task text to paid ModelBest FC 5.5"
    )
    p.add_argument("--interface", help="macOS network interface for the ModelBest connection only")
    p.add_argument("--ipv4", help="Verified network address of api.modelbest.cn")
    args = p.parse_args()
    if args.keep_warm and (args.modelbest or not args.model_dir):
        p.error("--keep-warm requires a local model")
    if bool(args.interface) != bool(args.ipv4) or (args.ipv4 and not args.modelbest):
        p.error("Route options require --modelbest and both --interface and --ipv4")
    os.umask(0o077)
    asyncio.run(main(args))
