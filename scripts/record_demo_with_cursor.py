"""可复用演示录屏工具：在虚拟机实时画面上叠加鼠标指针、移动轨迹和点击波纹，导出 H.264 MP4。

用法（需在用户明确允许临时录屏时使用，请勿将生成的 mp4 提交进 git）：
  UPSTREAM=../MiniSkydive-upstream HELLJUMPER_MODELS=$PWD/.local/models \
  PYTHONPATH=$UPSTREAM/src:$PWD/stream_runtime:$PWD/experiments/paired \
  .local/pairenv/bin/python -u scripts/record_demo_with_cursor.py <task_short_id> <out_dir> [arm=streaming] [batch=route12]
"""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent


def _draw_pointer(draw: ImageDraw.ImageDraw, x: float, y: float, dragging: bool = False) -> None:
    """在指定坐标绘制醒目的白色描边 AI 鼠标箭头指针。"""
    pts = [
        (x, y),
        (x, y + 24),
        (x + 7, y + 18),
        (x + 12, y + 28),
        (x + 17, y + 25),
        (x + 12, y + 16),
        (x + 20, y + 16),
    ]
    fill = (99, 102, 241, 255) if dragging else (14, 165, 233, 255)
    draw.polygon(pts, fill=fill, outline=(255, 255, 255, 255), width=2)


class CursorAnnotatedRecorder:
    """按 15fps 真实时钟录制虚拟机画面，并叠加鼠标移动轨迹、拖拽路径、指针与点击波纹。"""

    def __init__(self, out_path: Path, width: int = 1280, height: int = 800, fps: int = 15):
        self.out_path = out_path
        self.width = width
        self.height = height
        self.fps = fps
        self._lock = threading.Lock()
        self._latest_img: Image.Image | None = None
        self._stop = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        # 鼠标状态：当前位置、动画起止、移动轨迹点、点击波纹
        self._cursor: tuple[float, float] | None = None
        self._anim: dict | None = None
        self._trails: list[dict] = []  # {"pts": [(x,y),...], "ts": float, "is_drag": bool}
        self._ripples: list[dict] = []  # {"x": float, "y": float, "ts": float, "color": tuple}
        self.frames_written = 0

    def update_frame(self, pil_img: Image.Image) -> None:
        rgb = pil_img.convert("RGB")
        if rgb.size != (self.width, self.height):
            rgb = rgb.resize((self.width, self.height))
        with self._lock:
            self._latest_img = rgb

    def record_action(self, verb: str, x: float, y: float, tx: float | None = None, ty: float | None = None) -> None:
        """记录一次真实派发的鼠标动作，驱动平滑移动动画、轨迹线和点击波纹。"""
        now = time.monotonic()
        with self._lock:
            start = self._cursor if self._cursor is not None else (x, y)
            if verb == "drag" and tx is not None and ty is not None:
                # 先快速移到拖拽起点，再平滑拖到终点
                if math.hypot(x - start[0], y - start[1]) > 8:
                    self._trails.append({"pts": [start, (x, y)], "ts": now, "is_drag": False})
                self._trails.append({"pts": [(x, y), (tx, ty)], "ts": now, "is_drag": True})
                self._ripples.append({"x": x, "y": y, "ts": now, "color": (99, 102, 241)})
                self._anim = {
                    "from": (x, y),
                    "to": (tx, ty),
                    "t0": now,
                    "dur": 0.55,
                    "is_drag": True,
                }
                self._cursor = (tx, ty)
            else:
                if math.hypot(x - start[0], y - start[1]) > 8:
                    self._trails.append({"pts": [start, (x, y)], "ts": now, "is_drag": False})
                self._anim = {
                    "from": start,
                    "to": (x, y),
                    "t0": now,
                    "dur": 0.22,
                    "is_drag": False,
                }
                if verb in ("click", "double_click", "right_click"):
                    color = (244, 63, 94) if verb == "right_click" else (34, 211, 238)
                    self._ripples.append({"x": x, "y": y, "ts": now, "color": color})
                self._cursor = (x, y)

    def _compose(self, base: Image.Image) -> bytes:
        now = time.monotonic()
        overlay = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        # 清理过期轨迹与波纹
        self._trails = [t for t in self._trails if now - t["ts"] <= (3.2 if t["is_drag"] else 2.0)]
        self._ripples = [r for r in self._ripples if now - r["ts"] <= 1.1]

        # 1. 绘制移动轨迹和拖拽路径
        for t in self._trails:
            life = 3.2 if t["is_drag"] else 2.0
            alpha = int(230 * max(0.0, 1.0 - (now - t["ts"]) / life))
            color = (99, 102, 241, alpha) if t["is_drag"] else (34, 211, 238, alpha)
            width = 6 if t["is_drag"] else 3
            draw.line(t["pts"], fill=color, width=width)
            if t["is_drag"]:
                sx, sy = t["pts"][0]
                draw.ellipse((sx - 6, sy - 6, sx + 6, sy + 6), fill=(99, 102, 241, alpha), outline=(255, 255, 255, alpha), width=2)

        # 2. 绘制点击扩散波纹
        for r in self._ripples:
            p = min(1.0, (now - r["ts"]) / 1.1)
            rad = 8 + p * 34
            alpha = int(240 * (1.0 - p))
            cr, cg, cb = r["color"]
            draw.ellipse(
                (r["x"] - rad, r["y"] - rad, r["x"] + rad, r["y"] + rad),
                outline=(cr, cg, cb, alpha),
                width=4,
            )
            inner_rad = 4 + p * 14
            draw.ellipse(
                (r["x"] - inner_rad, r["y"] - inner_rad, r["x"] + inner_rad, r["y"] + inner_rad),
                fill=(cr, cg, cb, alpha // 3),
            )

        # 3. 绘制平滑插值后的 AI 鼠标指针
        dragging = False
        pos = self._cursor
        if self._anim is not None:
            p = min(1.0, (now - self._anim["t0"]) / max(0.01, self._anim["dur"]))
            # 缓出插值
            ep = 1.0 - (1.0 - p) ** 2
            fx, fy = self._anim["from"]
            tx, ty = self._anim["to"]
            pos = (fx + (tx - fx) * ep, fy + (ty - fy) * ep)
            dragging = bool(self._anim["is_drag"]) and p < 1.0
            if p >= 1.0:
                self._anim = None
        if pos is not None:
            _draw_pointer(draw, pos[0], pos[1], dragging=dragging)

        composed = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
        return composed.tobytes()

    def start(self) -> None:
        cmd = [
            "/opt/homebrew/bin/ffmpeg",
            "-y",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "rgb24",
            "-s", f"{self.width}x{self.height}",
            "-r", str(self.fps),
            "-i", "-",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "22",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(self.out_path),
        ]
        self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        interval = 1.0 / self.fps
        next_t = time.monotonic()
        while not self._stop.is_set():
            with self._lock:
                img = self._latest_img
            if img is not None and self._proc and self._proc.stdin:
                try:
                    self._proc.stdin.write(self._compose(img))
                    self.frames_written += 1
                except BrokenPipeError:
                    break
            next_t += interval
            sleep_s = next_t - time.monotonic()
            if sleep_s > 0:
                time.sleep(sleep_s)
            else:
                next_t = time.monotonic()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._proc is not None:
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=15)


