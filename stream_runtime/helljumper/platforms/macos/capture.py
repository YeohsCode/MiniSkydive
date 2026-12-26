"""Read-only ScreenCaptureKit adapter. Import only for live capture on macOS."""

import asyncio
import os
import queue
import time

import CoreMedia as CM
import Foundation
import objc
import Quartz as Q
import ScreenCaptureKit as SC
from PIL import Image

from helljumper.contracts import Frame


class HJStreamSink(
    Foundation.NSObject,
    protocols=[
        objc.protocolNamed("SCStreamOutput"),
        objc.protocolNamed("SCStreamDelegate"),
    ],
):
    def stream_didOutputSampleBuffer_ofType_(self, stream, sample, kind):
        if kind != SC.SCStreamOutputTypeScreen or not CM.CMSampleBufferIsValid(sample):
            return
        callback_ns = time.monotonic_ns()
        image = CM.CMSampleBufferGetImageBuffer(sample)
        attachments = CM.CMSampleBufferGetSampleAttachmentsArray(sample, False)
        status = attachments[0].get(SC.SCStreamFrameInfoStatus) if attachments else None
        if status == SC.SCFrameStatusIdle:
            self.stats["idle_callbacks"] += 1
            image = None
        elif status != SC.SCFrameStatusComplete or image is None:
            self.stats["incomplete_buffers"] += 1
            self.drops += 1
            return
        else:
            self.stats["complete_callbacks"] += 1
        pts = CM.CMSampleBufferGetPresentationTimeStamp(sample)
        try:
            self.buffers.put_nowait((image, pts, self.drops, callback_ns))
        except queue.Full:
            self.stats["capture_queue_full"] += 1
            # A lost idle notification loses timing only. A complete frame is
            # the only way to re-establish the image after a real gap.
            if image is None:
                self.stats["idle_discarded"] += 1
                return
            # Keep the newest complete image, even when Chrome subsequently
            # emits only idle callbacks. Report every discarded image as a gap.
            while True:
                try:
                    older, *_ = self.buffers.get_nowait()
                except queue.Empty:
                    break
                if older is None:
                    self.stats["idle_discarded"] += 1
                else:
                    self.stats["complete_discarded"] += 1
                    self.drops += 1
            self.buffers.put_nowait((image, pts, self.drops, callback_ns))

    def stream_didStopWithError_(self, stream, error):
        self.failure = str(error)


def rgb(buffer):
    if Q.CVPixelBufferGetPixelFormatType(buffer) != Q.kCVPixelFormatType_32BGRA:
        raise ValueError("Unsupported pixel format")
    flag = Q.kCVPixelBufferLock_ReadOnly
    if Q.CVPixelBufferLockBaseAddress(buffer, flag) != 0:
        raise RuntimeError("CVPixelBuffer lock failed")
    try:
        w, h = Q.CVPixelBufferGetWidth(buffer), Q.CVPixelBufferGetHeight(buffer)
        stride = Q.CVPixelBufferGetBytesPerRow(buffer)
        if stride < w * 4 or w * h == 0:
            raise ValueError("Invalid pixel buffer dimensions")
        data = Q.CVPixelBufferGetBaseAddress(buffer).as_buffer(stride * h)
        return Image.frombytes("RGB", (w, h), data, "raw", "BGRX", stride, 1)
    finally:
        Q.CVPixelBufferUnlockBaseAddress(buffer, flag)


async def call(register):
    loop = asyncio.get_running_loop()
    result = loop.create_future()

    def finish(value, error):
        if not result.done():
            if error:
                result.set_exception(RuntimeError(str(error)))
            else:
                result.set_result(value)

    def callback(*args):
        loop.call_soon_threadsafe(finish, args[0] if len(args) > 1 else None, args[-1])

    register(callback)
    return await asyncio.wait_for(result, 10)


