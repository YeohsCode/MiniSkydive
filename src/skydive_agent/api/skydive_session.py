"""MiniSkydive Protocol v1 WebSocket bridge (`/v1/session`) for MiniSkydive.app.

Connects the native macOS Swift App shell (ScreenCaptureKit + MicStreamer + native
Quartz/AX Executor + floating Buddy/HUD overlay) directly to `SkyDiveRuntime`:
  - Incoming 24 kHz PCM16 audio -> local Silero ONNX VAD -> OpenAI-compatible Qwen3-ASR-1.7B HTTP
  - Incoming JPEG screen frames -> live memory + timestamped `history.txt` / `frames/`
  - Outgoing fast no-CoT actions -> translated from 0..1000 grid to frame pixels and
    dispatched immediately line-by-line via `computer.commands` to the macOS App
  - Post-action low-thinking JSON reflection -> shared 32K KV-cache multi-turn history
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import struct
import sys
import tempfile
import time
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any, Awaitable, Callable

import numpy as np
from PIL import Image
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..actions.esc_monitor import GlobalEscMonitor
from ..actions.display_target import DisplayTarget, TextFocus, Window, desktop_windows, focused_text_at, stage_control_at
from ..actions.executor import (
    ActionExecutor,
    MacOSExecutor,
    _catmull_rom_smooth,
    capture_macos_screen,
    capture_platform_screen,
    coords_to_logical,
    make_platform_executor,
    normalize_device_target,
    resolve_app_name,
)
from ..actions.parser import match_instant_clear, match_instant_partial_prep
from ..agent.runtime import SkyDiveRuntime, _OVERLAY_VERBS
from ..agent.stages import ActionStage, StageItem
from ..context.history_store import HistoryStore
from ..llm.realtime_bridge import RealtimeSessionBridge, resolve_realtime_provider
from ..press_to_talk import released_audio
from ..types import ActionCommand, ActionResult, EngineEvent, ScreenFrame

MEDIA_HEADER = struct.Struct(">BdI")
DispatchGuard = Callable[[], Awaitable[bool]]
MODES = {"dry-run", "background", "drive"}
_VOICE_FILLERS = {
    "嗯", "啊", "呃", "哦", "唉", "喂", "うん", "ん", "あ",
    "uh", "um", "hm", "hmm", "ah", "oh", "okay", "ok", "yeah", "yep", "yes", "no", "can", "too", "p", "a", "i",
}
_INCOMPLETE_PARTIAL_PREFIXES = {
    "你好", "你好帮", "你好帮我", "你好帮我把", "你好请", "你好请帮我",
    "帮我", "帮我把", "帮我看", "帮我看看", "请帮我", "请帮我把", "请问", "我说的是", "我说", "我想", "那个", "就是",
}
_CJK_OR_LATIN_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")


def _is_voice_filler(text: str) -> bool:
    cleaned = text.strip().strip("。，！？,.!?…~～、 ")
    if not cleaned:
        return True
    if cleaned.lower() in _VOICE_FILLERS:
        return True
    # Filter short non-CJK/non-Latin background-music ASR hallucinations (e.g., stray Devanagari/Thai/Arabic)
    if len(cleaned) <= 18 and not _CJK_OR_LATIN_RE.search(cleaned):
        return True
    return False


def _is_incomplete_partial_prefix(text: str) -> bool:
    """Filter bare greetings/lead-ins during mid-speech partial ASR so they don't waste LLM calls."""
    compact = re.sub(r"[\s。，！？,.!?…~～、]+", "", text or "")
    return compact in _INCOMPLETE_PARTIAL_PREFIXES


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Fast linear PCM16 mono resampler (e.g. 24 kHz App mic -> 16 kHz Silero VAD)."""
    if src_rate == dst_rate or len(pcm) < 4:
        return pcm
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    n_src = samples.shape[0]
    n_dst = max(1, int(round(n_src * dst_rate / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, num=n_src, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    out = np.interp(x_new, x_old, samples)
    return np.clip(np.round(out), -32768, 32767).astype(np.int16).tobytes()


def _frame_size(frame: ScreenFrame | None) -> tuple[int, int]:
    return (
        frame.width if frame and frame.width > 0 else 1470,
        frame.height if frame and frame.height > 0 else 956,
    )


def _pixel(value: float, size: int, coord_space: str) -> int:
    px = value if coord_space == "pixel" else value / 1000.0 * (size - 1)
    return max(0, min(size - 1, round(px)))


def _ink_payload(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    coord_space: str,
    model_frame: ScreenFrame | None = None,
) -> dict[str, Any]:
    """Send both screenshot pixels and unit coordinates for clients without a capture mapping."""
    shape, args = cmd.verb.lower(), cmd.args
    params: dict[str, Any] = {}
    payload: dict[str, Any] = {"shape": shape, "params": params}
    if "color" in args:
        payload["color"] = args["color"]
    if "ttl" in args:
        payload["ttl_ms"] = int(args["ttl"])
    if shape in ("caption", "label"):
        params["text"] = args["text"]
    if shape in ("clear", "caption"):
        return payload

    w, h = _frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else w
    src_h = model_frame.height if model_frame and model_frame.height > 0 else h
    params.update(frame_w=w, frame_h=h)

    def _scaled_px(value: float, size: int, src_size: int) -> int:
        if coord_space == "pixel" and src_size != size:
            return _pixel(float(value) * (size / float(src_size)), size, "pixel")
        return _pixel(float(value), size, coord_space)

    def norm(value: float, src_size: int) -> float:
        return min(1.0, max(0.0, float(value) / (src_size if coord_space == "pixel" else 1000.0)))

    if shape == "label":
        x, y = args["x"], args["y"]
        params.update(
            x=_scaled_px(x, w, src_w),
            y=_scaled_px(y, h, src_h),
            nx=norm(x, src_w),
            ny=norm(y, src_h),
            bg=args.get("bg", True),
        )
    else:
        params["points"] = [[_scaled_px(x, w, src_w), _scaled_px(y, h, src_h)] for x, y in args["points"]]
        params["norm_points"] = [[norm(x, src_w), norm(y, src_h)] for x, y in args["points"]]
        if "width" in args:
            params["width"] = args["width"]
    return payload


def translate_command_to_skydive(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    *,
    display_id: int = 0,
    coord_space: str = "normalized",
    model_frame: ScreenFrame | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Translate an ActionCommand into MiniSkydive Swift CommandParser grammar.

    Returns `(wire_line, target_dict)`. `wire_line` is `None` for verbs that should be
    handled locally on the brain side (e.g. `open_app`, `noop`).
    """
    verb = cmd.verb.lower()
    args = cmd.args
    w, h = _frame_size(frame)
    src_w = model_frame.width if model_frame and model_frame.width > 0 else w
    src_h = model_frame.height if model_frame and model_frame.height > 0 else h

    def _px(nx: Any, ny: Any) -> tuple[int, int]:
        if coord_space == "pixel":
            sx = float(nx) * (w / float(src_w)) if src_w != w else float(nx)
            sy = float(ny) * (h / float(src_h)) if src_h != h else float(ny)
            return max(0, min(w - 1, int(round(sx)))), max(0, min(h - 1, int(round(sy))))
        return _pixel(float(nx), w, coord_space), _pixel(float(ny), h, coord_space)

    if verb in _OVERLAY_VERBS:
        parts = [verb]
        if verb in ("pen", "marker"):
            parts.extend(f"{x} {y}" for x, y in (_px(*point) for point in args["points"]))
        if verb == "label":
            x, y = _px(args["x"], args["y"])
            parts.append(f"{x} {y}")
        if verb in ("caption", "label"):
            parts.append(json.dumps(args["text"], ensure_ascii=False))
        if "color" in args:
            parts.append(f"color={args['color']}")
        if "width" in args:
            parts.append(f"width={args['width']:g}")
        if verb == "label":
            parts.append("bg=on" if args.get("bg", True) else "bg=off")
        if "ttl" in args:
            parts.append(f"ttl={args['ttl']}")
        return " ".join(parts), None

    if verb == "move":
        px, py = _px(args["x"], args["y"])
        return f"move {px} {py}", {"x": px, "y": py, "display": display_id}
    if verb == "click":
        px, py = _px(args["x"], args["y"])
        btn = str(args.get("button", "left")).lower()
        line = f"click {px} {py}" if btn == "left" else f"click {px} {py} {btn}"
        return line, {"x": px, "y": py, "display": display_id}
    if verb == "double_click":
        px, py = _px(args["x"], args["y"])
        return f"double {px} {py}", {"x": px, "y": py, "display": display_id}
    if verb == "right_click":
        px, py = _px(args["x"], args["y"])
        return f"click {px} {py} right", {"x": px, "y": py, "display": display_id}
    if verb == "drag":
        x1, y1 = _px(args["x1"], args["y1"])
        x2, y2 = _px(args["x2"], args["y2"])
        return f"drag {x1} {y1} {x2} {y2}", {"x": x1, "y": y1, "display": display_id}
    if verb == "scroll":
        px, py = _px(args["x"], args["y"])
        dx = int(args.get("dx", 0))
        dy = int(args.get("dy", 0))
        return f"scroll {px} {py} {dx} {dy}", {"x": px, "y": py, "display": display_id}
    if verb == "type":
        text = str(args.get("text", ""))
        if not text:
            return None, None
        return f"type {json.dumps(text, ensure_ascii=False)}", None
    if verb in ("press", "hotkey"):
        keys = [str(k).strip().lower() for k in args.get("keys", []) if str(k).strip()]
        if not keys:
            return None, None
        return f"press {'+'.join(keys)}", None
    if verb == "wait":
        ms = max(0, min(10_000, int(args.get("ms", 200))))
        return f"wait {ms}", None
    if verb == "done":
        text = str(args.get("text", ""))
        return f"done {json.dumps(text, ensure_ascii=False)}", None
    if verb in ("open_app", "open_url", "say", "noop", "escalate"):
        return None, None
    return None, None