def main() -> None:
    # 延迟导入虚拟机实验模块，方便离线单独复用或测试绘制逻辑
    sys.path.insert(0, str(ROOT / "experiments/paired"))
    sys.path.insert(0, str(ROOT / "experiments/macarena"))
    import storage  # noqa: E402
    import trial  # noqa: E402

    task_key = sys.argv[1]
    out_dir = Path(sys.argv[2]).resolve()
    arm = sys.argv[3] if len(sys.argv) > 3 else "streaming"
    batch = sys.argv[4] if len(sys.argv) > 4 else "route12"
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = out_dir / f"demo_{task_key}_{arm}_cursor.mp4"

    tasks = storage.verify(batch)
    task = tasks[task_key]
    run_folder = out_dir / "run"
    run_folder.mkdir(parents=True, exist_ok=True)
    recorder = CursorAnnotatedRecorder(mp4_path, width=1280, height=800, fps=15)

    orig_capture = trial.capture
    orig_execute = trial.Video.execute

    async def recording_capture(*args, **kwargs):
        async for f in orig_capture(*args, **kwargs):
            recorder.update_frame(f.pixels)
            yield f

    async def recording_execute(self, cmd, frame):
        # 在真实执行前记录鼠标动作坐标，用于视频叠加指针、移动轨迹和点击波纹
        verb = cmd.verb.lower()
        a = cmd.args
        if verb in ("click", "double_click", "right_click", "move") and "x" in a and "y" in a:
            recorder.record_action(verb, float(a["x"]), float(a["y"]))
        elif verb == "drag":
            sx = a.get("x1", a.get("x"))
            sy = a.get("y1", a.get("y"))
            tx = a.get("x2", a.get("to_x"))
            ty = a.get("y2", a.get("to_y"))
            if sx is not None and sy is not None and tx is not None and ty is not None:
                recorder.record_action("drag", float(sx), float(sy), float(tx), float(ty))
        return await orig_execute(self, cmd, frame)

    trial.capture = recording_capture
    trial.Video.execute = recording_execute

    with (run_folder / "events.jsonl").open("w", buffering=1) as ef:
        def log(event, **fields):
            print(json.dumps(dict(event=event, ns=trial.now(), **fields), ensure_ascii=False), file=ef)

        with trial.guest(run_folder) as (env, pid, window):
            env.reset(task_config=task)
            time.sleep(task["before_action_delay_seconds"])
            recorder.start()
            try:
                result = asyncio.run(
                    trial.episode(env, pid, window, task, arm, log, changes_only=False, native=False)
                )
                time.sleep(1.5)
            finally:
                recorder.stop()

    (run_folder / "score.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"DEMO_CURSOR_DONE score={result['official_score']} status={result['status']} sec={result['seconds']:.2f} mp4={mp4_path}")


if __name__ == "__main__":
    main()
