"""读取真实 macOS 来宾的前台应用、窗口标题、模态弹窗与焦点控件角色。

只读系统可访问性状态，不修改系统设置、不执行任务动作、失败时返回 None 以触发回退 Terra。
"""

from __future__ import annotations

import json
import time

PROBE_SCRIPT = r"""
osascript -l JavaScript -e '
try {
  var se = Application("System Events");
  var procs = se.applicationProcesses.whose({frontmost: true});
  if (procs.length === 0) {
    JSON.stringify({app: null, title: null, modal: false, focus: null});
  } else {
    var p = procs[0];
    var app = null;
    try { app = String(p.name()); } catch (e) {}
    var title = null;
    var modal = false;
    try {
      var modalApps = {"UserNotificationCenter": 1, "CoreServicesUIAgent": 1, "SecurityAgent": 1, "osascript": 1};
      if (app && modalApps[app]) modal = true;
      var wins = p.windows();
      if (wins.length > 0) {
        try { title = String(wins[0].attributes.byName("AXTitle").value()); } catch (e) {}
      }
      for (var i = 0; i < wins.length; i++) {
        var w = wins[i];
        try {
          if (Boolean(w.attributes.byName("AXModal").value())) modal = true;
        } catch (e) {}
        try {
          var sub = String(w.attributes.byName("AXSubrole").value());
          if (sub === "AXDialog" || sub === "AXSystemDialog") modal = true;
        } catch (e) {}
        try {
          if (w.sheets().length > 0) modal = true;
        } catch (e) {}
      }
    } catch (e) {}
    var focus = null;
    try {
      var fe = p.attributes.byName("AXFocusedUIElement").value();
      if (fe) focus = String(fe.attributes.byName("AXRole").value());
    } catch (e) {}
    JSON.stringify({app: app, title: title, modal: modal, focus: focus, win_count: wins ? wins.length : 0});
  }
} catch (e) {
  JSON.stringify({error: String(e)});
}
'
""".strip()


def probe_guest_state(controller, timeout_s: float = 2.0) -> dict:
    """返回 {app_frontmost, window_title, modal_visible, focus_role, probe_ms}。"""
    t0 = time.monotonic()
    try:
        res = controller.run_bash_script(PROBE_SCRIPT)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if not isinstance(res, dict) or res.get("returncode") != 0:
            return {
                "app_frontmost": None,
                "window_title": None,
                "modal_visible": False,
                "focus_role": None,
                "probe_ms": elapsed_ms,
                "error": "rc_nonzero",
            }
        raw = (res.get("output") or "").strip().splitlines()
        if not raw:
            return {
                "app_frontmost": None,
                "window_title": None,
                "modal_visible": False,
                "focus_role": None,
                "probe_ms": elapsed_ms,
                "error": "empty",
            }
        data = json.loads(raw[-1])
        if "error" in data:
            return {
                "app_frontmost": None,
                "window_title": None,
                "modal_visible": False,
                "focus_role": None,
                "probe_ms": elapsed_ms,
                "error": data["error"][:120],
            }
        return {
            "app_frontmost": data.get("app"),
            "window_title": data.get("title"),
            "modal_visible": bool(data.get("modal", False)),
            "focus_role": data.get("focus"),
            "win_count": data.get("win_count"),
            "probe_ms": elapsed_ms,
        }
    except Exception as exc:
        return {
            "app_frontmost": None,
            "window_title": None,
            "modal_visible": False,
            "focus_role": None,
            "probe_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "error": str(exc)[:120],
        }
