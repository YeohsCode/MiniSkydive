"""Mirror an isolated Chrome renderer into a nonactivating macOS panel."""
import asyncio
import base64
import io
import json
import os
import signal
import tempfile
from urllib.parse import urlencode

import AppKit
from PIL import Image


class ChromeMirror:
    def __init__(self, screen, image_source):
        self.screen = screen
        self.image_source = image_source
        self.profile = tempfile.TemporaryDirectory(prefix="miniskydive-solo-", ignore_cleanup_errors=True)
        self.pid = self.writer = self.reader = self.transport = self.worker = self.panel = None
        self.session = None
        self.serial = 0
        self.frame = asyncio.Event()
        self.content = asyncio.Event()
        self.navigation = None
        self.navigated = False
        self.replies = {}
        self.loaded = asyncio.Event()
        self.document_ready = asyncio.Event()
        self.pixels = None

    def send(self, method, params=None):
        self.serial += 1
        message = {"id": self.serial, "method": method, "params": params or {}}
        if self.session:
            message["sessionId"] = self.session
        os.write(self.writer, json.dumps(message).encode() + b"\0")
        return self.serial

    async def receive(self):
        return json.loads((await self.reader.readuntil(b"\0"))[:-1])

    async def request(self, method, params=None):
        ident = self.send(method, params)
        if self.worker:
            self.replies[ident] = asyncio.get_running_loop().create_future()
            try:
                return await asyncio.wait_for(self.replies[ident], 8)
            finally:
                self.replies.pop(ident, None)
        while True:
            message = await self.receive()
            if message.get("id") == ident:
                if "error" in message:
                    raise RuntimeError("chrome_request_failed:" + method)
                return message["result"]

    async def render(self, view):
        while True:
            message = await self.receive()
            reply = self.replies.get(message.get("id"))
            if reply is not None and not reply.done():
                if "error" in message:
                    reply.set_exception(RuntimeError("chrome_request_failed"))
                else:
                    reply.set_result(message["result"])
            elif message.get("method") == "Page.loadEventFired":
                self.loaded.set()
            elif message.get("method") == "Page.domContentEventFired":
                self.document_ready.set()
            elif message.get("method") == "Page.screencastFrame":
                params = message["params"]
                self.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                data = base64.b64decode(params["data"])
                image = AppKit.NSImage.alloc().initWithData_(AppKit.NSData.dataWithBytes_length_(data, len(data)))
                if image is None:
                    raise RuntimeError("invalid_chrome_frame")
                view.setImage_(image)
                self.panel.display()
                self.pixels = data
                self.frame.set()
                if self.navigated:
                    with Image.open(io.BytesIO(data)) as pixels:
                        histogram = pixels.convert("L").resize((160, 90)).histogram()
                    if max(histogram) < 0.95 * 160 * 90:
                        self.content.set()
            elif message.get("error") or message.get("result", {}).get("errorText"):
                raise RuntimeError("chrome_navigation_failed")
            elif self.navigation is not None and message.get("id") == self.navigation:
                self.navigated = True

    async def start(self):
        binary = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        args = [binary, "--headless=new", "--remote-debugging-pipe", "--no-first-run", "--disable-sync",
                "--no-default-browser-check", "--window-size=1280,720", f"--user-data-dir={self.profile.name}", "about:blank"]
        env = {key: os.environ[key] for key in ("HOME", "PATH", "TMPDIR", "USER", "LANG") if key in os.environ}
        outgoing, self.writer = os.pipe()
        incoming, response = os.pipe()
        try:
            self.pid = os.posix_spawn(binary, args, env, file_actions=[
                (os.POSIX_SPAWN_DUP2, outgoing, 3), (os.POSIX_SPAWN_DUP2, response, 4),
                (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
            ])
        finally:
            os.close(outgoing)
            os.close(response)
        self.reader = asyncio.StreamReader(limit=8 * 1024 * 1024)
        self.transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(self.reader), os.fdopen(incoming, "rb"))
        targets = await self.request("Target.getTargets")
        pages = [item for item in targets["targetInfos"] if item["type"] == "page"]
        if len(pages) != 1:
            raise RuntimeError("ambiguous_chrome_target")
        result = await self.request("Target.attachToTarget", {"targetId": pages[0]["targetId"], "flatten": True})
        self.session = result["sessionId"]
        await self.request("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 720,
                                                                 "deviceScaleFactor": 1, "mobile": False})
        await self.request("Page.enable")
        area = self.screen.visibleFrame()
        origin = (area.origin.x + (area.size.width - 1280) / 2, area.origin.y + (area.size.height - 720) / 2)
        panel = self.panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            (origin, (1280, 720)), AppKit.NSWindowStyleMaskNonactivatingPanel | AppKit.NSWindowStyleMaskBorderless,
            AppKit.NSBackingStoreBuffered, False)
        panel.setTitle_("MiniSkydive · Chrome · Private")
        panel.setReleasedWhenClosed_(False)
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        view = AppKit.NSImageView.alloc().initWithFrame_(((0, 0), (1280, 720)))
        panel.setContentView_(view)
        panel.setFrameOrigin_(origin)
        if panel.screen() != self.screen:
            raise RuntimeError("chrome_display_mismatch")
        panel.orderFrontRegardless()
        self.worker = asyncio.create_task(self.render(view))
        self.send("Page.startScreencast", {"format": "jpeg", "quality": 88, "maxWidth": 1280, "maxHeight": 720})
        await self.frame.wait()

    async def navigate(self, url, *, wait_images=True):
        self.loaded.clear()
        self.document_ready.clear()
        self.frame.clear()
        result = await self.request("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise RuntimeError("chrome_navigation_failed")
        await asyncio.wait_for((self.loaded if wait_images else self.document_ready).wait(), 18)
        await asyncio.wait_for(self.frame.wait(), 4)
        await asyncio.sleep(0.35)

    async def search(self, query):
        self.content.clear()
        self.navigated = False
        if self.image_source == "commons":
            url = "https://commons.wikimedia.org/wiki/Special:MediaSearch?" + urlencode({"type": "image", "search": query})
        elif self.image_source == "google":
            url = "https://www.google.com/search?" + urlencode({"tbm": "isch", "q": query})
        else:
            raise ValueError("unknown_image_source")
        self.navigation = self.send("Page.navigate", {"url": url})
        await self.content.wait()

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        if self.panel:
            self.panel.close()
        if self.transport:
            self.transport.close()
        if self.writer is not None:
            os.close(self.writer)
        if self.pid:
            for _ in range(40):
                if os.waitpid(self.pid, os.WNOHANG)[0]:
                    break
                await asyncio.sleep(0.05)
            else:
                os.kill(self.pid, signal.SIGTERM)
                await asyncio.to_thread(os.waitpid, self.pid, 0)
        self.profile.cleanup()
