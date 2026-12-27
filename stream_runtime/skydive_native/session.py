"""A local single-user display and selected live windows. One serial command pipe."""

import argparse
import asyncio
import base64
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import sys

import ApplicationServices as AX
import Quartz as Q
from stream_decision.controls import Protected
from skydive_desk.weights import LocalWeights
from .display import Display
from .engine import Channel, command
from .windows import Input, Target


def preview(pixels):
    data = io.BytesIO()
    pixels.resize((960, 600)).save(data, "JPEG", quality=82)
    return base64.b64encode(data.getvalue()).decode()


def explanation(error):
    if isinstance(error, BaseExceptionGroup):
        return explanation(error.exceptions[0])
    if isinstance(error, Protected) and not str(error).isascii():
        return str(error)
    return "操作已停止，请核对窗口及权限 · " + type(error).__name__


class Session:
    def __init__(self, config, send):
        self.config, self.send = config, send
        self.display = Display()
        self.keyboard = Input()
        self.targets = {}
        self.channel = self.job = self.source = self.shown = None
        self.visible = False
        self.weights = LocalWeights(config.model_dir) if config.keep_warm else None

    def state(self, detail):
        self.send(
            "state",
            ready=True,
            active=self.channel.target.bundle if self.channel else "",
            apps=list(self.targets),
            running=self.job is not None,
            detail=detail,
            warm=self.weights is not None,
            native=True,
        )

    def log(self, event, **kw):
        if event == "posted":
            pos = kw.get("point")
            self.send("action", verb=kw["verb"], **(dict(x=pos[0], y=pos[1]) if pos else {}))

    async def interrupt(self):
        job, self.job = self.job, None
        if self.channel:
            self.channel.generation += 1
        if job:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def detach(self):
        await self.interrupt()
        self.shown = None
        self.channel = None
        if self.source:
            self.source.cancel()
            await asyncio.gather(self.source, return_exceptions=True)
            self.source = None
        self.send("paused")

    async def show_frames(self):
        while True:
            await asyncio.sleep(0.12)
            c = self.channel
            if not c:
                continue
            if c.safety_stop.is_set():
                # Never tear down a different channel while a switch is pending.
                self.shown = None
                self.channel = None
                self.send("paused")
                self.state(explanation(c.failure) if c.failure else "画面已停止")
                continue
            if self.visible and c.latest and (not self.shown or self.shown.pixels != c.latest.pixels):
                view = c.latest
                data = await asyncio.to_thread(preview, view.pixels)
                if self.visible and c is self.channel and not c.safety_stop.is_set():
                    if self.send("preview", frame=view.callback_ns, image=data):
                        self.shown = view

    async def decide(self, c, text):
        try:
            result = await c.run(text, self.config, self.weights)
            detail = "模型报告完成，请核对窗口" if result == "claimed" else "任务停止 · " + result
        except asyncio.CancelledError:
            detail = "已打断"
        except Exception as exc:
            detail = explanation(exc)
        if self.job is asyncio.current_task():
            self.job = None
            self.state(detail)

    async def handle(self, msg):
        op = msg.get("op")
        if op == "visible":
            self.visible = msg.get("show") is True
            self.shown = None
            return
        if op == "interrupt":
            await self.interrupt()
            self.state("已打断")
            return
        if op in ("add", "remove"):
            bundle = msg.get("bundle")
            if not isinstance(bundle, str) or msg.get("data") is not None:
                raise Protected("仅支持已打开的应用窗口")
            await self.interrupt()
            if op == "remove":
                if bundle not in self.targets:
                    raise Protected("该窗口已移出")
                if self.channel and self.channel.target.bundle == bundle:
                    await self.detach()
                target = self.targets.pop(bundle)
                try:
                    target.restore()
                except Exception as exc:
                    raise Protected("已撤销操作权限，但无法还原窗口位置") from exc
                self.state("已移出窗口")
                return
            await self.detach()
            if bundle not in self.targets:
                self.targets[bundle] = await Target.join(bundle, self.display)
            target = self.targets[bundle]
            target.verify(self.display)
            self.channel = c = Channel(self.display, target, self.keyboard, self.log)
            self.source = asyncio.create_task(c.live())
            await c.after(0)
            self.state("已连接本机窗口 · " + bundle)
            return
        c = self.channel
        if not c or c.target.bundle != msg.get("bundle"):
            raise Protected("请重新选择窗口")
        if op == "submit":
            text = msg.get("text")
            if not isinstance(text, str) or not 0 < len(text.strip().encode()) <= 2048:
                raise Protected("请输入简短任务")
            await self.interrupt()
            if self.channel is not c:
                raise Protected("窗口已变更")
            c.current()
            self.job = asyncio.create_task(self.decide(c, text))
            self.state("本地模型正在查看窗口")
        elif op == "manual":
            frame = c.current()
            if (
                not self.visible
                or self.job
                or not self.shown
                or msg.get("frame") != self.shown.callback_ns
                or self.shown.pixels != frame.pixels
            ):
                raise Protected("请先打断并核对当前画面")
            action = command(msg.get("command"), c.target.bundle, True)
            if not action or action.verb not in {"click", "scroll", "press", "type"}:
                raise Protected("不支持此操作")
            await c.execute(action, frame)
            self.state("操作已发送，请查看新画面")
        else:
            raise Protected("未知操作")

    async def run(self, reader):
        if not AX.AXIsProcessTrusted() or not Q.CGPreflightScreenCaptureAccess():
            raise Protected("需要本机的辅助功能与屏幕录制授权")
        try:
            await self.display.start()
            self.state("从访达拖入正在运行的应用，或选择左侧应用")
            ui = asyncio.create_task(self.show_frames())
            try:
                while line := await reader.readline():
                    msg = json.loads(line)
                    if msg.get("op") == "quit":
                        break
                    try:
                        await self.handle(msg)
                    except Exception as exc:
                        self.state(explanation(exc))
            finally:
                ui.cancel()
                await asyncio.gather(ui, return_exceptions=True)
        finally:
            await self.detach()
            for t in self.targets.values():
                try:
                    t.restore()
                except Exception:
                    self.send("error", detail="有窗口未能还原，请检查布局")
            self.keyboard.clip = ""
            self.display.close()
            if self.weights:
                await self.weights.close()


async def main(config):
    loop = asyncio.get_running_loop()
    lock = Path(__file__).resolve().parents[2] / "runs/stream-decision/native.lock"
    reader = asyncio.StreamReader()
    incoming, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    outgoing, _ = await loop.connect_write_pipe(asyncio.Protocol, sys.stdout.buffer)

    def send(kind, **data):
        if outgoing.is_closing() or (kind == "preview" and outgoing.get_write_buffer_size()):
            return False
        outgoing.write((json.dumps(dict(kind=kind, **data), ensure_ascii=False) + "\n").encode())
        return True

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, asyncio.current_task().cancel)
    try:
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_NB | fcntl.LOCK_EX)
            await Session(config, send).run(reader)
    except Exception as e:
        send("error", detail=explanation(e))
    finally:
        incoming.close()
        outgoing.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--model-dir", type=Path, default=os.environ.get("VISION_GGUF_HOME") or None)
    p.add_argument("--keep-warm", action="store_true")
    asyncio.run(main(p.parse_args()))