def _build_ink_stroke(
    cmd: ActionCommand,
    frame: ScreenFrame | None,
    coord_space: str,
    model_frame: ScreenFrame | None = None,
) -> tuple[list[list[float]], str, int, int]:
    """Build smoothed pixel-space polyline points and semantic brush color for live desktop overlay ink."""
    fw = frame.width if frame and frame.width > 0 else 1470
    fh = frame.height if frame and frame.height > 0 else 956
    src_w = model_frame.width if model_frame and model_frame.width > 0 else fw
    src_h = model_frame.height if model_frame and model_frame.height > 0 else fh

    def _to_px(x: float, y: float) -> tuple[float, float]:
        if coord_space == "pixel":
            sx = float(x) * (fw / float(src_w)) if src_w != fw else float(x)
            sy = float(y) * (fh / float(src_h)) if src_h != fh else float(y)
            return (max(0.0, min(float(fw), sx)), max(0.0, min(float(fh), sy)))
        return (
            max(0.0, min(1000.0, float(x))) / 1000.0 * fw,
            max(0.0, min(1000.0, float(y))) / 1000.0 * fh,
        )

    v = cmd.verb.lower()
    a = cmd.args
    if v == "circle":
        cx, cy = _to_px(float(a["cx"]), float(a["cy"]))
        rx_pt, _ = _to_px(float(a["cx"]) + float(a["r"]), float(a["cy"]))
        r = max(2.0, abs(rx_pt - cx))
        segs = max(16, min(72, int(a.get("segments", 36))))
        pts = [[round(cx + r * math.cos(2.0 * math.pi * i / segs), 1), round(cy + r * math.sin(2.0 * math.pi * i / segs), 1)] for i in range(segs + 1)]
        return pts, "gold", fw, fh

    if v == "ellipse":
        cx, cy = _to_px(float(a["cx"]), float(a["cy"]))
        rx_pt, _ = _to_px(float(a["cx"]) + float(a["rx"]), float(a["cy"]))
        _, ry_pt = _to_px(float(a["cx"]), float(a["cy"]) + float(a["ry"]))
        rx, ry = max(2.0, abs(rx_pt - cx)), max(2.0, abs(ry_pt - cy))
        rad = math.radians(float(a.get("angle", 0.0)))
        ca, sa = math.cos(rad), math.sin(rad)
        segs = max(16, min(72, int(a.get("segments", 36))))
        pts = []
        for i in range(segs + 1):
            th = 2.0 * math.pi * i / segs
            lx, ly = rx * math.cos(th), ry * math.sin(th)
            pts.append([round(cx + lx * ca - ly * sa, 1), round(cy + lx * sa + ly * ca, 1)])
        # Lower-canvas small angled ellipses (e.g. leaves along a stem) render in emerald; petals in rose
        col = "emerald" if (cy > fh * 0.56 and max(rx, ry) < min(fw, fh) * 0.11) else "rose"
        return pts, col, fw, fh

    if v == "stroke":
        raw_pts = [_to_px(float(p[0]), float(p[1])) for p in (a.get("points") or []) if len(p) >= 2]
        smooth = _catmull_rom_smooth(raw_pts)
        pts = [[round(px, 1), round(py, 1)] for px, py in smooth]
        if len(raw_pts) >= 2:
            dx = abs(raw_pts[-1][0] - raw_pts[0][0])
            dy = raw_pts[-1][1] - raw_pts[0][1]
            col = "emerald" if dy > max(40.0, dx * 1.1) else "sky"
        else:
            col = "sky"
        return pts, col, fw, fh

    return [], "sky", fw, fh


