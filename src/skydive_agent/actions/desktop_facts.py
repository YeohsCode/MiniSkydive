"""通用 macOS 轻量桌面事实探针（零应用名、零文件类型硬编码）。

为每次模型决策附带 2-3 行客观实时环境事实：
1. 当前前台应用、窗口标题以及是否存在模态对话框/文件选择器；
2. 本任务开始后用户常用目录（Downloads / Desktop）新落盘的文件路径与时间；
3. 当前剪贴板数据类型摘要（仅报类型，不读取正文内容）。
"""
from __future__ import annotations

from collections import deque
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
    """返回前台应用优先遍历的 AX 根节点：先 Sheet/模态框/菜单，再焦点窗口。"""
    if sys.platform != "darwin":
        return []
    import ApplicationServices as ax
    from AppKit import NSWorkspace

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return []
    ax_app = ax.AXUIElementCreateApplication(int(app.processIdentifier()))
    ax.AXUIElementSetMessagingTimeout(ax_app, 0.12)
    roots: list[Any] = []
    win = _ax_attr(ax_app, "AXFocusedWindow")
    if win is not None:
        sheets = _ax_attr(win, "AXSheets")
        if isinstance(sheets, (list, tuple)):
            roots.extend(sheets)
        roots.append(win)
    # 若有展开的右键菜单或菜单栏子菜单，也纳入搜索
    focused = _ax_attr(ax_app, "AXFocusedUIElement")
    if focused is not None and _ax_attr(focused, "AXRole") in ("AXMenu", "AXMenuItem"):
        roots.insert(0, focused)
    return roots


def _iter_ax_controls(*, max_nodes: int = 220, time_budget_s: float = 0.05) -> list[tuple[Any, str, str]]:
    """广度优先扫描前台窗口/弹窗中的可点击 AX 控件，返回 [(element, role, label)]。"""
    if sys.platform != "darwin":
        return []
    roots = _ax_roots_for_frontmost()
    if not roots:
        return []
    deadline = time.monotonic() + time_budget_s
    q: deque[Any] = deque(roots)
    visited = 0
    results: list[tuple[Any, str, str]] = []
    while q and visited < max_nodes and time.monotonic() < deadline:
        el = q.popleft()
        visited += 1
        role = str(_ax_attr(el, "AXRole") or "")
        if role in _CLICKABLE_AX_ROLES:
            enabled = _ax_attr(el, "AXEnabled")
            if enabled is not False:
                label = str(_ax_attr(el, "AXTitle") or _ax_attr(el, "AXDescription") or _ax_attr(el, "AXHelp") or "").strip()
                if label and len(label) <= 48:
                    results.append((el, role, label))
        children = _ax_attr(el, "AXChildren")
        if isinstance(children, (list, tuple)):
            for ch in children:
                q.append(ch)
    return results


def visible_ax_controls(*, limit: int = 16) -> list[str]:
    """返回前台窗口/弹窗中去重后的可点击 AX 控件名列表（优先弹窗/Sheet 按钮）。"""
    seen: set[str] = set()
    out: list[str] = []
    for _, _, label in _iter_ax_controls():
        key = label.lower()
        if key not in seen:
            seen.add(key)
            out.append(label)
            if len(out) >= limit:
                break
    return out


def click_ax_control(label: str) -> tuple[bool, str]:
    """通过 macOS AX 树按控件名精确点击：优先 AXPress，失败则按 AXPosition+AXSize 中心点点击。"""
    if sys.platform != "darwin":
        return False, "ax_unsupported_platform"
    target = label.strip().lower()
    if not target:
        return False, "empty_ax_label"
    import ApplicationServices as ax
    import Quartz

    controls = _iter_ax_controls(max_nodes=350, time_budget_s=0.10)
    # 1. 精确匹配 -> 2. 前缀匹配 -> 3. 包含匹配
    match = next((c for c in controls if c[2].lower() == target), None)
    if match is None:
        match = next((c for c in controls if c[2].lower().startswith(target)), None)
    if match is None:
        match = next((c for c in controls if target in c[2].lower()), None)
    if match is None:
        return False, f"ax_control_not_found:{label}"

    el, _, matched_label = match
    # 优先使用原生 AXPress（不受鼠标坐标误差或轻微遮挡影响）
    err = ax.AXUIElementPerformAction(el, "AXPress")
    if err == 0:
        return True, f"ax_press:{matched_label}"

    # 降级：读取控件精确逻辑坐标中心点，通过 Quartz 注入点击
    pos_val = _ax_attr(el, "AXPosition")
    size_val = _ax_attr(el, "AXSize")
    if pos_val is not None and size_val is not None:
        ok_p, pt = ax.AXValueGetValue(pos_val, ax.kAXValueCGPointType, None)
        ok_s, sz = ax.AXValueGetValue(size_val, ax.kAXValueCGSizeType, None)
        if ok_p and ok_s and sz.width > 0 and sz.height > 0:
            cx, cy = pt.x + sz.width / 2.0, pt.y + sz.height / 2.0
            for ev_type in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
                ev = Quartz.CGEventCreateMouseEvent(None, ev_type, (cx, cy), Quartz.kCGMouseButtonLeft)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                time.sleep(0.015)
            return True, f"ax_center_click:{matched_label}@({cx:.0f},{cy:.0f})"
    return False, f"ax_press_failed:{matched_label}(err={err})"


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


def clipboard_metadata() -> tuple[int, str] | None:
    """Read only the pasteboard generation and format, never the contents."""
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSPasteboard

        board = NSPasteboard.generalPasteboard()
        generation = int(board.changeCount())
        types = set(board.types() or [])
        if generation != board.changeCount():
            return None
        if not types:
            return generation, "empty"
        if types.intersection({"public.file-url", "NSFilenamesPboardType"}):
            return generation, "file"
        if types.intersection({
            "public.png", "public.tiff", "public.jpeg", "public.heic",
            "public.webp", "com.compuserve.gif", "NSTIFFPboardType",
        }):
            return generation, "image"
        if types.intersection({"public.utf8-plain-text", "NSStringPboardType", "public.url"}):
            return generation, "text"
        return generation, "other"
    except Exception:
        return None


def clipboard_kind() -> str:
    metadata = clipboard_metadata()
    return metadata[1] if metadata else ""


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
            lines.append("AX clickable controls (prefer `click_ax \"<name>\"`): " + ", ".join(ax_btns))
        if not lines:
            return ""
        return "[LIVE DESKTOP FACTS]\n" + "\n".join(lines) + "\n"
