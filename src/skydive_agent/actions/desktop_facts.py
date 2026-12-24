"""通用 macOS 轻量桌面事实探针（零应用名、零文件类型硬编码）。

为每次模型决策附带 2-3 行客观实时环境事实：
1. 当前前台应用、窗口标题以及是否存在模态对话框/文件选择器；
2. 本任务开始后用户常用目录（Downloads / Desktop）新落盘的文件路径与时间；
3. 当前剪贴板数据类型摘要（仅报类型，不读取正文内容）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path


def frontmost_window_info() -> tuple[str, str, bool]:
    """返回 (前台应用名, 焦点窗口标题, 是否存在模态对话框或 Sheet)。"""
    if sys.platform != "darwin":
        return "", "", False
    try:
        import ApplicationServices as ax
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return "", "", False
        app_name = str(app.localizedName() or "")
        ax_app = ax.AXUIElementCreateApplication(int(app.processIdentifier()))
        ax.AXUIElementSetMessagingTimeout(ax_app, 0.12)
        err, win = ax.AXUIElementCopyAttributeValue(ax_app, "AXFocusedWindow", None)
        if err or win is None:
            return app_name, "", False
        _, title = ax.AXUIElementCopyAttributeValue(win, "AXTitle", None)
        _, role = ax.AXUIElementCopyAttributeValue(win, "AXRole", None)
        _, subrole = ax.AXUIElementCopyAttributeValue(win, "AXSubrole", None)
        _, modal = ax.AXUIElementCopyAttributeValue(win, "AXModal", None)
        _, sheets = ax.AXUIElementCopyAttributeValue(win, "AXSheets", None)
        has_dialog = bool(
            role == "AXSheet"
            or subrole in ("AXDialog", "AXSystemDialog", "AXStandardDialog")
            or modal == 1
            or (isinstance(sheets, (list, tuple)) and len(sheets) > 0)
        )
        return app_name, str(title or ""), has_dialog
    except Exception:
        return "", "", False


def clipboard_kind() -> str:
    """仅返回当前剪贴板数据类型（image / file / text / empty），不读取实际内容。"""
    if sys.platform != "darwin":
        return ""
    try:
        from AppKit import NSPasteboard

        types = set(NSPasteboard.generalPasteboard().types() or [])
        if not types:
            return "empty"
        if types.intersection({"public.file-url", "NSFilenamesPboardType"}):
            return "file"
        if types.intersection({
            "public.png", "public.tiff", "public.jpeg", "public.heic",
            "public.webp", "com.compuserve.gif", "NSTIFFPboardType",
        }):
            return "image"
        if types.intersection({"public.utf8-plain-text", "NSStringPboardType", "public.url"}):
            return "text"
        return "other"
    except Exception:
        return ""


class DesktopFactTracker:
    """按任务生命周期追踪桌面通用事实（前台窗口/对话框、任务期新落盘文件、剪贴板类型）。"""

    def __init__(self, watch_dirs: tuple[Path, ...] | None = None) -> None:
        home = Path.home()
        self.watch_dirs = watch_dirs or (home / "Downloads", home / "Desktop", home / "Pictures")
        self.started_at: float = time.time()

    def reset(self, started_at: float | None = None) -> None:
        self.started_at = time.time() if started_at is None else started_at

    def recent_new_files(self, *, limit: int = 3) -> list[tuple[str, float]]:
        """扫描监控目录（含一级子目录），返回本任务开始后新落盘的非隐藏常规文件（按最新排序）。"""
        now = time.time()
        cutoff = self.started_at - 1.0
        found: list[tuple[float, str]] = []
        home = Path.home()

        def scan_dir(folder: Path, depth: int) -> None:
            if not folder.is_dir():
                return
            try:
                for entry in folder.iterdir():
                    name = entry.name
                    if name.startswith(".") or name.endswith((".crdownload", ".download", ".part", ".tmp")):
                        continue
                    try:
                        st = entry.lstat()
                    except OSError:
                        continue
                    if entry.is_dir() and not entry.is_symlink() and depth < 1:
                        scan_dir(entry, depth + 1)
                        continue
                    if not entry.is_file() or st.st_size <= 0:
                        continue
                    if st.st_mtime >= cutoff:
                        try:
                            display = "~/" + str(entry.relative_to(home))
                        except ValueError:
                            display = str(entry)
                        found.append((st.st_mtime, display))
            except OSError:
                return

        for root in self.watch_dirs:
            scan_dir(root, 0)
        found.sort(key=lambda item: item[0], reverse=True)
        return [(path, max(0.0, now - mtime)) for mtime, path in found[:limit]]

    def snapshot(self) -> str:
        """生成 1-3 行紧凑的实时系统事实便签，供主模型决策参考。"""
        lines: list[str] = []
        app_name, win_title, has_dialog = frontmost_window_info()
        if app_name:
            title_part = f" | Window: {win_title[:60]}" if win_title else ""
            dialog_part = " | Dialog/Sheet: OPEN" if has_dialog else " | Dialog/Sheet: none"
            lines.append(f"Frontmost: {app_name}{title_part}{dialog_part}")
        new_files = self.recent_new_files(limit=3)
        if new_files:
            formatted = ", ".join(f"{p} ({age:.0f}s ago)" for p, age in new_files)
            lines.append(f"New files since task start: {formatted}")
        else:
            lines.append("New files since task start: none")
        cb = clipboard_kind()
        if cb:
            lines.append(f"Clipboard type: {cb}")
        if not lines:
            return ""
        return "[LIVE DESKTOP FACTS]\n" + "\n".join(lines) + "\n"
