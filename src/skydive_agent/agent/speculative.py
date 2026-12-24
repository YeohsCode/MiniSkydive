"""Optional speculative next-step planning and verified dispatch for desktop runtime.

Disabled by default (`agent.speculative_next_step = false`). When enabled:
1. Replaces the single-line fast-action output instruction with a non-conflicting
   two-line protocol so the model may prepare one safe next step during execution.
2. Separates `CANDIDATE:` lines in real time so unverified candidates never enter
   the action parser or conversation history.
3. Probes real OS accessibility state (frontmost app, window title, modal dialog,
   focused role) and dispatches directly only when every precondition holds.
4. Immediately cancels on user stop, modal dialog, app switch, parent failure,
   expiry, stream loss, or high-risk verbs (`delete`, `send`, `pay`, `login`, `done`).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

HIGH_RISK_CLASSES = frozenset({"irreversible", "auth", "payment", "send", "publish", "delete"})
SAFE_RISK_CLASSES = frozenset({"safe_nav", "safe_focus", "reversible_edit", "wait_probe"})
IRREVERSIBLE_VERB_PATTERNS = (
    re.compile(
        r"\b(delete|remove|rm|trash|pay|purchase|checkout|send|post|publish|submit|sign\s*in|log\s*in)\b",
        re.I,
    ),
)
CANDIDATE_PREFIX = "CANDIDATE:"

STREAMING_FAST_OUTPUT = (
    "Only for [MODE: FAST_ACTION] requests explicitly marked PREPARE_NEXT, the one-action rule "
    "allows a second line of non-executable metadata. Never include it in other modes or in a final reply.\n"
    "Line 1: exactly one executable GUI command (or `say \"...\"` + `done`).\n"
    "Line 2 (REQUIRED whenever the next single safe step does NOT need unknown pixel coordinates "
    "or unread text; otherwise omit Line 2): "
    'CANDIDATE: {"candidate_id":"<short_id>","action_raw":"<single command line>",'
    '"precondition":{"app_frontmost":"<App>","window_title_contains":"<substr_or_null>",'
    '"requires_focus":false,"focus_role":null,"min_change_since_basis":null,'
    '"require_no_modal":true},"expected_feedback":"<visible result>","ttl_ms":6000,'
    '"risk":"safe_nav"|"safe_focus"|"reversible_edit"|"wait_probe"}\n'
    "Examples:\n"
    '- Line 1: open_app "Google Chrome"\n'
    '  Line 2: CANDIDATE: {"candidate_id":"c_priv","action_raw":"hotkey CMD+SHIFT+N",'
    '"precondition":{"app_frontmost":"Google Chrome","require_no_modal":true},'
    '"expected_feedback":"New Private window opens","ttl_ms":8000,"risk":"safe_nav"}\n'
    '- Line 1: open_app "Maps"\n'
    '  Line 2: CANDIDATE: {"candidate_id":"c_find","action_raw":"hotkey CMD+F",'
    '"precondition":{"app_frontmost":"Maps","require_no_modal":true},'
    '"expected_feedback":"Search field focused","ttl_ms":8000,"risk":"safe_focus"}\n'
    '- Line 1: open_app "Reminders"\n'
    '  Line 2: CANDIDATE: {"candidate_id":"c_new","action_raw":"hotkey CMD+N",'
    '"precondition":{"app_frontmost":"Reminders","require_no_modal":true},'
    '"expected_feedback":"New reminder input created","ttl_ms":8000,"risk":"safe_nav"}\n'
    "Safety rules: NEVER emit CANDIDATE for done, say, escalate, delete, send, publish, pay, login, "
    "or multi-step sequences. Non-destructive clicks/drags are allowed only when the target is already "
    "visible and verifiable preconditions hold. For reversible_edit (e.g. typing), set focus_role to "
    'the expected AXRole (such as "AXTextField" or "AXTextArea") or omit Line 2.'
)

STREAMING_FAST_REMINDER = (
    "PREPARE_NEXT: one action, plus CANDIDATE: metadata for a safe predictable next step if applicable. "
    "No blind action chains."
)

DESKTOP_EDIT_HINT = (
    '\nPrefer `replace_text X Y "new text"` (JSON string) for a single visible editable field '
    'when the entire value should be replaced. It clicks, verifies focus, selects all and types with '
    'a selection check. Never use on secrets, a document body, or an uncertain target. It does not submit. '
    'If focus or selection is unverified, inspect the new frame and use separate actions instead. '
    'Use a unique filename with extension in Downloads for Save Image As. Open the editor and work on '
    'independent content while downloads are pending. Check the exact new image only when inserting it; '
    'never select a recent item by position. '
    'Do not ask for routine waits: local frame capture already observes transitions.'
)

_MACOS_PROBE_JXA = r"""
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
    var wins = [];
    try {
      var modalApps = {"UserNotificationCenter": 1, "CoreServicesUIAgent": 1, "SecurityAgent": 1, "osascript": 1};
      if (app && modalApps[app]) modal = true;
      wins = p.windows();
      if (wins.length > 0) {
        try { title = String(wins[0].attributes.byName("AXTitle").value()); } catch (e) {}
      }
      for (var i = 0; i < wins.length; i++) {
        var w = wins[i];
        try { if (Boolean(w.attributes.byName("AXModal").value())) modal = true; } catch (e) {}
        try {
          var sub = String(w.attributes.byName("AXSubrole").value());
          if (sub === "AXDialog" || sub === "AXSystemDialog") modal = true;
        } catch (e) {}
        try { if (w.sheets().length > 0) modal = true; } catch (e) {}
      }
    } catch (e) {}
    var focus = null;
    try {
      var fe = p.attributes.byName("AXFocusedUIElement").value();
      if (fe) focus = String(fe.attributes.byName("AXRole").value());
    } catch (e) {}
    JSON.stringify({app: app, title: title, modal: modal, focus: focus, win_count: wins.length});
  }
} catch (e) {
  JSON.stringify({error: String(e)});
}
""".strip()


class CandidateState(str, Enum):
    PREPARING = "preparing"
    PENDING_VERIFY = "pending_verify"
    READY = "ready"
    DISPATCHED = "dispatched"
    VERIFIED = "verified"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


TERMINAL_PRE_DISPATCH = frozenset({CandidateState.CANCELLED, CandidateState.EXPIRED})


@dataclass(frozen=True)
class Precondition:
    """Structured precondition verified against live OS state before dispatch."""

    app_frontmost: str | None = None
    window_title_contains: str | None = None
    requires_focus: bool = False
    focus_role: str | None = None
    min_change_since_basis: float | None = None
    max_recent_change: float | None = None
    require_no_modal: bool = True

    def has_checkable_evidence(self) -> bool:
        return any(
            (
                self.app_frontmost is not None,
                self.window_title_contains is not None,
                self.requires_focus,
                self.focus_role is not None,
                self.min_change_since_basis is not None,
                self.max_recent_change is not None,
            )
        )


@dataclass
class Candidate:
    task_id: str
    intent_version: int
    candidate_id: str
    depends_on: str
    basis_frame: int
    action_raw: str
    precondition: Precondition
    expected_feedback: str
    created_ns: int
    ttl_ms: int
    risk: str
    state: CandidateState = CandidateState.PENDING_VERIFY
    cancel_reason: str | None = None
    prepared_ns: int | None = None
    ready_ns: int | None = None
    dispatched_ns: int | None = None
    verified_ns: int | None = None
    wait_probes: int = 0
    basis_ns: int | None = None

    @property
    def expires_ns(self) -> int:
        origin = self.created_ns if self.basis_ns is None else min(self.basis_ns, self.created_ns)
        return origin + self.ttl_ms * 1_000_000


@dataclass(frozen=True)
class RealStateSnapshot:
    frame: int
    observed_ns: int
    intent_version: int
    stream_alive: bool = True
    app_frontmost: str | None = None
    window_title: str | None = None
    modal_visible: bool = False
    focus_role: str | None = None
    change_since_basis: float | None = None
    recent_change: float | None = None


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    decision: str  # "dispatch" | "wait" | "cancel" | "expire" | "fallback_llm"
    reason: str


def is_high_risk_action(action_raw: str, risk: str) -> bool:
    if risk in HIGH_RISK_CLASSES or risk not in SAFE_RISK_CLASSES:
        return True
    lower = action_raw.strip().lower()
    if lower.startswith(("done", "say", "escalate", "clear", "replace_text")):
        return True
    return any(p.search(action_raw) for p in IRREVERSIBLE_VERB_PATTERNS)


def split_action_and_candidate(raw_output: str) -> tuple[str, dict[str, Any] | None]:
    action_lines: list[str] = []
    candidate_payload: dict[str, Any] | None = None
    for line in raw_output.splitlines():
        stripped = line.strip()
        if stripped.startswith(CANDIDATE_PREFIX):
            body = stripped[len(CANDIDATE_PREFIX) :].strip()
            if body:
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict) and candidate_payload is None:
                    candidate_payload = parsed
            continue
        action_lines.append(line)
    return "\n".join(action_lines).strip(), candidate_payload


class CandidateStreamFilter:
    """Line-buffered SSE filter: streams action text immediately, swallows CANDIDATE lines."""

    def __init__(self) -> None:
        self._line_buf = ""
        self._suppressing_line = False
        self._captured: list[str] = []
        self._visible_parts: list[str] = []

    def feed(self, delta: str) -> str:
        out: list[str] = []
        for ch in delta:
            if self._suppressing_line:
                self._line_buf += ch
                if ch == "\n":
                    self._captured.append(self._line_buf.strip())
                    self._line_buf = ""
                    self._suppressing_line = False
                continue
            self._line_buf += ch
            stripped = self._line_buf.lstrip()
            if stripped.startswith(CANDIDATE_PREFIX):
                self._suppressing_line = True
                if ch == "\n":
                    self._captured.append(self._line_buf.strip())
                    self._line_buf = ""
                    self._suppressing_line = False
                continue
            if stripped and CANDIDATE_PREFIX.startswith(stripped):
                continue
            out.append(self._line_buf)
            self._visible_parts.append(self._line_buf)
            self._line_buf = ""
        return "".join(out)

    def flush(self) -> tuple[str, dict[str, Any] | None, str]:
        rest = ""
        if self._line_buf:
            if self._suppressing_line or self._line_buf.lstrip().startswith(CANDIDATE_PREFIX):
                self._captured.append(self._line_buf.strip())
            else:
                rest = self._line_buf
                self._visible_parts.append(self._line_buf)
            self._line_buf = ""
            self._suppressing_line = False
        candidate = None
        for line in self._captured:
            _, cand = split_action_and_candidate(line)
            if cand is not None:
                candidate = cand
                break
        return rest, candidate, "".join(self._visible_parts).strip()


def build_candidate(
    payload: dict[str, Any],
    *,
    task_id: str,
    intent_version: int,
    depends_on: str,
    basis_frame: int,
    now_ns: int,
    basis_ns: int | None = None,
) -> Candidate | None:
    required = ("candidate_id", "action_raw", "precondition", "expected_feedback", "ttl_ms", "risk")
    if any(k not in payload for k in required):
        return None
    action_raw = str(payload["action_raw"]).strip()
    if not action_raw or "\n" in action_raw:
        return None
    raw_pre = payload["precondition"]
    if not isinstance(raw_pre, dict):
        return None
    try:
        ttl_ms = int(payload["ttl_ms"])
    except (TypeError, ValueError):
        return None
    if not 200 <= ttl_ms <= 10_000:
        return None
    pre = Precondition(
        app_frontmost=raw_pre.get("app_frontmost"),
        window_title_contains=raw_pre.get("window_title_contains"),
        requires_focus=bool(raw_pre.get("requires_focus", False)),
        focus_role=raw_pre.get("focus_role"),
        min_change_since_basis=raw_pre.get("min_change_since_basis"),
        max_recent_change=raw_pre.get("max_recent_change"),
        require_no_modal=bool(raw_pre.get("require_no_modal", True)),
    )
    return Candidate(
        task_id=task_id,
        intent_version=intent_version,
        candidate_id=str(payload["candidate_id"]).strip(),
        depends_on=depends_on,
        basis_frame=basis_frame,
        action_raw=action_raw,
        precondition=pre,
        expected_feedback=str(payload["expected_feedback"]).strip(),
        created_ns=now_ns,
        ttl_ms=ttl_ms,
        risk=str(payload["risk"]).strip(),
        prepared_ns=now_ns,
        basis_ns=basis_ns,
    )


def verify_candidate(
    cand: Candidate,
    state: RealStateSnapshot,
    *,
    parent_action_ok: bool | None,
    parent_done_frame: int | None,
    now_ns: int,
) -> VerifyResult:
    if cand.state in TERMINAL_PRE_DISPATCH:
        return VerifyResult(False, "cancel", f"already_{cand.state.value}")
    if cand.state in (CandidateState.DISPATCHED, CandidateState.VERIFIED):
        return VerifyResult(False, "cancel", "already_dispatched")
    if not state.stream_alive:
        return VerifyResult(False, "cancel", "stream_lost")
    if state.intent_version != cand.intent_version:
        return VerifyResult(False, "cancel", "intent_changed")
    if now_ns > cand.expires_ns:
        return VerifyResult(False, "expire", "ttl_expired")
    if is_high_risk_action(cand.action_raw, cand.risk):
        return VerifyResult(False, "cancel", "high_risk_forbidden")
    if parent_action_ok is False:
        return VerifyResult(False, "cancel", "parent_failed")
    if parent_action_ok is None or parent_done_frame is None:
        return VerifyResult(False, "wait", "parent_pending")
    if state.frame <= max(cand.basis_frame, parent_done_frame):
        return VerifyResult(False, "wait", "need_post_action_frame")

    pre = cand.precondition
    if not pre.has_checkable_evidence():
        return VerifyResult(False, "fallback_llm", "no_checkable_precondition")
    if pre.require_no_modal and state.modal_visible:
        return VerifyResult(False, "cancel", "modal_intercepted")
    if pre.app_frontmost is not None:
        if state.app_frontmost is None:
            return VerifyResult(False, "fallback_llm", "frontmost_unknown")
        if state.app_frontmost.lower() != pre.app_frontmost.lower():
            return VerifyResult(False, "cancel", f"wrong_app:{state.app_frontmost}")
    if pre.window_title_contains is not None:
        if state.window_title is None:
            return VerifyResult(False, "fallback_llm", "window_title_unknown")
        if pre.window_title_contains.lower() not in state.window_title.lower():
            return VerifyResult(False, "wait", "window_title_mismatch")
    if pre.requires_focus or pre.focus_role is not None or cand.risk == "reversible_edit":
        if state.focus_role is None:
            return VerifyResult(False, "fallback_llm", "focus_unknown")
        if pre.focus_role is not None and state.focus_role != pre.focus_role:
            return VerifyResult(False, "cancel", f"wrong_focus:{state.focus_role}")
    if pre.min_change_since_basis is not None:
        if state.change_since_basis is None:
            return VerifyResult(False, "fallback_llm", "change_unknown")
        if state.change_since_basis < pre.min_change_since_basis:
            return VerifyResult(False, "wait", "change_not_reached")
    if pre.max_recent_change is not None:
        if state.recent_change is None:
            return VerifyResult(False, "fallback_llm", "recent_change_unknown")
        if state.recent_change > pre.max_recent_change:
            return VerifyResult(False, "wait", "screen_not_settled")
    return VerifyResult(True, "dispatch", "all_preconditions_met")


@dataclass
class StreamingScheduler:
    task_id: str
    log: Callable[..., None] = field(default=lambda *_a, **_kw: None)
    max_wait_probes: int = 1
    intent_version: int = 1
    current: Candidate | None = None
    dispatched_ids: set[str] = field(default_factory=set)
    parent_results: dict[str, tuple[bool, int]] = field(default_factory=dict)
    stats: dict[str, int] = field(
        default_factory=lambda: {
            "proposed": 0,
            "rejected_build": 0,
            "ready": 0,
            "dispatched": 0,
            "verified": 0,
            "cancelled": 0,
            "expired": 0,
            "fallback_llm": 0,
            "late_ignored": 0,
        }
    )

    def bump_intent(self, reason: str, now_ns: int) -> None:
        self.intent_version += 1
        self.cancel_active(f"intent_bump:{reason}", now_ns)

    def record_parent_result(self, action_id: str, ok: bool, done_frame: int, now_ns: int) -> None:
        self.parent_results[action_id] = (ok, done_frame)
        if not ok and self.current and self.current.depends_on == action_id:
            self.cancel_active("parent_failed", now_ns)

    def register(self, cand: Candidate | None) -> bool:
        if cand is None:
            self.stats["rejected_build"] += 1
            return False
        if cand.intent_version != self.intent_version or cand.candidate_id in self.dispatched_ids:
            self.stats["late_ignored"] += 1
            return False
        if self.current and self.current.state not in (
            CandidateState.CANCELLED,
            CandidateState.EXPIRED,
            CandidateState.VERIFIED,
        ):
            self.cancel_active("superseded", cand.created_ns)
        self.current = cand
        self.stats["proposed"] += 1
        self.log("proposed", candidate_id=cand.candidate_id, depends_on=cand.depends_on, risk=cand.risk)
        return True

    def cancel_active(self, reason: str, now_ns: int) -> None:
        cand = self.current
        if cand is None or cand.state in TERMINAL_PRE_DISPATCH:
            return
        if cand.state in (CandidateState.DISPATCHED, CandidateState.VERIFIED):
            self.log("cancel_after_dispatch", candidate_id=cand.candidate_id, reason=reason)
            return
        cand.state = CandidateState.CANCELLED
        cand.cancel_reason = reason
        self.stats["cancelled"] += 1
        self.log("cancelled", candidate_id=cand.candidate_id, reason=reason, cancel_ns=now_ns)

    def try_dispatch(
        self,
        state: RealStateSnapshot,
        dispatch_fn: Callable[[Candidate], bool],
        now_ns: int,
    ) -> VerifyResult:
        cand = self.current
        if cand is None:
            return VerifyResult(False, "wait", "no_candidate")
        if cand.state not in (CandidateState.PREPARING, CandidateState.PENDING_VERIFY):
            if cand.candidate_id in self.dispatched_ids:
                self.stats["late_ignored"] += 1
                return VerifyResult(False, "cancel", "duplicate_blocked")
            return VerifyResult(False, "cancel", f"already_{cand.state.value}")
        parent = self.parent_results.get(cand.depends_on)
        res = verify_candidate(
            cand,
            state,
            parent_action_ok=parent[0] if parent else None,
            parent_done_frame=parent[1] if parent else None,
            now_ns=now_ns,
        )
        if res.decision == "dispatch":
            cand.state = CandidateState.READY
            cand.ready_ns = now_ns
            self.stats["ready"] += 1
            if state.intent_version != self.intent_version:
                self.cancel_active("last_moment_abort", now_ns)
                return VerifyResult(False, "cancel", "last_moment_abort")
            cand.state = CandidateState.DISPATCHED
            cand.dispatched_ns = now_ns
            self.dispatched_ids.add(cand.candidate_id)
            self.stats["dispatched"] += 1
            self.log("dispatched", candidate_id=cand.candidate_id, action_raw=cand.action_raw, frame=state.frame)
            dispatch_fn(cand)
            return res
        if res.decision == "expire":
            cand.state = CandidateState.EXPIRED
            cand.cancel_reason = res.reason
            self.stats["expired"] += 1
            self.log("expired", candidate_id=cand.candidate_id, reason=res.reason)
        elif res.decision == "cancel":
            self.cancel_active(res.reason, now_ns)
        elif res.decision == "fallback_llm":
            self.cancel_active(res.reason, now_ns)
            self.stats["fallback_llm"] += 1
            self.log("fallback", candidate_id=cand.candidate_id, reason=res.reason)
        elif res.decision == "wait" and res.reason in (
            "window_title_mismatch",
            "change_not_reached",
            "screen_not_settled",
        ):
            cand.wait_probes += 1
            if cand.wait_probes >= self.max_wait_probes:
                self.cancel_active(f"stale_after_recheck:{res.reason}", now_ns)
        return res

    def mark_verified(self, candidate_id: str, now_ns: int) -> bool:
        cand = self.current
        if cand is None or cand.candidate_id != candidate_id or cand.state != CandidateState.DISPATCHED:
            self.stats["late_ignored"] += 1
            return False
        cand.state = CandidateState.VERIFIED
        cand.verified_ns = now_ns
        self.stats["verified"] += 1
        self.log("verified", candidate_id=candidate_id)
        return True


def probe_macos_state(timeout_s: float = 2.0) -> dict[str, Any]:
    """Read-only native macOS state probe via osascript JXA; degrades safely on other OSes."""
    t0 = time.monotonic()
    empty = {
        "app_frontmost": None,
        "window_title": None,
        "modal_visible": False,
        "focus_role": None,
        "probe_ms": 0.0,
    }
    if sys.platform != "darwin":
        return {**empty, "error": "unsupported_platform"}
    try:
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", _MACOS_PROBE_JXA],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if proc.returncode != 0:
            return {**empty, "probe_ms": elapsed_ms, "error": "rc_nonzero"}
        lines = proc.stdout.strip().splitlines()
        if not lines:
            return {**empty, "probe_ms": elapsed_ms, "error": "empty"}
        data = json.loads(lines[-1])
        if "error" in data:
            return {**empty, "probe_ms": elapsed_ms, "error": str(data["error"])[:120]}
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
            **empty,
            "probe_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "error": str(exc)[:120],
        }
