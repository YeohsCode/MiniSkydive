"""A session-only macOS display. No emulator, app activation or pointer warp."""

import asyncio

import AppKit as A
import Quartz as Q


def bounds(display):
    r = Q.CGDisplayBounds(display)
    return tuple(map(int, (*r.origin, *r.size)))


def screens():
    err, ids, count = Q.CGGetActiveDisplayList(64, None, None)
    if err or not count:
        raise RuntimeError("无法核对显示器")
    return {i: bounds(i) for i in ids[:count]}


class Display:
    def __init__(self):
        self.handle = None
        self.id = None

    async def start(self):
        self.base = screens()
        self.main = Q.CGMainDisplayID()
        spec = Q.CGVirtualDisplayDescriptor.alloc().init()
        spec.setQueue_(A.NSOperationQueue.mainQueue().underlyingQueue())
        spec.setName_("MiniSkydive")
        spec.setVendorID_(0x4D53)
        spec.setProductID_(0x4453)
        spec.setSerialNum_(17273)
        spec.setMaxPixelsWide_(1440)
        spec.setMaxPixelsHigh_(900)
        spec.setSizeInMillimeters_((344, 215))
        self.handle = Q.CGVirtualDisplay.alloc().initWithDescriptor_(spec)
        if not self.handle:
            raise RuntimeError("无法创建扩展屏")
        self.id = int(self.handle.displayID())
        options = Q.CGVirtualDisplaySettings.alloc().init()
        options.setHiDPI_(0)
        options.setModes_([Q.CGVirtualDisplayMode.alloc().initWithWidth_height_refreshRate_(1440, 900, 60.0)])
        if not self.handle.applySettings_(options):
            raise RuntimeError("无法设置扩展屏")
        for _ in range(40):
            await asyncio.sleep(0.1)
            if self.id in screens() and bounds(self.id)[2:] == (1440, 900):
                break
        self.rect = bounds(self.id)
        self.validate()
        # Keep the display at the outside corner, away from long shared edges.
        left = min(x for x, y, w, h in self.base.values())
        bottom = max(y + h for x, y, w, h in self.base.values() if x == left)
        err, conf = Q.CGBeginDisplayConfiguration(None)
        if err:
            raise RuntimeError("无法布置扩展屏")
        if Q.CGConfigureDisplayOrigin(conf, self.id, left - 1440, bottom):
            Q.CGCancelDisplayConfiguration(conf)
            raise RuntimeError("扩展屏位置不可用")
        if Q.CGCompleteDisplayConfiguration(conf, Q.kCGConfigureForSession):
            raise RuntimeError("本次显示布局未生效")
        await asyncio.sleep(0.45)
        self.rect = bounds(self.id)
        self.validate()
        if self.rect[:2] != (left - 1440, bottom):
            raise RuntimeError("系统未保留角落布局")

    def validate(self):
        actual = screens()
        if (
            self.main != Q.CGMainDisplayID()
            or self.id in self.base
            or actual.pop(self.id, None) != self.rect
            or self.rect[2:] != (1440, 900)
            or actual != self.base
            or Q.CGDisplayIsInMirrorSet(self.id)
        ):
            raise RuntimeError("显示器布局变化，停止工作区")

    def close(self):
        self.handle = None