class _SkydiveWireExecutor:
    """ActionExecutor bridging `SkyDiveRuntime` fast-action stream -> `Skydive-Agent.app`."""

    def __init__(self, session: "SkydiveAppSession") -> None:
        self._session = session
        self._local_macos = MacOSExecutor(coord_space=session.base_runtime.cfg.agent.coord_space)
        self._trial_browser = None
        self._trial_profile = None
        self._alt_executors: dict[tuple[str, str], ActionExecutor] = {}

    def _local_executor(self) -> ActionExecutor:
        target = self._session._resolved_target()
        if target == "macos":
            return self._local_macos
        cfg_a = self._session.runtime.cfg.agent
        key = (target, cfg_a.adb_serial)
        ex = self._alt_executors.get(key)
        if ex is None:
            ex = make_platform_executor(
                target=target,
                dry_run=False,
                coord_space=cfg_a.coord_space,
                adb_serial=cfg_a.adb_serial,
                adb_path=cfg_a.adb_path,
            )
            self._alt_executors[key] = ex
        return ex

    @property
    def supports_field_edit(self) -> bool:
        agent = self._session.base_runtime.cfg.agent
        return normalize_device_target(agent.device_target) == "macos" and (
            self._session.window_target is not None or (
                sys.platform == "darwin" and agent.speculative_next_step and agent.guarded_action_stages
            )
        )

    @property
    def stage_window(self) -> Window | None:
        session = self._session
        if not self.supports_field_edit or session.mode != "drive" or not session.drive_consent:
            return None
        if session._resolved_target() != "macos" or session.latest_app_frame is None:
            return None
        if session.window_target is not None:
            return session.window_target.basis if session.display_id == session.window_target.display else None
        _, windows = desktop_windows()
        return windows[0] if windows and windows[0].display == session.display_id else None

    async def _same_window(self, window: Window) -> bool:
        target = self._session.window_target
        return self.stage_window == window and (target is None or await target.align(before_input=True) == window)

    async def execute_stage_item(self, stage: ActionStage, item: StageItem, frame: ScreenFrame) -> ActionResult:
        session = self._session
        runtime = session.runtime
        window = self.stage_window
        command = item.command
        fill = command.verb == "replace_text"
        if window is None or window != stage.window or window.owner.casefold() != item.app.casefold():
            return ActionResult(command, ok=False, error="stage_window_changed")
        bounds = desktop_windows()[0].get(window.display)
        if bounds is None or not runtime.cfg.agent.guarded_action_stages:
            return ActionResult(command, ok=False, error="stage_display_missing")
        point = coords_to_logical(command.args["x"], command.args["y"], frame=frame, bounds=bounds)

        async def read_control():
            return await asyncio.to_thread(stage_control_at, window.pid, point, fill=fill)

        def active():
            return (stage.current(runtime.intent_revision) and self.stage_window == window
                    and runtime._resume_event.is_set() and not runtime._cancel_event.is_set())

        control = await read_control()
        if not active() or control is None or control.value != item.before or control.selected:
            return ActionResult(command, ok=False, error="stage_target_unverified")

        async def guard() -> bool:
            return active() and await read_control() == control and await self._same_window(window) and active()

        if fill:
            receipt = await self._replace_text(command, frame, guard=guard)
        else:
            receipt = await self._execute(command, frame, guard=guard)
        if not receipt.ok:
            return receipt
        expected = command.args["text"] if fill else item.before
        deadline = min(stage.deadline, time.monotonic() + runtime.cfg.agent.post_action_fresh_timeout_ms / 1000)
        while active():
            current = await read_control()
            if current is None or current.element != control.element or not active():
                break
            if current.value == expected and (fill or current.selected):
                if await self._same_window(window) and active():
                    return receipt
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await runtime.wait_for_visual_update(min(remaining, 0.08))
        return ActionResult(command, ok=False, error="stage_effect_unverified", elapsed_ms=receipt.elapsed_ms)

    async def _replace_text(self, cmd: ActionCommand, frame: ScreenFrame | None, *, guard: DispatchGuard | None = None) -> ActionResult:
        started = time.perf_counter()
        session = self._session

        def result(error: str | None = None) -> ActionResult:
            return ActionResult(cmd, ok=error is None, error=error, elapsed_ms=(time.perf_counter() - started) * 1000)

        if (not self.supports_field_edit or session._resolved_target() != "macos"
                or not session.runtime.cfg.agent.speculative_next_step or frame is None):
            return result("field_edit_unavailable")
        left, top, text = (cmd.args.get(key) for key in ("x", "y", "text"))
        if not isinstance(text, str) or not text.strip() or type(left) is not int or type(top) is not int:
            return result("invalid_field_edit")
        space = session.runtime.cfg.agent.coord_space
        width, height = (frame.width, frame.height) if space == "pixel" else (1001, 1001)
        if not (0 <= left < width and 0 <= top < height):
            return result("invalid_field_edit")
        original = self.stage_window
        bounds = desktop_windows()[0].get(session.display_id)
        if original is None or bounds is None:
            return result("window_changed_reobserve")
        point = coords_to_logical(left, top, frame=frame, bounds=bounds, coord_space=space)
        click = ActionCommand("click", {"x": left, "y": top}, f"click {left} {top}")
        select = ActionCommand("hotkey", {"keys": ["cmd", "a"]}, "hotkey CMD+A")
        replace = ActionCommand("type", {"text": text}, "type " + json.dumps(text, ensure_ascii=False))
        focus = None
        for part in (click, select, replace):
            if part is select:
                focus = await asyncio.to_thread(focused_text_at, original.pid, point)
                if focus is None:
                    return result("field_focus_unverified")
            receipt = await self._execute(part, frame, edit=(original, point, focus), guard=guard)
            await session.runtime._emit_debug_trace(
                kind="exec_part", label=part.verb, status="ok" if receipt.ok else "blocked", detail=receipt.error or "",
            )
            if not receipt.ok:
                return result(receipt.error or "field_edit_failed")
        return result()

    async def _open_trial_browser(self, cmd: ActionCommand, url: str | None = None) -> ActionResult:
        started = time.monotonic()
        target = self._session.window_target
        if url is not None and not url.startswith(("https://", "http://")):
            return ActionResult(cmd, ok=False, error="invalid_trial_url")
        screen = desktop_windows()[0].get(target.display)
        if screen is None:
            return ActionResult(cmd, ok=False, error="target_display_changed")
        left, top, width, height = map(int, screen)
        if self._trial_profile is None:
            self._trial_profile = tempfile.mkdtemp(prefix="miniskydive-browser-")
        args = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                f"--user-data-dir={self._trial_profile}", "--no-first-run", "--no-default-browser-check",
                f"--window-position={left + 10},{top + 36}", f"--window-size={width - 20},{height - 50}"]
        if url:
            args.append(url)
        launching = self._trial_browser is None or self._trial_browser.returncode is not None
        if launching or url:
            try:
                process = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError:
                return ActionResult(cmd, ok=False, error="trial_browser_unavailable")
            if launching:
                self._trial_browser = process
        target.pid = self._trial_browser.pid
        target.basis = None
        target.seen.clear()
        selected = await target.align(timeout=12 if launching else 2.5)
        return ActionResult(cmd, ok=selected is not None, error=None if selected else "window_not_ready",
                            elapsed_ms=(time.monotonic() - started) * 1000)

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        if cmd.verb == "replace_text":
            return await self._replace_text(cmd, frame)
        return await self._execute(cmd, frame)

    async def _execute(
        self, cmd: ActionCommand, frame: ScreenFrame | None,
        *, edit: tuple[Window, tuple[float, float], TextFocus | None] | None = None, guard: DispatchGuard | None = None,
    ) -> ActionResult:
        t0 = time.perf_counter()
        verb = cmd.verb.lower()
        session = self._session
        pinned = session.window_target is not None and session.mode == "drive"
        isolated_browser = pinned and os.getenv("SKYDIVE_TRIAL_ISOLATE_CHROME") == "1"
        guarded = edit is not None or guard is not None
        if guarded and self.stage_window is None:
            return ActionResult(cmd, ok=False, error="field_edit_cancelled")

        if verb in ("noop", "escalate"):
            return ActionResult(command=cmd, ok=True, elapsed_ms=0.0, simulated=(self._session.mode == "dry-run"))

        if verb == "type" and self._session.mode == "drive" and self._session._resolved_target() == "macos":
            await self._session.emit("input.highlight")

        # Visual-only commands never wait for an OS command acknowledgement,
        # even in dry-run or before the first ScreenCaptureKit frame.
        if verb in _OVERLAY_VERBS:
            use_frame = self._session.latest_app_frame or frame
            payload = _ink_payload(cmd, use_frame, self._session.runtime.cfg.agent.coord_space, model_frame=frame)
            await self._session.emit("ink.draw", **payload)
            if verb == "caption":
                self._session.append_task_note(cmd.args["text"])
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=False)

        if verb == "say":
            text = str(cmd.args.get("text", "")).strip()
            if text:
                print(f"[SAY] {text}", flush=True)
                self._session.mark_fast_said()
                await self._session.emit("say", text=text)
                self._session.append_task_note(text)
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=False)

        if verb == "open_app":
            app_name = str(cmd.args.get("text", "")).strip()
            if isolated_browser and resolve_app_name(app_name) == "Google Chrome":
                return await self._open_trial_browser(cmd)
            print(f"[APP] open_app {app_name}", flush=True)
            await self._session.emit("say", text=f"Opening {app_name}")
            if self._session.mode == "dry-run":
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=True)
            res = await self._local_executor().execute(cmd, frame)
            if res.ok and self._session.window_target is not None:
                if not await self._session.select_window(resolve_app_name(app_name)):
                    return ActionResult(command=cmd, ok=False, error="window_not_ready", elapsed_ms=(time.perf_counter() - t0) * 1000)
            return res

        if verb == "open_url":
            url = str(cmd.args.get("text", "")).strip()
            if isolated_browser:
                return await self._open_trial_browser(cmd, url)
            print(f"[URL] open_url {url}", flush=True)
            await self._session.emit("say", text=f"Opening {url[:60]}")
            if self._session.mode == "dry-run":
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=True)
            res = await self._local_executor().execute(cmd, frame)
            if res.ok and self._session.window_target is not None:
                from AppKit import NSWorkspace, NSURL
                target_url = NSURL.URLWithString_(url if "://" in url else f"https://{url}")
                browser = NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(target_url)
                if browser is None or not await session.select_window(str(browser.lastPathComponent()).removesuffix(".app")):
                    return ActionResult(cmd, ok=False, error="window_not_ready", elapsed_ms=(time.perf_counter() - t0) * 1000)
            return res

        if verb in ("stroke", "circle", "ellipse", "mouse_down", "mouse_up"):
            is_android = self._session._resolved_target() == "android"
            use_frame = frame if is_android else (self._session.latest_app_frame or frame)
            if verb in ("stroke", "circle", "ellipse") and not is_android:
                pts, color, fw, fh = _build_ink_stroke(
                    cmd,
                    use_frame,
                    self._session.runtime.cfg.agent.coord_space,
                    model_frame=frame,
                )
                if len(pts) >= 2:
                    if (
                        self._session.runtime.cfg.agent.virtual_cursor
                        and "virtual_cursor" in self._session.client_capabilities
                    ):
                        end_pt = pts[-1]
                        await self._session.emit(
                            "cursor.move",
                            x=int(round(end_pt[0])),
                            y=int(round(end_pt[1])),
                            nx=round(min(1.0, max(0.0, float(end_pt[0]) / max(1.0, float(fw)))), 4),
                            ny=round(min(1.0, max(0.0, float(end_pt[1]) / max(1.0, float(fh)))), 4),
                            verb=verb,
                            display=self._session.display_id,
                        )
                    await self._session.emit(
                        "ink.draw",
                        shape="path",
                        color=color,
                        ttl_ms=14000,
                        params={"points": pts, "frame_w": fw, "frame_h": fh, "width": 4.8},
                    )
            if self._session.mode == "dry-run":
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=True)
            return await self._local_executor().execute(cmd, use_frame)

        # Android phone target (ADB) or headless/WebConsole session without an App ScreenCaptureKit stream:
        # execute touch/GUI/keyboard/wait actions directly via the resolved target executor.
        target_kind = self._session._resolved_target()
        if pinned and verb != "done" and self._session.latest_app_frame is None:
            return ActionResult(cmd, ok=False, error="window_changed_reobserve")
        if (target_kind == "android" or self._session.latest_app_frame is None) and (
            verb == "done"
            or (
                self._session.mode != "dry-run"
                and verb in (
                    "move", "click", "double_click", "right_click", "drag", "scroll",
                    "type", "press", "hotkey", "wait",
                )
            )
        ):
            if frame and frame.width > 0 and frame.height > 0:
                if "x" in cmd.args and "y" in cmd.args:
                    await self._session.emit(
                        "touch.ripple",
                        nx=max(0.0, min(1.0, float(cmd.args["x"]) / frame.width)),
                        ny=max(0.0, min(1.0, float(cmd.args["y"]) / frame.height)),
                    )
                elif "x2" in cmd.args and "y2" in cmd.args:
                    await self._session.emit(
                        "touch.ripple",
                        nx=max(0.0, min(1.0, float(cmd.args["x2"]) / frame.width)),
                        ny=max(0.0, min(1.0, float(cmd.args["y2"]) / frame.height)),
                    )
            return await self._local_executor().execute(cmd, frame)

        if verb != "done" and session.mode == "drive" and self.supports_field_edit:
            selected = await session.window_target.align(before_input=True) if pinned else self.stage_window
            if selected is None:
                return ActionResult(command=cmd, ok=False, error="window_changed_reobserve", elapsed_ms=(time.perf_counter() - t0) * 1000)
        use_frame = self._session.latest_app_frame or frame
        wire_line, target = translate_command_to_skydive(
            cmd,
            use_frame,
            display_id=self._session.display_id,
            coord_space=self._session.runtime.cfg.agent.coord_space,
            model_frame=frame,
        )
        if wire_line is None:
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

        cmd_id = self._session.next_cmd_id()
        await self._session.emit("computer.safety.started", cmd_id=cmd_id)
        await self._session.emit(
            "computer.safety.finished",
            cmd_id=cmd_id,
            outcome="allow",
            risk=0.05,
            reason="skydive-agent fast action",
        )
        await self._session.set_label("Working", detail="Action")

        item: dict[str, Any] = {
            "cmd_id": cmd_id,
            "line": wire_line,
            "seq": self._session.latest_app_seq,
            "frame_seq": self._session.latest_app_seq,
            "mode": self._session.mode,
        }
        if target is not None:
            item["target"] = target
            if (
                self._session.runtime.cfg.agent.virtual_cursor
                and "virtual_cursor" in self._session.client_capabilities
                and self._session._resolved_target() != "android"
            ):
                fw, fh = _frame_size(use_frame)
                tx = int(target.get("x", 0))
                ty = int(target.get("y", 0))
                await self._session.emit(
                    "cursor.move",
                    x=tx,
                    y=ty,
                    nx=round(min(1.0, max(0.0, float(tx) / max(1.0, float(fw)))), 4),
                    ny=round(min(1.0, max(0.0, float(ty) / max(1.0, float(fh)))), 4),
                    verb=verb,
                    display=self._session.display_id,
                )

        if edit is not None:
            original, point, focus = edit
            if not await self._same_window(original):
                return ActionResult(cmd, ok=False, error="window_changed_reobserve")
            if focus is not None:
                current = await asyncio.to_thread(focused_text_at, original.pid, point)
                if current is None or (verb == "type" and not current.fully_selects(focus)) or (verb != "type" and current != focus):
                    return ActionResult(cmd, ok=False, error="field_selection_unverified")
            if not session.drive_consent or session.mode != "drive" or session.runtime._cancel_event.is_set() or not session.runtime._resume_event.is_set():
                return ActionResult(cmd, ok=False, error="field_edit_cancelled")
        if guard is not None and not await guard():
            return ActionResult(cmd, ok=False, error="stage_precondition_changed")
        t_dispatch = time.perf_counter()
        reply = await self._session.request_cmd(cmd_id, item, timeout=30.0)
        ack_ms = round((time.perf_counter() - t_dispatch) * 1000.0, 1)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = bool(reply and reply.get("ok") is True)
        err = None if ok else ((reply or {}).get("error") or "no acknowledgement")
        raw_exec_ms = (reply or {}).get("exec_ms")
        client_exec_ms = (
            round(float(raw_exec_ms), 1)
            if isinstance(raw_exec_ms, (int, float)) and not isinstance(raw_exec_ms, bool) and raw_exec_ms >= 0
            else None
        )
        local_fb_ms: float | None = None

        if not pinned and not guarded and not ok and err in ("no_frame_mapping", "accessibility_not_granted") and self._session.mode != "dry-run":
            # App ScreenCaptureKit / Accessibility TCC not granted on ad-hoc bundle -> fall back seamlessly to local executor.
            print(f"[EXEC] App returned {err} for `{cmd.raw}`; falling back to local executor", flush=True)
            t_fb0 = time.perf_counter()
            local_res = await self._local_executor().execute(cmd, frame)
            local_fb_ms = round((time.perf_counter() - t_fb0) * 1000.0, 1)
            ok = local_res.ok
            err = local_res.error
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        raw_ttft = getattr(self._session.runtime.llm, "last_ttft_ms", None)
        if raw_ttft is None and self._session._realtime is not None:
            raw_ttft = self._session._realtime.last_ttft_ms
        ttft_ms = (
            round(float(raw_ttft), 1)
            if isinstance(raw_ttft, (int, float)) and not isinstance(raw_ttft, bool) and raw_ttft > 0
            else None
        )
        asr_ms = self._session.consume_asr_elapsed_ms()
        net_ms = round(max(0.0, ack_ms - client_exec_ms), 1) if client_exec_ms is not None else None

        await self._session.emit(
            "clock.report",
            cmd_id=cmd_id,
            asr_ms=asr_ms,
            obs=None,
            net=net_ms,
            inf=ttft_ms,
            ack_ms=ack_ms,
            line=None,
            disp=ack_ms,
            app=client_exec_ms,
            fb=local_fb_ms,
        )
        return ActionResult(
            command=cmd,
            ok=ok,
            error=err,
            elapsed_ms=elapsed_ms,
            simulated=(self._session.mode == "dry-run"),
        )