async def capture(
    fps,
    window=None,
    *,
    max_width=1280,
    region=None,
    capture_fps=None,
    stats=None,
    queue_capacity=3,
    workspace_pid=None,
):
    if workspace_pid is not None and (type(workspace_pid) is not int or workspace_pid <= 0
                                      or type(window) is not int or window <= 0 or region is not None):
        raise ValueError("Private capture requires a pinned guest process and window")
    if type(queue_capacity) is not int or queue_capacity < 1:
        raise ValueError("Invalid capture queue capacity")
    if not Q.CGPreflightScreenCaptureAccess():
        raise PermissionError(
            "Screen Recording denied. Use watch --fixture quote or grant access in System Settings."
        )
    # Establish the WindowServer connection before creating a window-only filter.
    main_display = Q.CGMainDisplayID()
    content = await call(
        lambda cb: (
            SC.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                workspace_pid is None, True, cb
            )
        )
    )
    if window is not None:
        target = next((w for w in content.windows() if w.windowID() == window), None)
        if target is None:
            raise ValueError("Selected window unavailable")
        if workspace_pid is not None:
            owner = target.owningApplication()
            if (owner is None or owner.processID() != workspace_pid
                    or target.windowLayer() >= Q.CGWindowLevelForKey(Q.kCGDesktopWindowLevelKey)
                    or tuple(target.frame().size) != (1280, 800)):
                raise ValueError("Private surface identity mismatch")
        filt = SC.SCContentFilter.alloc().initWithDesktopIndependentWindow_(target)
        w, h = target.frame().size
    else:
        display = next(d for d in content.displays() if d.displayID() == main_display)
        own = [
            w
            for w in content.windows()
            if w.owningApplication()
            and w.owningApplication().processID() == os.getpid()
        ]
        filt = SC.SCContentFilter.alloc().initWithDisplay_excludingWindows_(
            display, own
        )
        w, h = display.width(), display.height()
    cfg = SC.SCStreamConfiguration.alloc().init()
    scale = float(filt.pointPixelScale())
    if region is not None:
        x, y, rw, rh = region
        if (
            window is None
            or min(x, y) < 0
            or min(rw, rh) <= 0
            or x + rw > w
            or y + rh > h
        ):
            raise ValueError("Region must fit entirely within a selected window")
    if max_width is not None:
        scale = min(max_width / (rw if region is not None else w), scale)
    cfg.setWidth_(round(w * scale))
    cfg.setHeight_(round(h * scale))
    cfg.setPixelFormat_(Q.kCVPixelFormatType_32BGRA)
    if capture_fps is None:
        capture_fps = min(120, max(30, fps * 2))
    elif not fps <= capture_fps <= 120:
        raise ValueError("Capture rate must cover the sampling rate and be at most 120")
    cfg.setMinimumFrameInterval_(CM.CMTimeMake(1, capture_fps))
    cfg.setQueueDepth_(5)
    cfg.setShowsCursor_(False)
    cfg.setCapturesAudio_(False)
    sink = HJStreamSink.alloc().init()
    sink.buffers = queue.Queue(queue_capacity)
    sink.stats = stats if stats is not None else {}
    sink.stats.update(
        incomplete_buffers=0,
        capture_queue_full=0,
        idle_callbacks=0,
        complete_callbacks=0,
        idle_discarded=0,
        complete_discarded=0,
        untrusted_idle=0,
        queue_capacity=queue_capacity,
    )
    sink.drops = 0
    sink.failure = None
    stream = SC.SCStream.alloc().initWithFilter_configuration_delegate_(filt, cfg, sink)
    ok, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(
        sink, SC.SCStreamOutputTypeScreen, None, None
    )
    if not ok:
        raise RuntimeError(str(error))
    await call(stream.startCaptureWithCompletionHandler_)
    try:
        i = lost = 0
        pixels = origin = None
        while True:
            if sink.failure:
                raise RuntimeError(sink.failure)
            with objc.autorelease_pool():
                Foundation.NSRunLoop.currentRunLoop().runUntilDate_(
                    Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.001)
                )
            try:
                buffer, pts, drops, callback_ns = sink.buffers.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.005)
                continue
            stamp = CM.CMTimeGetSeconds(pts)
            if origin is None:
                origin = stamp
            idle = buffer is None
            if idle:
                # Only a positive SCK idle notification can extend a still frame.
                if pixels is None or drops != lost:
                    sink.stats["untrusted_idle"] += 1
                    continue
            else:
                pixels = rgb(buffer)
                if region is not None:
                    if pixels.size != (round(w * scale), round(h * scale)):
                        raise ValueError("Capture dimensions changed")
                    pixels = pixels.crop(
                        (
                            round(x * scale),
                            round(y * scale),
                            round((x + rw) * scale),
                            round((y + rh) * scale),
                        )
                    )
            del buffer
            reason = f"capture_dropped_{drops - lost}" if drops > lost else None
            lost = drops
            yield Frame(
                i,
                round((stamp - origin) * 1000),
                pixels,
                0,
                window or 0,
                scale,
                reason,
                idle,
                callback_ns,
            )
            i += 1
    finally:
        await call(stream.stopCaptureWithCompletionHandler_)
