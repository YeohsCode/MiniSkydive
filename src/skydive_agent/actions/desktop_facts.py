"""通用 macOS 轻量桌面事实探针（零应用名、零文件类型硬编码）。

为每次模型决策附带 2-3 行客观实时环境事实：
1. 当前前台应用、窗口标题以及是否存在模态对话框/文件选择器；
2. 本任务开始后用户常用目录（Downloads / Desktop）新落盘的文件路径与时间；
3. 当前剪贴板数据类型摘要（仅报类型，不读取正文内容）。
"""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Sequence
import sys
import time
from pathlib import Path
from typing import Any

_CLICKABLE_AX_ROLES = {
    "AXButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton",
    "AXRadioButton", "AXCheckBox", "AXTab", "AXToolbarButton",
}


def _ax_attr(el: Any, name: str) -> Any:
    import ApplicationServices as ax

    err, val = ax.AXUIElementCopyAttributeValue(el, name, None)
    return None if err else val


def _ax_roots_for_frontmost() -> list[Any]:
    """只检查当前可交互的菜单、Sheet 或窗口，不穿透弹窗。"""
    if sys.platform != "darwin":
        return []
    import ApplicationServices as ax
    from AppKit import NSWorkspace

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return []
    ax_app = ax.AXUIElementCreateApplication(int(app.processIdentifier()))
    ax.AXUIElementSetMessagingTimeout(ax_app, 0.12)
    focused = _ax_attr(ax_app, "AXFocusedUIElement")
    if focused is not None and _ax_attr(focused, "AXRole") in ("AXMenu", "AXMenuItem"):
        return [focused]
    win = _ax_attr(ax_app, "AXFocusedWindow")
    if win is None:
        return []
    sheets = _ax_attr(win, "AXSheets")
    return list(sheets) if sheets else [win]


def _ax_label(el: Any) -> str:
    return str(_ax_attr(el, "AXTitle") or _ax_attr(el, "AXDescription") or _ax_attr(el, "AXHelp") or "").strip()


def _scan_ax_controls(
    roots: list[Any], *, max_nodes: int = 350, time_budget_s: float = 0.1,
) -> tuple[list[tuple[Any, str]], bool]:
    """AXChildren may be a bridged NSArray. An incomplete scan cannot establish uniqueness."""
    deadline = time.monotonic() + time_budget_s
    queue: deque[Any] = deque(roots)
    results: list[tuple[Any, str]] = []
    while queue and max_nodes > 0 and time.monotonic() < deadline:
        el = queue.popleft()
        max_nodes -= 1
        if _ax_attr(el, "AXRole") in _CLICKABLE_AX_ROLES and _ax_attr(el, "AXEnabled"):
            label = _ax_label(el)
            if label and len(label) <= 48 and label.isprintable():
                results.append((el, label))
        children = _ax_attr(el, "AXChildren")
        if children:
            if not isinstance(children, Sequence) or isinstance(children, (str, bytes)):
                return results, False
            queue.extend(children)
    return results, not queue


def visible_ax_controls(*, limit: int = 16) -> list[str]:
    controls, complete = _scan_ax_controls(_ax_roots_for_frontmost())
    if not complete:
        return []
    counts = Counter(name.casefold() for _, name in controls)
    return [name for _, name in controls if counts[name.casefold()] == 1][:limit]


def click_ax_control(label: str) -> tuple[bool, str]:
    """Press one exact, enabled match. Never replay an uncertain AXPress as a global click."""
    if sys.platform != "darwin":
        return False, "ax_unsupported_platform"
    target = label.strip().casefold()
    if not target:
        return False, "empty_ax_label"
    import ApplicationServices as ax

    roots = _ax_roots_for_frontmost()
    controls, complete = _scan_ax_controls(roots)
    matches = [(el, name) for el, name in controls if name.casefold() == target]
    if not complete:
        return False, "ax_scan_incomplete"
    if not matches:
        return False, f"ax_control_not_found:{label}"
    if len(matches) != 1:
        return False, f"ax_control_ambiguous:{label}"
    el, name = matches[0]
    if (not _ax_attr(el, "AXEnabled") or _ax_label(el) != name
            or _ax_attr(el, "AXRole") not in _CLICKABLE_AX_ROLES or roots != _ax_roots_for_frontmost()):
        return False, "ax_target_changed"
    err = ax.AXUIElementPerformAction(el, "AXPress")
    if err:
        return False, f"ax_press_failed:{name}(err={err})"
    return True, f"ax_press:{name}"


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
            or sheets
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
        self.watch_dirs = watch_dirs or (home / "Downloads", home / "Desktop", home / "Pictures", Path("/tmp"))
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
                    if entry.is_dir() and not entry.is_symlink() and depth < 1 and folder != Path("/tmp"):
                        scan_dir(entry, depth + 1)
                        continue
                    if not entry.is_file() or st.st_size <= 0:
                        continue
                    if folder == Path("/tmp") and (name.startswith(("com.apple.", "tmp", "pytest-", "uv-")) or entry.suffix == ""):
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
        ax_btns = visible_ax_controls(limit=14)
        if ax_btns:
            lines.append("AX clickable controls: " + ", ".join(ax_btns))
        if not lines:
            return ""
        return "[LIVE DESKTOP FACTS]\n" + "\n".join(lines) + "\n"
