"""使用 MacArena 同款 Codex CLI（gpt-6.1-terra，零 API Key）在本机可见 UI 上跑基隆 3 页海报风 PPT 任务并录屏。

用法：
  # 1. 自检 Codex CLI、屏幕录制与辅助功能权限
  .local/pairenv/bin/python scripts/run_keelung_ppt_terra.py --check

  # 2. 正式实跑并录制成带鼠标指针、移动轨迹、点击波纹的 MP4（需已授权屏幕录制 + 辅助功能）
  .local/pairenv/bin/python scripts/run_keelung_ppt_terra.py --out runs/keelung_ppt_demo
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from contextlib import AsyncExitStack, aclosing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "stream_runtime"))
sys.path.insert(0, str(ROOT / "experiments/paired"))

import Quartz  # noqa: E402
import ApplicationServices as AS  # noqa: E402
from PIL import Image  # noqa: E402

import terra  # noqa: E402
from skydive_agent.actions.executor import MacOSExecutor  # noqa: E402
from skydive_agent.agent.runtime import SkyDiveRuntime  # noqa: E402
from skydive_agent.config import load_config  # noqa: E402
from skydive_agent.types import ScreenFrame  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
from record_demo_with_cursor import CursorAnnotatedRecorder  # noqa: E402


def check_env() -> dict[str, object]:
    """检查 Codex CLI、任务清单、macOS 屏幕录制与辅助功能权限。"""
    codex_ok = Path(terra.BINARY).is_file()
    task_file = ROOT / "experiments/tasks/keelung_fusion_ppt_3slides.json"
    info = {
        "model": terra.MODEL,
        "codex_binary": terra.BINARY,
        "codex_exists": codex_ok,
        "task_exists": task_file.is_file(),
        "screen_capture": bool(Quartz.CGPreflightScreenCaptureAccess()),
        "accessibility": bool(AS.AXIsProcessTrusted()),
        "post_event": bool(Quartz.CGPreflightPostEventAccess()),
    }
    return info


async def run_task(out_dir: Path, speculative: bool = True) -> dict[str, object]:
    """复用 terra.Transport 本地转发服务，全程走可见 UI 操作并录制带鼠标轨迹的 MP4。"""
    info = check_env()
    if not info["codex_exists"]:
        raise RuntimeError(f"找不到 Codex CLI：{terra.BINARY}")
    if not info["screen_capture"]:
        raise RuntimeError("缺少 macOS 屏幕录制权限，请在 系统设置 -> 隐私与安全性 -> 屏幕录制 中授权。")
    if not info["accessibility"] or not info["post_event"]:
        raise RuntimeError(
            "缺少 macOS 辅助功能/输入控制权限（accessibility="
            f"{info['accessibility']}, post_event={info['post_event']}），"
            "请在 系统设置 -> 隐私与安全性 -> 辅助功能 中授权后重试。"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / "events.jsonl"
    task = json.loads((ROOT / "experiments/tasks/keelung_fusion_ppt_3slides.json").read_text(encoding="utf-8"))

    # 获取主显示器尺寸用于录屏与坐标缩放
    main_display = Quartz.CGMainDisplayID()
    bounds = Quartz.CGDisplayBounds(main_display)
    disp_w, disp_h = int(bounds.size.width), int(bounds.size.height)
    rec_w, rec_h = 1280, max(720, int(1280 * disp_h / max(1, disp_w)))
    rec_h -= rec_h % 2  # H.264 yuv420p 要求偶数高度

    mp4_path = out_dir / "keelung_fusion_ppt_demo.mp4"
    recorder = CursorAnnotatedRecorder(mp4_path, width=rec_w, height=rec_h, fps=12)

    def log(event: str, **fields: object) -> None:
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": event, "ts": time.time(), **fields}, ensure_ascii=False) + "\n")

    # 包裹 MacOSExecutor，在派发真实鼠标动作前将坐标换算并写入录屏轨迹
    base_exec = MacOSExecutor()

    class RecordingMacOSExecutor:
        async def execute(self, cmd, frame):
            verb = cmd.verb.lower()
            a = cmd.args
            fw = frame.width if frame else disp_w
            fh = frame.height if frame else disp_h
            sx_ratio, sy_ratio = rec_w / max(1, fw), rec_h / max(1, fh)
            if verb in ("click", "double_click", "right_click", "move") and "x" in a and "y" in a:
                recorder.record_action(verb, float(a["x"]) * sx_ratio, float(a["y"]) * sy_ratio)
            elif verb == "drag":
                x1, y1 = a.get("x1", a.get("x")), a.get("y1", a.get("y"))
                x2, y2 = a.get("x2", a.get("to_x")), a.get("y2", a.get("to_y"))
                if None not in (x1, y1, x2, y2):
                    recorder.record_action(
                        "drag",
                        float(x1) * sx_ratio,
                        float(y1) * sy_ratio,
                        float(x2) * sx_ratio,
                        float(y2) * sy_ratio,
                    )
            return await base_exec.execute(cmd, frame)

    # 后台抓帧线程更新录屏器
    stop_grab = threading.Event()

    def _grab_loop() -> None:
        import io
        from skydive_agent.actions.executor import capture_macos_screen
        while not stop_grab.is_set():
            try:
                fr = capture_macos_screen(1, max_edge=1280, jpeg_quality=65)
                if fr is not None:
                    with Image.open(io.BytesIO(fr.jpeg_bytes)) as im:
                        recorder.update_frame(im)
            except Exception:
                pass
            time.sleep(0.12)

    cfg = load_config(ROOT / "config.toml")
    cfg.context.runs_dir = str(out_dir / "runtime_runs")
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.agent.dry_run = False
    cfg.agent.allow_slow_bash = False  # 严格禁止后台脚本，必须可见 UI 操作
    cfg.agent.auto_capture_screen = True
    cfg.agent.speculative_next_step = speculative
    cfg.agent.debug_trace_window = True
    cfg.agent.max_steps_per_task = 40
    cfg.llm.dialect = "openai"
    cfg.llm.model = terra.MODEL
    cfg.llm.fallback_base_url = ""

    adapter = terra.Transport(log)
    cfg.llm.api_key_value = adapter.key
    cfg.llm.api_key_cleared = False

    grab_thread = threading.Thread(target=_grab_loop, daemon=True)
    grab_thread.start()
    recorder.start()
    t0 = time.monotonic()
    result: dict[str, object] = {}
    try:
        async with AsyncExitStack() as stack:
            cfg.llm.base_url = await stack.enter_async_context(adapter.serve())
            runtime = SkyDiveRuntime(cfg, executor=RecordingMacOSExecutor())
            stack.push_async_callback(runtime.aclose)

            def on_ev(ev) -> None:
                if ev.type in ("action.emit", "action.result", "debug.trace", "speculative.dispatch", "speculative.skipped", "error", "task.completed"):
                    log(ev.type, **ev.data)

            runtime.on_event(on_ev)
            res = await runtime.submit_text(task["instruction"], source="text", wait=True)
            result = {
                "status": res.get("status"),
                "seconds": round(time.monotonic() - t0, 2),
                "steps": len(res.get("steps", [])),
                "mp4_path": str(mp4_path),
                "debug_trace_path": str(runtime.debug_trace_path),
                "speculative": speculative,
            }
            time.sleep(1.5)
    finally:
        stop_grab.set()
        grab_thread.join(timeout=3)
        recorder.stop()

    (out_dir / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="使用 Codex CLI (gpt-6.1-terra) 运行基隆 3 页海报风 PPT 测试并录屏")
    parser.add_argument("--check", action="store_true", help="仅检查运行环境与权限")
    parser.add_argument("--out", type=Path, default=ROOT / "runs/keelung_ppt_demo", help="输出目录")
    parser.add_argument("--no-speculative", action="store_true", help="关闭提前准备下一步")
    args = parser.parse_args()

    if args.check:
        print(json.dumps(check_env(), ensure_ascii=False, indent=2))
        return

    res = asyncio.run(run_task(args.out.resolve(), speculative=not args.no_speculative))
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