class SkydiveAppSession:
    """One connected `Skydive-Agent.app` WebSocket session backed by `SkyDiveRuntime`."""

    def __init__(self, ws: WebSocket, base_runtime: SkyDiveRuntime) -> None:
        self.ws = ws
        self.base_runtime = base_runtime
        self.session_id = "s_" + uuid.uuid4().hex[:16]
        self._t0 = time.monotonic()
        self._send_lock = asyncio.Lock()

        self.mode: str = "dry-run"
        self.modes: set[str] = {"dry-run"}
        self.drive_consent: bool = False
        self.display_id: int = 0
        self.target_app: str | None = None
        self.status_label: str = "Listening"
        self.status_detail: str | None = None
        self.client_state: dict[str, Any] = {}

        self.live_on: bool = True
        self._ptt_audio = bytearray()
        self._audio_logged_nonzero: bool = False
        self._asr_tasks: set[asyncio.Task[Any]] = set()
        self._asr_in_flight: int = 0
        self._utterance_gen: int = 0
        self._partial_asr_task: asyncio.Task[Any] | None = None
        self._last_partial_text: str = ""
        self._early_acted_count: int = 0
        self._early_attempt_count: int = 0
        self._last_early_partial_len: int = 0
        self._last_watch_at: float = 0.0
        self._consecutive_watch_noops: int = 0
        self._last_bg_archive_at: float = 0.0
        self._last_live_frame_push_at: float = 0.0
        self._watch_paused_by_escape: bool = False
        self._cmd_serial: int = 0
        self._pending: dict[str, asyncio.Future[Any]] = {}

        self.latest_app_frame: ScreenFrame | None = None
        self.latest_app_seq: int = 0
        self._last_app_frame_at: float = 0.0
        self.client_capabilities: set[str] = set()
        self._app_frames_by_seq: dict[int, ScreenFrame] = {}
        self._fresh_frame_futures: dict[str, asyncio.Future[ScreenFrame | None]] = {}
        self._local_watch_seq: int = 0
        self._local_watch_prev_gray: np.ndarray | None = None
        self._local_watch_task: asyncio.Task[Any] | None = None
        self._frame_ready = asyncio.Event()

        self._task_serial: int = 0
        self._active_task_id: str | None = None
        self._tasks: dict[str, dict[str, Any]] = {}
        self._pending_asr_elapsed_ms: float | None = None
        self._step_fast_said: bool = False
        self._has_emitted_ink: bool = False
        self._utterance_emitted_ink: bool = False
        self._esc_monitor: GlobalEscMonitor | None = None
        self._realtime: RealtimeSessionBridge | None = None

        # Build a session-scoped SkyDiveRuntime with isolated KV memory, history, VAD,
        # and per-session LLM headers/image-dedup tracking (reusing the HTTP pool + ASR client).
        cfg = copy.deepcopy(base_runtime.cfg)
        cfg.agent.auto_capture_screen = False
        self.window_target = None
        if os.getenv("SKYDIVE_DESKTOP_TRIAL") == "1":
            cfg.context.persistent_desktop_memory = False
            cfg.context.restore_recent_memory = False
            if sys.platform == "darwin" and os.getenv("SKYDIVE_CAPTURE_DISPLAY_ID"):
                cfg.agent.proactive_screen_watch = False
                cfg.agent.virtual_cursor = False
                self.window_target = DisplayTarget(int(os.environ["SKYDIVE_CAPTURE_DISPLAY_ID"]))
        self._wire_executor = _SkydiveWireExecutor(self)
        observer_display = None
        if cfg.agent.minicpm_observer:
            observer_display = int(os.environ.get("SKYDIVE_CAPTURE_DISPLAY_ID", "0"))
            if observer_display < 1:
                raise ValueError("MiniCPM-o 5.5 requires a positive SKYDIVE_CAPTURE_DISPLAY_ID")
        session_llm = (
            base_runtime.llm.for_session(self.session_id)
            if hasattr(base_runtime.llm, "for_session")
            else base_runtime.llm
        )
        memory_id = (
            cfg.context.desktop_memory_id
            if cfg.context.persistent_desktop_memory
            else self.session_id
        )
        self.runtime = SkyDiveRuntime(
            cfg,
            llm=session_llm,
            asr=base_runtime.asr,
            executor=self._wire_executor,
            history=HistoryStore(
                cfg.context.runs_dir,
                session_id=memory_id,
                include_legacy_sessions=cfg.context.persistent_desktop_memory,
            ),
            frame_provider=self._provide_latest_frame,
            fresh_frame_provider=self._capture_fresh_frame,
            observer_display=observer_display,
        )
        self.runtime.on_event(self._on_runtime_event)

    def _now(self) -> float:
        return round(time.monotonic() - self._t0, 6)

    def next_cmd_id(self) -> str:
        self._cmd_serial += 1
        return f"c_{self._cmd_serial:012d}"

    def _realtime_active(self) -> bool:
        return resolve_realtime_provider(self.runtime.cfg.llm) is not None

    async def notify_config_updated(self) -> None:
        if self._realtime is not None:
            await self._realtime.on_config_updated()

    def _ensure_realtime_bridge(self) -> RealtimeSessionBridge:
        if self._realtime is None:
            async def _open_rt_task(title: str) -> None:
                await self._close_active_tasks("stopped", outcome="superseded", reason="superseded_by_new_input")
                self._task_serial += 1
                tid = str(self._task_serial)
                self._active_task_id = tid
                rec = {"task_id": tid, "title": title[:140], "state": "active", "notes": []}
                self._tasks[tid] = rec
                await self.emit("task.updated", **rec)

            async def _close_rt_task(outcome: str, reason: str) -> None:
                await self._close_active_tasks(
                    "done" if outcome == "completed" else "stopped",
                    outcome=outcome,
                    reason=reason,
                )

            self._realtime = RealtimeSessionBridge(
                cfg_getter=lambda: self.runtime.cfg.llm,
                coord_space_getter=lambda: self.runtime.cfg.agent.coord_space,
                max_steps_getter=lambda: self.runtime.cfg.agent.max_steps_per_task,
                latest_frame_getter=lambda: self.latest_app_frame or self._provide_latest_frame(self.latest_app_seq),
                fresh_frame_capturer=self._capture_fresh_frame,
                action_executor=self._wire_executor.execute,
                event_emitter=self.emit,
                label_setter=self.set_label,
                on_task_open=_open_rt_task,
                on_task_close=_close_rt_task,
                pcm24_to_16k=lambda pcm: resample_pcm16(pcm, 24000, 16000),
            )
        return self._realtime

    def _resolved_target(self) -> str:
        return normalize_device_target(self.runtime.cfg.agent.device_target, platform_override=sys.platform)

    def _capture_local_target(self, *, max_edge: int, jpeg_quality: int, seq: int) -> ScreenFrame:
        target = self._resolved_target()
        if target == "macos":
            return capture_macos_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
        cfg_a = self.runtime.cfg.agent
        return capture_platform_screen(
            target=target,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            seq=seq,
            adb_serial=cfg_a.adb_serial,
            adb_path=cfg_a.adb_path,
        )

    def _provide_latest_frame(self, seq: int) -> ScreenFrame:
        max_edge = max(640, self.runtime.cfg.agent.watch_max_edge)
        quality = getattr(self.runtime.cfg.agent, "jpeg_quality", 48)
        target = self._resolved_target()
        if target != "android" and self.latest_app_frame is not None:
            f = self.latest_app_frame
            f = SkyDiveRuntime._downscale_frame(f, max_edge)
            return ScreenFrame(
                jpeg_bytes=f.jpeg_bytes,
                width=f.width,
                height=f.height,
                seq=seq,
                ts=f.ts,
                mime_type=f.mime_type,
            )
        can_local = (
            (target == "android")
            or (target == "macos" and sys.platform == "darwin")
            or (target == "windows" and sys.platform == "win32")
            or (target == "linux" and sys.platform.startswith("linux"))
        )
        if can_local and not self.runtime.cfg.agent.dry_run:
            try:
                return self._capture_local_target(
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
            except Exception as exc:
                print(f"[SCREEN] Local {target} capture fallback failed: {exc}", flush=True)
        # Fallback synthetic empty frame only if neither App nor local device capture succeeded
        im = Image.new("RGB", (896, 560), (24, 28, 36))
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=60)
        return ScreenFrame(jpeg_bytes=buf.getvalue(), width=896, height=560, seq=seq)

    async def select_window(self, app_name: str) -> bool:
        if self.window_target is None:
            return False
        selected = await self.window_target.select(app_name)
        await self.runtime._emit_debug_trace(
            kind="frame", label=f"定位 {app_name}", status="ready" if selected else "blocked",
            detail=f"显示器 {selected.display} · 窗口 {selected.number}" if selected else "找不到可操作窗口",
        )
        return selected is not None

    async def _capture_fresh_frame(self, seq: int) -> ScreenFrame | None:
        """Request a pull-based fresh screenshot from the App or connected Android phone."""
        if self.runtime.cfg.agent.dry_run:
            return None
        t_cf0 = time.perf_counter()
        if self._resolved_target() == "android":
            max_edge = max(640, self.runtime.cfg.agent.watch_max_edge)
            quality = getattr(self.runtime.cfg.agent, "jpeg_quality", 55)
            try:
                res_android = await asyncio.to_thread(
                    self._capture_local_target,
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
                confirm_ms = round((time.perf_counter() - t_cf0) * 1000.0, 1)
                await self.emit(
                    "frame.confirmed",
                    request_id="adb_pull",
                    seq=res_android.seq,
                    ok=True,
                    confirm_frame_ms=confirm_ms,
                )
                return res_android
            except Exception as exc:
                print(f"[SCREEN] Android fresh post-action capture failed: {exc}", flush=True)
                await self.emit(
                    "frame.confirmed",
                    request_id="adb_pull",
                    seq=seq,
                    ok=False,
                    confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
                )
                return None
        if "fresh_frame" not in self.client_capabilities:
            if self.window_target is not None:
                self.window_target.basis = None
            return None
        if self.window_target is not None and self.window_target.pid is not None:
            if not await self.window_target.align():
                self.window_target.basis = None
                await self.runtime._emit_debug_trace(kind="frame", label="等待目标窗口", status="blocked")
                return None
        loop = asyncio.get_running_loop()
        req_id = "fr_" + uuid.uuid4().hex[:16]
        fut: asyncio.Future[ScreenFrame | None] = loop.create_future()
        self._fresh_frame_futures[req_id] = fut
        confirmed = False
        try:
            await self.emit("media.frame.request", request_id=req_id)
            fresh = await asyncio.wait_for(fut, timeout=0.9)
            if fresh is not None and self.window_target is not None and self.window_target.pid is not None:
                if self.display_id != self.window_target.display or not await self.window_target.align(before_input=True):
                    fresh = None
            confirmed = fresh is not None
            confirm_ms = (time.perf_counter() - t_cf0) * 1000.0
            await self.emit(
                "frame.confirmed",
                request_id=req_id,
                seq=fresh.seq if fresh is not None else seq,
                ok=fresh is not None,
                display=self.display_id,
                confirm_frame_ms=round(confirm_ms, 1),
            )
            await self.runtime._emit_debug_trace(
                kind="frame", label=f"显示器 {self.display_id}", duration_ms=confirm_ms,
                status="done" if fresh is not None else "failed",
                detail=f"{fresh.width}×{fresh.height}" if fresh is not None else "未收到新画面",
            )
            return fresh
        except TimeoutError:
            print("[SCREEN] On-demand fresh frame request timed out; falling back", flush=True)
            await self.emit(
                "frame.confirmed",
                request_id=req_id,
                seq=seq,
                ok=False,
                confirm_frame_ms=round((time.perf_counter() - t_cf0) * 1000.0, 1),
            )
            return None
        except Exception as exc:
            print(f"[SCREEN] On-demand fresh frame request failed: {exc}", flush=True)
            return None
        finally:
            if not confirmed and self.window_target is not None:
                self.window_target.basis = None
            self._fresh_frame_futures.pop(req_id, None)

    async def emit(self, kind: str, /, **data: Any) -> None:
        if kind == "ink.draw":
            is_draw = data.get("shape") != "clear"
            self._has_emitted_ink = is_draw
            if is_draw:
                self._utterance_emitted_ink = True
            else:
                self._utterance_emitted_ink = False
        payload = json.dumps(
            {
                "type": kind,
                "id": "evt_" + uuid.uuid4().hex[:20],
                "session": self.session_id,
                "ts": self._now(),
                "data": data,
            },
            allow_nan=False,
        )
        async with self._send_lock:
            await self.ws.send_text(payload)

    async def set_label(self, label: str, detail: str | None = None) -> None:
        if label != self.status_label or detail != self.status_detail:
            self.status_label = label
            self.status_detail = detail
            d: dict[str, Any] = {"label": label}
            if detail:
                d["detail"] = detail
            await self.emit("computer.label.updated", **d)

    async def request_cmd(self, cmd_id: str, item: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            await self.emit("computer.commands", cmds=[item], frame_seq=item.get("frame_seq"))
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            return None
        finally:
            self._pending.pop(cmd_id, None)

    def _resolve(self, key: str, value: Any) -> None:
        fut = self._pending.get(key)
        if fut is not None and not fut.done():
            fut.set_result(value)

    def consume_asr_elapsed_ms(self) -> float | None:
        val = self._pending_asr_elapsed_ms
        self._pending_asr_elapsed_ms = None
        return round(float(val), 1) if isinstance(val, (int, float)) and val >= 0 else None

    def mark_fast_said(self) -> None:
        self._step_fast_said = True

    def append_task_note(self, note: str) -> None:
        if self._active_task_id and self._active_task_id in self._tasks:
            self._tasks[self._active_task_id]["notes"].append(note)

    async def _close_active_tasks(
        self,
        final_state: str = "stopped",
        *,
        outcome: str | None = None,
        reason: str | None = None,
    ) -> None:
        eff_outcome = outcome or ("completed" if final_state == "done" else "cancelled")
        closed_ids: list[str] = []

        async def _finalize_rec(tid: str, rec: dict[str, Any]) -> None:
            rec["state"] = final_state
            rec["outcome"] = eff_outcome
            if reason:
                rec["reason"] = reason
            await self.emit("task.updated", **rec)
            await self.emit(
                "task.outcome",
                task_id=tid,
                state=final_state,
                outcome=eff_outcome,
                reason=reason,
            )

        if self._active_task_id and self._active_task_id in self._tasks:
            rec = self._tasks[self._active_task_id]
            if rec.get("state") == "active":
                await _finalize_rec(self._active_task_id, rec)
                closed_ids.append(self._active_task_id)
        for tid, rec in list(self._tasks.items()):
            if tid not in closed_ids and rec.get("state") == "active":
                await _finalize_rec(tid, rec)
        self._active_task_id = None

    async def _on_runtime_event(self, ev: EngineEvent) -> None:
        try:
            if ev.type == "debug.trace":
                await self.emit(ev.type, **ev.data)
            elif ev.type == "task.started":
                self._step_fast_said = False
                if ev.data.get("source") == "screen_watch":
                    self._task_serial += 1
                    tid = str(self._task_serial)
                    self._active_task_id = tid
                    rec = {"task_id": tid, "title": str(ev.data.get("goal") or "Proactive assist"), "state": "active", "notes": []}
                    self._tasks[tid] = rec
                    await self.emit("task.updated", **rec)
                await self.set_label("Working", detail="Action")
            elif ev.type == "action.emit":
                verb = str(ev.data.get("verb") or "").lower()
                print(f"[FAST step={ev.data.get('step')}] {ev.data.get('raw')}", flush=True)
                if self.runtime._state == "watching":
                    if verb == "noop":
                        self._consecutive_watch_noops += 1
                    else:
                        self._consecutive_watch_noops = 0
                if verb != "noop":
                    await self.set_label("Working", detail="Action")
            elif ev.type == "reflection.started":
                await self.set_label("Working", detail="Planning")
            elif ev.type == "history.recalling":
                await self.set_label("Working", detail="Search")
            elif ev.type == "history.recalled":
                print(
                    f"[RECALL step={ev.data.get('step')}] range={ev.data.get('range')} "
                    f"lines={ev.data.get('matched_lines')} frames={ev.data.get('attached_frames')}",
                    flush=True,
                )
                self.append_task_note(f"Memory recall ({ev.data.get('range')}, {ev.data.get('attached_frames')} frames)")
                await self.set_label("Working", detail="Planning")
            elif ev.type == "bash.started":
                await self.set_label("Working", detail="Tool")
            elif ev.type == "bash.result":
                cmd_head = str(ev.data.get("command") or "").strip().splitlines()[0][:60]
                print(
                    f"[BASH step={ev.data.get('step')}] rc={ev.data.get('exit_code')} "
                    f"{ev.data.get('elapsed_ms')}ms cmd={cmd_head!r}",
                    flush=True,
                )
                self.append_task_note(f"Bash (rc={ev.data.get('exit_code')}): {cmd_head}")
                await self.set_label("Working", detail="Planning")
            elif ev.type == "reflection.json":
                dec = ev.data.get("decision") or {}
                plan = str(dec.get("next_action_plan") or "").strip()
                print(
                    f"[REFLECT step={ev.data.get('step')}] {ev.data.get('elapsed_ms')}ms "
                    f"done={dec.get('task_completed')} cont={dec.get('should_continue')} "
                    f"plan={plan[:100]!r}",
                    flush=True,
                )
                if plan:
                    self.append_task_note(plan)
                self._step_fast_said = False
                if dec.get("should_continue") and not dec.get("task_completed"):
                    await self.set_label("Working", detail="Action")
            elif ev.type == "task.completed":
                status = str(ev.data.get("status", "completed"))
                if status in ("early_acted", "early_noop"):
                    if self.runtime._state != "running" and self._asr_in_flight == 0:
                        await self.set_label("Listening" if self.live_on else "Idle")
                    return
                outcome_map = {
                    "completed": "completed",
                    "max_steps": "max_steps",
                    "paused": "paused",
                    "error": "error",
                    "stopped": "cancelled",
                }
                mapped_outcome = outcome_map.get(status, status)
                await self._close_active_tasks(
                    "done" if status == "completed" else "stopped",
                    outcome=mapped_outcome,
                    reason=status,
                )
                await self.set_label("Listening" if self.live_on else "Idle")
            elif ev.type == "task.stopped":
                stop_reason = str(ev.data.get("reason") or "user_stop")
                stop_outcome = (
                    "superseded"
                    if stop_reason in ("superseded_by_new_input", "superseded_by_partial_speech", "superseded_by_instant_partial")
                    else "cancelled"
                )
                await self._close_active_tasks("stopped", outcome=stop_outcome, reason=stop_reason)
                if stop_reason not in ("superseded_by_new_input", "superseded_by_partial_speech"):
                    await self.set_label("Listening" if self.live_on else "Paused")
            elif ev.type == "error":
                stage = str(ev.data.get("stage", "runtime"))
                msg = str(ev.data.get("message") or "Unknown error")[:200]
                print(f"[ERROR] {stage}: {msg}", flush=True)
                await self.emit("error", code=stage, message=msg)
                if ev.data.get("goal") is not None or self.runtime.is_idle:
                    await self._close_active_tasks("stopped", outcome="error", reason=f"{stage}:{msg[:80]}")
                    await self.set_label("Listening" if self.live_on else "Idle")
        except Exception:
            pass

    async def _start_task(self, text: str, *, source: str, wait: bool = False) -> dict[str, Any] | None:
        goal = text.strip()
        if not goal:
            return
        self._watch_paused_by_escape = False
        self._consecutive_watch_noops = 0
        # If an early-action preparatory step from THIS utterance is nearly done, let it land cleanly
        # (up to 0.6s) so its newly opened app/frame is ready for the final utterance.
        if (
            self.runtime._state == "early_acting"
            and self.runtime._active_task is not None
            and not self.runtime._active_task.done()
        ):
            try:
                await asyncio.wait_for(asyncio.shield(self.runtime._active_task), timeout=0.6)
            except (TimeoutError, BaseException):
                pass
        if source != "voice":
            self._pending_asr_elapsed_ms = None
        # Stop any previous active task/watch FIRST so its `task.stopped` closes the OLD task_id, not the new one!
        if not self.runtime.is_idle:
            await self.runtime.stop_current(reason="superseded_by_new_input")
        await self._close_active_tasks("stopped", outcome="superseded", reason="superseded_by_new_input")
        # Never wipe ink that was JUST drawn mid-speech during this exact same voice utterance!
        keep_utterance_ink = (source == "voice" and self._utterance_emitted_ink)
        if self._has_emitted_ink and not keep_utterance_ink and not match_instant_clear(goal):
            await self.emit("ink.draw", shape="clear", params={})
        self._utterance_emitted_ink = False
        # Only wait for App ScreenCaptureKit frame on non-macOS or dry-run; on macOS live drive,
        # local capture_macos_screen grabs the Retina screen in ~70ms without a 1.5s stall!
        if (
            self.latest_app_frame is None
            and (
                self._resolved_target() not in ("android",)
                and sys.platform not in ("darwin", "win32")
                and not sys.platform.startswith("linux")
                or self.runtime.cfg.agent.dry_run
            )
            and not match_instant_clear(goal)
        ):
            try:
                await asyncio.wait_for(self._frame_ready.wait(), timeout=0.4)
            except TimeoutError:
                pass
        if self._realtime_active() and (source != "voice" or not self.live_on):
            await self._ensure_realtime_bridge().submit_text(goal)
            return
        self._task_serial += 1
        tid = str(self._task_serial)
        self._active_task_id = tid
        rec = {"task_id": tid, "title": goal, "state": "active", "notes": []}
        self._tasks[tid] = rec
        await self.emit("task.updated", **rec)
        await self.runtime._emit_debug_trace(
            kind="task", label="后端已接收", status="accepted",
            detail=f"{source} · 显示器 {self.display_id} · 帧 {self.latest_app_seq}",
        )
        await self.set_label("Working", detail="Action")
        return await self.runtime.submit_text(goal, source=source, wait=wait)

    def _cancel_partial_asr(self) -> None:
        t = self._partial_asr_task
        if t is not None and not t.done():
            t.cancel()
        self._partial_asr_task = None

    def _spawn_partial_asr_job(self, pcm16k: bytes, gen: int) -> None:
        if self._partial_asr_task is not None and not self._partial_asr_task.done():
            return

        async def _run_partial() -> None:
            try:
                asr_ev = await self.runtime.asr.transcribe(pcm16k, 16000)
                if gen != self._utterance_gen or not self.runtime.vad.in_speech:
                    return
                partial = asr_ev.text.strip()
                if not partial or _is_voice_filler(partial) or partial == self._last_partial_text:
                    return
                self._last_partial_text = partial
                print(f"[ASR PARTIAL] {asr_ev.elapsed_ms:.0f}ms -> {partial!r}", flush=True)
                await self.emit("live.transcript", role="user", text=partial, final=False)

                cleaned_len = len(partial.strip("。，！？,.!?…~～、 "))
                cfg_a = self.runtime.cfg.agent
                has_instant = match_instant_partial_prep(partial) is not None
                if (
                    cfg_a.early_action_on_partial
                    and (
                        has_instant
                        or (
                            not _is_incomplete_partial_prefix(partial)
                            and cleaned_len >= max(cfg_a.early_action_min_chars, 5 if self._early_attempt_count == 0 else cfg_a.early_action_min_chars)
                            and self._early_acted_count < cfg_a.early_action_max_per_utterance
                            and (self._early_attempt_count == 0 or (cleaned_len - self._last_early_partial_len) >= 4)
                        )
                    )
                ):
                    self._early_attempt_count += 1
                    self._last_early_partial_len = cleaned_len
                    if self.runtime._state == "running":
                        self.runtime.push_live_stream_update(speech=partial, frame=self.latest_app_frame)
                    else:
                        async def _dispatch_early(p_text: str) -> None:
                            try:
                                res = await self.runtime.submit_partial_speech(p_text, wait=False)
                                if res.get("status") in ("early_acted", "early_started"):
                                    self._early_acted_count += 1
                                    print(
                                        f"[EARLY ACTION] Speculative step #{self._early_acted_count} ({res.get('status')}) on partial: {p_text!r}",
                                        flush=True,
                                    )
                            except Exception as exc_e:
                                print(f"[EARLY ACTION WARN] {exc_e}", flush=True)

                        # Fire asynchronously so subsequent mid-sentence partial ASR chunks are NEVER blocked by open_app/open_url!
                        asyncio.create_task(_dispatch_early(partial))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[ASR PARTIAL WARN] {exc}", flush=True)

        t = asyncio.create_task(_run_partial())
        self._partial_asr_task = t

    def _spawn_asr_job(self, pcm16k: bytes) -> None:
        self._asr_in_flight += 1

        async def _run() -> None:
            try:
                asr_ev = await self.runtime.asr.transcribe(pcm16k, 16000)
                transcript = asr_ev.text.strip()
                print(f"[ASR] {asr_ev.elapsed_ms:.0f}ms -> {transcript!r}", flush=True)
                if transcript and not _is_voice_filler(transcript):
                    self._pending_asr_elapsed_ms = float(asr_ev.elapsed_ms)
                    await self.emit("live.transcript", role="user", text=transcript, final=True)
                    await self._start_task(transcript, source="voice")
                else:
                    if transcript:
                        print(f"[ASR] Ignored filler noise: {transcript!r}", flush=True)
                    self.runtime.set_soft_pause(False)
                    await self.set_label("Listening" if self.live_on else "Idle")
            except Exception as exc:
                self.runtime.set_soft_pause(False)
                print(f"[ASR ERROR] {exc}", flush=True)
                await self.emit(
                    "error",
                    code="audio",
                    message=f"Voice transcription unavailable: {str(exc)[:100]}",
                )
                await self.set_label("Listening" if self.live_on else "Idle")
            finally:
                self._asr_in_flight = max(0, self._asr_in_flight - 1)

        t = asyncio.create_task(_run())
        self._asr_tasks.add(t)
        t.add_done_callback(self._asr_tasks.discard)

    async def handle_binary(self, raw: bytes) -> None:
        if len(raw) < MEDIA_HEADER.size:
            return
        kind, ts, seq = MEDIA_HEADER.unpack_from(raw)
        if not math.isfinite(ts) or ts < 0:
            return
        payload = raw[MEDIA_HEADER.size :]

        if kind == 1:
            # Ignore host desktop App ScreenCaptureKit stream while controlling an Android phone via ADB
            if self._resolved_target() == "android":
                return
            # ScreenCaptureKit JPEG frame
            try:
                with Image.open(BytesIO(payload)) as im:
                    w, h = im.size
            except Exception:
                return
            frame = ScreenFrame(jpeg_bytes=payload, width=w, height=h, seq=seq)
            self._app_frames_by_seq[seq] = frame
            if len(self._app_frames_by_seq) > 64:
                for old_seq in sorted(self._app_frames_by_seq)[:-64]:
                    self._app_frames_by_seq.pop(old_seq, None)
            if seq >= self.latest_app_seq:
                self.latest_app_seq = seq
                self.latest_app_frame = frame
                self._last_app_frame_at = time.monotonic()
            self._frame_ready.set()
            return

        if kind == 2:
            # 24 kHz mono PCM16 from App MicStreamer
            if len(payload) % 2:
                return
            await self._ingest_audio_pcm(payload, 24000)
            return

    async def _ingest_audio_pcm(self, payload: bytes, sample_rate: int) -> None:
        """统一处理 24kHz 二进制流与 16kHz JSON base64 音频流（含说话检测、软暂停与打断）。"""
        if self.live_on:
            if self._realtime_active():
                pcm24k = payload if sample_rate == 24000 else resample_pcm16(payload, sample_rate, 24000)
                await self._ensure_realtime_bridge().push_audio_24k(pcm24k)
                return
            pcm16k = (
                payload
                if sample_rate == self.runtime.cfg.vad.sample_rate
                else resample_pcm16(payload, sample_rate, self.runtime.cfg.vad.sample_rate)
            )
            if not self._audio_logged_nonzero:
                from ..audio.vad import rms_dbfs
                db = rms_dbfs(pcm16k)
                if db > -90.0:
                    self._audio_logged_nonzero = True
                    print(f"[AUDIO] Live mic stream active (rms={db:.1f} dBFS)", flush=True)
            for ev in self.runtime.vad.feed(pcm16k):
                if ev.kind == "speech_start":
                    self._utterance_gen += 1
                    self._last_partial_text = ""
                    self._early_acted_count = 0
                    self._early_attempt_count = 0
                    self._last_early_partial_len = 0
                    self._utterance_emitted_ink = False
                    self._cancel_partial_asr()
                    print(f"[VAD] speech_start prob={ev.speech_prob}", flush=True)
                    # 用户一开口立即软暂停未派发的点击/按键（支持语音打断）
                    if self.runtime._state in ("running", "watching"):
                        self.runtime.set_soft_pause(True)
                    await self.emit("live.activity", who="user", active=True)
                    await self.set_label("Listening")
                elif ev.kind == "speech_partial":
                    self._spawn_partial_asr_job(ev.pcm, self._utterance_gen)
                elif ev.kind == "speech_end":
                    self._utterance_gen += 1
                    self._cancel_partial_asr()
                    print(f"[VAD] speech_end duration={ev.duration_ms:.0f}ms bytes={len(ev.pcm)}", flush=True)
                    await self.emit("live.activity", who="user", active=False)
                    self._spawn_asr_job(ev.pcm)
        else:
            pcm24k = payload if sample_rate == 24000 else resample_pcm16(payload, sample_rate, 24000)
            if len(self._ptt_audio) + len(pcm24k) <= 24000 * 2 * 120:
                self._ptt_audio.extend(pcm24k)

    async def handle_json(self, raw_text: str) -> None:
        try:
            event = json.loads(raw_text)
        except json.JSONDecodeError:
            await self.emit("error", code="protocol", message="invalid JSON")
            return
        etype = event.get("type")
        d = event.get("data")
        if not isinstance(d, dict):
            return

        if etype == "session.create":
            modes = d.get("modes") or []
            displays = d.get("displays") or []
            req_mode = str(d.get("mode") or "drive")
            if req_mode not in {"drive", "dry-run"}:
                self.mode = "dry-run"
                self.drive_consent = False
                self.runtime.cfg.agent.dry_run = True
                self.runtime.cfg.agent.allow_slow_bash = False
                await self.emit("error", code="unsupported_mode", message="Use a window-bound private executor for background input")
                return
            self.modes = MODES.intersection(modes) | {"drive", "dry-run"}
            self.drive_consent = d.get("drive_consent", True) is True
            self.mode = req_mode if self.drive_consent else "dry-run"
            self.runtime.cfg.agent.dry_run = self.mode == "dry-run"
            if self.mode == "dry-run":
                self.runtime.cfg.agent.allow_slow_bash = False
            if displays and isinstance(displays[0], dict) and isinstance(displays[0].get("id"), int):
                self.display_id = displays[0]["id"]
            target = d.get("target_app")
            self.target_app = target.strip() if isinstance(target, str) and target.strip() else None
            caps = d.get("capabilities")
            if isinstance(caps, list):
                self.client_capabilities = {str(c) for c in caps if isinstance(c, str)}
            if isinstance(d.get("live"), bool):
                self.live_on = d["live"]
                if not self.live_on:
                    self.status_label = "Paused"

            await self.emit(
                "session.created",
                session=self.session_id,
                brain="skydive-agent/0.1",
                provider=f"{self.runtime.cfg.llm.dialect}:{self.runtime.cfg.llm.model}",
                decider=f"low-think-json({self.runtime.cfg.llm.reflect_reasoning_effort})",
            )
            await self.emit("computer.label.updated", label=self.status_label)
            return

        if etype == "media.frame.meta":
            if self._resolved_target() == "android":
                return
            observer = self.runtime.video_observer
            if observer is not None:
                seq = d.get("seq")
                frame = self._app_frames_by_seq.get(seq) if type(seq) is int else None
                if frame and frame.seq == self.latest_app_seq and type(d.get("display")) is int:
                    ratio = d.get("change_ratio")
                    observer.feed(frame, d["display"], ratio if isinstance(ratio, (float, int)) else 0.0)
            if isinstance(d.get("display"), int) and d.get("seq", self.latest_app_seq) == self.latest_app_seq:
                self.display_id = d["display"]
            if self._realtime_active():
                if self.live_on and self.latest_app_frame is not None:
                    await self._ensure_realtime_bridge().push_frame(
                        self.latest_app_frame,
                        float(d.get("change_ratio") or 0.0),
                    )
                return
            await self._maybe_trigger_screen_watch(d)
            return

        if etype == "media.frame.result":
            req_id = d.get("request_id")
            fut = self._fresh_frame_futures.get(req_id) if isinstance(req_id, str) else None
            if fut is not None and not fut.done():
                seq_num = d.get("seq")
                frame: ScreenFrame | None = None
                if d.get("ok") is True and isinstance(seq_num, int):
                    frame = self._app_frames_by_seq.pop(seq_num, None)
                    if frame is None and self.latest_app_seq == seq_num:
                        frame = self.latest_app_frame
                    if frame is not None and seq_num == self.latest_app_seq and isinstance(d.get("display"), int):
                        self.display_id = d["display"]
                fut.set_result(frame)
            return

        if etype == "client.state":
            self.client_state.update(d)
            if "drive_consent" in d:
                self.drive_consent = d["drive_consent"] is True
                if not self.drive_consent and self.mode == "drive":
                    await self.runtime.stop_current(reason="drive_consent_revoked")
                    self.mode = "dry-run"
                    self.runtime.cfg.agent.dry_run = True
            return

        if etype == "debug.trace.toggle":
            enabled = d.get("enabled")
            if isinstance(enabled, bool):
                self.runtime.set_debug_trace(enabled)
            return

        if etype == "input.text.append":
            text = str(d.get("text") or "").strip()
            if text:
                if not self.live_on:
                    for task in list(self._asr_tasks):
                        task.cancel()
                await self._start_task(text, source="text")
            return

        if etype == "input.audio.commit":
            try:
                samples = released_audio(d)
            except ValueError as exc:
                await self.emit("error", code="audio", message=str(exc))
                return
            if samples:
                for task in list(self._asr_tasks):
                    task.cancel()
                await self.set_label("Working", detail="Transcribing")
                self._spawn_asr_job(samples)
            return

        if etype == "media.pcm16":
            # 兼容 MiniSkydiveStream.app 发送的 16kHz base64 JSON 音频块
            samples_b64 = d.get("samples")
            if isinstance(samples_b64, str) and samples_b64:
                import base64
                try:
                    raw_pcm = base64.b64decode(samples_b64, validate=True)
                except Exception:
                    return
                if raw_pcm and len(raw_pcm) % 2 == 0:
                    sr = int(d.get("sample_rate") or 16000)
                    await self._ingest_audio_pcm(raw_pcm, sr)
            return

        if etype == "input.audio.end":
            if not self._ptt_audio:
                return
            pcm24k = bytes(self._ptt_audio)
            self._ptt_audio.clear()
            await self.set_label("Working", detail="Action")
            pcm16k = resample_pcm16(pcm24k, 24000, self.runtime.cfg.vad.sample_rate)
            self._spawn_asr_job(pcm16k)
            return

        if etype == "live.start":
            self.live_on = True
            self._watch_paused_by_escape = False
            self.runtime.vad.reset()
            if hasattr(self.runtime.asr, "prewarm"):
                asyncio.create_task(self._prewarm_asr())
            asr_label = getattr(self.runtime.asr, "name", self.runtime.cfg.asr.model.split("/")[-1])
            await self.emit(
                "live.state",
                on=True,
                provider=f"skydive:{self.runtime.vad.backend_name}+{asr_label}",
                fps=1.0,
            )
            await self.set_label("Listening")
            return

        if etype == "live.stop":
            self.live_on = False
            self._utterance_gen += 1
            self._cancel_partial_asr()
            self.runtime.vad.reset()
            for t in list(self._asr_tasks):
                t.cancel()
            if self._realtime is not None:
                await self._realtime.cancel_current(reason="live_stop")
            if self.runtime._state == "watching":
                await self.runtime.stop_current(reason="live_stop")
            await self.emit("live.state", on=False)
            await self.set_label("Idle")
            return

        if etype == "computer.command.results":
            for r in d.get("results") or []:
                if isinstance(r, dict) and isinstance(r.get("cmd_id"), str):
                    self._resolve(r["cmd_id"], r)
            return

        if etype == "confirm.reply":
            if isinstance(d.get("confirm_id"), str):
                self._resolve(d["confirm_id"], d.get("approved") is True)
            return

        if etype == "ax.result":
            if isinstance(d.get("query_id"), str):
                self._resolve(d["query_id"], d)
            return

        if etype == "computer.input.nack":
            scope = str(d.get("scope", "user"))
            self._ptt_audio.clear()
            for task in list(self._asr_tasks):
                task.cancel()
            self._watch_paused_by_escape = True
            if self._realtime is not None:
                await self._realtime.cancel_current(reason=f"nack:{scope}")
            await self.runtime.stop_current(reason=f"nack:{scope}")
            await self._close_active_tasks("stopped", outcome="cancelled", reason=f"nack:{scope}")
            if scope == "escape":
                if self.live_on:
                    self.live_on = False
                    self.runtime.vad.reset()
                    await self.emit("live.state", on=False)
                await self.set_label("Paused")
            else:
                await self.set_label("Listening" if self.live_on else "Idle")
            return

        if etype in ("task.activate", "task.dismiss", "task.finish"):
            tid = str(d.get("task_id", ""))
            rec = self._tasks.get(tid)
            if not rec:
                return
            await self.runtime.stop_current(reason=etype)
            if etype == "task.activate":
                await self._start_task(rec["title"], source="task_reactivate")
            else:
                rec["state"] = "stopped" if etype == "task.dismiss" else "done"
                await self.emit("task.updated", **rec)
            return

    async def _maybe_trigger_screen_watch(
        self,
        meta: dict[str, Any],
        *,
        frame_override: ScreenFrame | None = None,
    ) -> None:
        """Unified visual trigger: streams fast live updates into active loops OR starts reactive inference when idle."""
        ag = self.runtime.cfg.agent
        watch_frame = frame_override or self.latest_app_frame
        if watch_frame is None:
            return

        explicit_ratio = meta.get("change_ratio")
        if isinstance(explicit_ratio, (int, float)):
            ratio = max(0.0, min(1.0, float(explicit_ratio)))
            if ratio <= 0.0:
                return
        else:
            changed_rect = meta.get("changed_rect")
            if not (isinstance(changed_rect, list) and len(changed_rect) == 4):
                return
            w = int(meta.get("width") or watch_frame.width or 0)
            h = int(meta.get("height") or watch_frame.height or 0)
            if w <= 0 or h <= 0:
                return
            cw, ch = max(0, int(changed_rect[2])), max(0, int(changed_rect[3]))
            ratio = (cw * ch) / float(w * h)
        now = time.monotonic()

        # Active task: stream changed live frames at fast cadence (~6.5 FPS) into `wait` wakeup
        # and slow-thinking background frame archival without throttling to idle's slower interval.
        if not self.runtime.is_idle:
            if ratio < ag.active_stream_min_change_ratio:
                return
            if (now - self._last_live_frame_push_at) < ag.active_stream_min_interval_s:
                return
            self._last_live_frame_push_at = now
            self.runtime.push_live_stream_update(frame=watch_frame, change_ratio=ratio)
            return

        # Idle proactive screen watch: keep quiet unless Live is ON and change exceeds idle threshold.
        if not ag.proactive_screen_watch or not self.live_on or self._watch_paused_by_escape:
            return
        # Adaptive idle backoff: stay at full 0.6s/3% responsiveness whenever user recently spoke/typed
        # or live narration is active (`_consecutive_watch_noops < 3`). After repeated idle `noop`s during
        # normal browsing, throttle and then switch to silent zero-LLM HistoryStore archiving so context
        # never bloats to 70K+ tokens while Computer Memory (`recall_history`) retains 100% app history.
        if self._consecutive_watch_noops >= 6:
            if ratio >= 0.18 and (now - self._last_bg_archive_at) >= 5.0:
                self._last_bg_archive_at = now
                compact = SkyDiveRuntime._downscale_frame(watch_frame, ag.watch_max_edge)
                self.runtime._frame_seq += 1
                archived = ScreenFrame(
                    jpeg_bytes=compact.jpeg_bytes,
                    width=compact.width,
                    height=compact.height,
                    seq=self.runtime._frame_seq,
                    ts=compact.ts,
                    mime_type=compact.mime_type,
                )
                await asyncio.to_thread(self.runtime.history.save_frame, archived, "background_observe")
                self.runtime._latest_frame = archived
            return

        eff_min_ratio = max(ag.watch_min_change_ratio, 0.15) if self._consecutive_watch_noops >= 3 else ag.watch_min_change_ratio
        eff_min_interval = max(ag.watch_min_interval_s, 6.0) if self._consecutive_watch_noops >= 3 else ag.watch_min_interval_s
        if ratio < eff_min_ratio:
            return
        if (now - self._last_watch_at) < eff_min_interval:
            return

        # While user is speaking (ASR in flight), partial speech already carries live frames; avoid double-firing.
        if self.runtime.vad.in_speech or self._asr_in_flight > 0:
            return

        if self.runtime.last_action_finished_at > 0 and (now - self.runtime.last_action_finished_at) < ag.watch_post_action_cooldown_s:
            return

        seq_num = int(meta.get("seq") or self.latest_app_seq)
        self._last_watch_at = now
        print(f"[WATCH] Screen changed {ratio * 100:.1f}% (seq={seq_num}) -> fast check", flush=True)
        await self.runtime.submit_screen_watch(watch_frame, change_ratio=ratio, wait=False)

    @staticmethod
    def _estimate_frame_diff_rect(
        prev_gray: np.ndarray | None,
        jpeg_bytes: bytes,
    ) -> tuple[np.ndarray, list[int], int, int, float]:
        """Compute changed bounding rect `[x, y, w, h]` AND true changed tile ratio `0.0...1.0`
        on a 64x36 grayscale grid while masking out row 0 (menu bar clock) and the bottom-center
        Floating Companion Bar area so MiniSkydive's own reply popups never self-trigger.
        """
        gw, gh = 64, 36
        with Image.open(BytesIO(jpeg_bytes)) as im:
            fw, fh = im.size
            small = np.asarray(im.convert("L").resize((gw, gh), Image.Resampling.BILINEAR), dtype=np.int16)
        if prev_gray is None or prev_gray.shape != small.shape:
            return small, [0, 0, 0, 0], fw, fh, 0.0
        diff = np.abs(small - prev_gray)
        diff[0, :] = 0  # mask top menu-bar clock row
        # Mask bottom-center Floating Bar & popup zone (y >= 76%, 22% <= x <= 78%) against self-triggering
        y_cut = int(gh * 0.76)
        x_lo, x_hi = int(gw * 0.22), int(gw * 0.78)
        diff[y_cut:, x_lo:x_hi] = 0
        ys, xs = np.where(diff >= 15)
        if xs.size == 0:
            return small, [0, 0, 0, 0], fw, fh, 0.0
        true_ratio = float(xs.size) / float((gh - 1) * gw)
        sx = fw / float(gw)
        sy = fh / float(gh)
        rx = max(0, int(math.floor(int(xs.min()) * sx)))
        ry = max(0, int(math.floor(int(ys.min()) * sy)))
        rw = min(fw - rx, max(1, int(math.ceil((int(xs.max()) - int(xs.min()) + 1) * sx))))
        rh = min(fh - ry, max(1, int(math.ceil((int(ys.max()) - int(ys.min()) + 1) * sy))))
        return small, [rx, ry, rw, rh], fw, fh, true_ratio

    async def _local_screen_watch_loop(self) -> None:
        """Fallback macOS Quartz screen-change watcher when the Swift App's ScreenCaptureKit stream
        is inactive (e.g. ad-hoc rebuild TCC reset), keeping live video/screen narration 100% active.
        """
        max_edge = max(640, self.runtime.cfg.agent.watch_max_edge)
        quality = getattr(self.runtime.cfg.agent, "jpeg_quality", 55)
        while True:
            await asyncio.sleep(0.65)
            if not self.live_on or self.mode == "dry-run" or self.runtime.cfg.agent.dry_run:
                continue
            # Do not compete with slow-thinking frame recorder; only poll when idle or waiting in fast stream
            if not self.runtime.is_idle and not getattr(self.runtime, "_waiting_for_stream", False):
                continue
            # Sleep silently at 0% CPU whenever Swift ScreenCaptureKit is actively streaming frames
            if self._last_app_frame_at > 0 and (time.monotonic() - self._last_app_frame_at) < 2.2:
                self._local_watch_prev_gray = None
                continue
            try:
                self._local_watch_seq += 1
                seq = self._local_watch_seq
                frame = await asyncio.to_thread(
                    self._capture_local_target,
                    max_edge=max_edge,
                    jpeg_quality=quality,
                    seq=seq,
                )
                gray, rect, fw, fh, true_ratio = await asyncio.to_thread(
                    self._estimate_frame_diff_rect,
                    self._local_watch_prev_gray,
                    frame.jpeg_bytes,
                )
                self._local_watch_prev_gray = gray
                if true_ratio > 0.0:
                    await self._maybe_trigger_screen_watch(
                        {"seq": seq, "width": fw, "height": fh, "changed_rect": rect, "change_ratio": true_ratio},
                        frame_override=frame,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(1.0)

    async def _prewarm_asr(self) -> None:
        try:
            await self.runtime.asr.prewarm()  # type: ignore[attr-defined]
        except Exception as exc:
            print(f"[ASR] Background prewarm warning: {exc}", flush=True)

    def _on_global_esc(self, is_double: bool) -> None:
        """Called on the asyncio loop when the user presses physical Esc on macOS."""
        busy = (not self.runtime.is_idle) or (self._asr_in_flight > 0)
        if not busy and not is_double:
            return
        print(f"[ESC] Physical {'double-' if is_double else ''}Esc detected -> stopping immediately", flush=True)
        asyncio.create_task(self._handle_global_esc(is_double))

    async def _handle_global_esc(self, is_double: bool) -> None:
        self._watch_paused_by_escape = True
        self._utterance_gen += 1
        self._cancel_partial_asr()
        for t in list(self._asr_tasks):
            t.cancel()
        if self._realtime is not None:
            await self._realtime.cancel_current(reason="user_esc")
        await self.runtime.stop_current(reason="user_esc")
        await self._close_active_tasks("stopped", outcome="cancelled", reason="user_double_esc" if is_double else "user_esc")
        if is_double:
            if self.live_on:
                self.live_on = False
                self.runtime.vad.reset()
                await self.emit("live.state", on=False)
            await self.set_label("Paused")
        else:
            await self.set_label("Listening" if self.live_on else "Idle")

    async def run(self) -> None:
        await self.ws.accept()
        if not self.base_runtime.cfg.agent.dry_run and (
            sys.platform in ("darwin", "win32") or sys.platform.startswith("linux") or self._resolved_target() == "android"
        ):
            if os.getenv("SKYDIVE_DESKTOP_TRIAL") != "1" or sys.platform != "darwin":
                mon = GlobalEscMonitor(asyncio.get_running_loop(), self._on_global_esc)
                if mon.start():
                    self._esc_monitor = mon
                    print("[ESC] Global physical Esc monitor active (Esc=stop task, Esc×2=pause 24/7)", flush=True)
            if self.window_target is None:
                self._local_watch_task = asyncio.create_task(self._local_screen_watch_loop())
        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await self.handle_binary(msg["bytes"])
                elif msg.get("text") is not None:
                    await self.handle_json(msg["text"])
        except WebSocketDisconnect:
            pass
        finally:
            if self._local_watch_task is not None:
                self._local_watch_task.cancel()
                await asyncio.gather(self._local_watch_task, return_exceptions=True)
                self._local_watch_task = None
            if self._esc_monitor is not None:
                self._esc_monitor.stop()
                self._esc_monitor = None
            self._utterance_gen += 1
            self._cancel_partial_asr()
            for t in list(self._asr_tasks):
                t.cancel()
            if self._realtime is not None:
                await self._realtime.aclose()
                self._realtime = None
            await self.runtime.aclose()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_result(None)
            self._pending.clear()
