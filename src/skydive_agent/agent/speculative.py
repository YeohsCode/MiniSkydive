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
import sys
import time
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, Callable

from .json_fields import unique_fields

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
    "Derive preconditions from the current UI and the intended effect of Line 1. "
    "Omit Line 2 if the next target, focus or effect depends on a screen you have not seen.\n"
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
    'Confirm the identity and readiness of the target before using it. Never select an item by recency alone. '
    'Do not ask for routine waits: local frame capture already observes transitions.'
)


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
    candidates: list[str] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if stripped.startswith(CANDIDATE_PREFIX):
            candidates.append(stripped[len(CANDIDATE_PREFIX):])
        else:
            action_lines.append(line)
    action = "\n".join(action_lines).strip()
    if len(candidates) != 1:
        return action, None
    try:
        payload = json.loads(candidates[0], object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return action, None
    return action, payload if isinstance(payload, dict) else None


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
        _, candidate = split_action_and_candidate("\n".join(self._captured))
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
    if not isinstance(payload, dict) or set(payload) != set(required):
        return None
    for k in ("candidate_id", "action_raw", "expected_feedback", "risk"):
        value = payload[k]
        if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1 or "\x00" in value:
            return None
    action_raw = payload["action_raw"].strip()
    ttl_ms = payload["ttl_ms"]
    if type(ttl_ms) is not int or not 200 <= ttl_ms <= 10_000:
        return None
    raw_pre = payload["precondition"]
    if not isinstance(raw_pre, dict) or raw_pre.keys() - {f.name for f in fields(Precondition)}:
        return None
    # A candidate may add constraints. It cannot turn off the modal gate,
    # use empty strings as evidence, or turn missing UI data into permission.
    if raw_pre.get("require_no_modal", True) is not True or type(raw_pre.get("requires_focus", False)) is not bool:
        return None
    for key in ("app_frontmost", "window_title_contains", "focus_role"):
        item = raw_pre.get(key)
        if item is not None and (not isinstance(item, str) or not item.strip()):
            return None
    for key in ("min_change_since_basis", "max_recent_change"):
        item = raw_pre.get(key)
        if item is not None and (type(item) not in (int, float) or not 0 <= item <= 1):
            return None
    pre = Precondition(**raw_pre)
    if not pre.app_frontmost:
        return None
    if payload["risk"].strip() == "reversible_edit" or action_raw.split()[0].lower() == "type":
        if not pre.focus_role:
            return None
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
    if state.modal_visible:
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
            CandidateState.DISPATCHED,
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


def checked_probe(probe: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """A missing or malformed precondition probe always falls back to the model."""
    try:
        data = probe()
    except Exception as exc:
        return {"error": type(exc).__name__}
    if (
        not isinstance(data, dict)
        or "error" in data
        or type(data.get("modal_visible")) is not bool
        or not isinstance(data.get("app_frontmost"), str)
        or not data["app_frontmost"].strip()
        or any(data.get(k) is not None and not isinstance(data[k], str) for k in ("window_title", "focus_role"))
    ):
        return {"error": "incomplete_state"}
    return data


def probe_macos_state(timeout_s: float = 2.0) -> dict[str, Any]:
    """Read the foreground application's own Accessibility tree without sending input."""
    start = time.monotonic()
    data: dict[str, Any] = {
        "app_frontmost": None, "window_title": None, "modal_visible": False, "focus_role": None,
    }

    def finish(error=None):
        if error:
            data["error"] = error
        data["probe_ms"] = round((time.monotonic() - start) * 1000, 2)
        return data

    if sys.platform != "darwin":
        return finish("unsupported_platform")
    try:
        import ApplicationServices as ax
        from AppKit import NSWorkspace

        deadline = start + timeout_s

        def read(element, name):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if ax.AXUIElementSetMessagingTimeout(element, min(.12, remaining)):
                raise RuntimeError("ax_timeout_unavailable")
            code, value = ax.AXUIElementCopyAttributeValue(element, name, None)
            if code in (ax.kAXErrorAttributeUnsupported, ax.kAXErrorNoValue):
                return None
            if code:
                raise RuntimeError("ax_incomplete")
            return value

        workspace = NSWorkspace.sharedWorkspace()
        app = workspace.frontmostApplication()
        if app is None or not app.localizedName():
            return finish("unknown_application")
        pid = app.processIdentifier()
        data["app_frontmost"] = str(app.localizedName())
        owner = ax.AXUIElementCreateApplication(pid)
        focused = read(owner, "AXFocusedWindow")
        if focused is None:
            return finish("unknown_window")
        windows = read(owner, "AXWindows")
        if not windows or focused not in windows:
            return finish("window_changed")
        data["win_count"] = len(windows)
        title = read(focused, "AXTitle")
        data["window_title"] = str(title) if title is not None else None
        for window in windows:
            role = read(window, "AXSubrole")
            modal = read(window, "AXModal")
            if (modal or role in ("AXDialog", "AXSystemDialog")
                    or read(window, "AXRole") == "AXSheet" or read(window, "AXSheets")):
                data["modal_visible"] = True
                return finish()
            if role != "AXStandardWindow" or modal is None:
                return finish("unknown_window_state")

        # Some open/save panels report AXStandardWindow and AXModal=false.
        # Missing document and window controls leave the target ambiguous.
        if not read(focused, "AXCloseButton") and not read(focused, "AXDocument"):
            return finish("unverified_window")
        element = read(owner, "AXFocusedUIElement")
        if element is not None:
            role = read(element, "AXRole")
            data["focus_role"] = str(role) if role else None
        if read(owner, "AXFocusedWindow") != focused or read(owner, "AXFocusedUIElement") != element:
            return finish("focus_changed")
        latest = workspace.frontmostApplication()
        if latest is None or latest.processIdentifier() != pid:
            return finish("application_changed")
        return finish("probe_timeout" if time.monotonic() > deadline else None)
    except Exception as exc:
        return finish(type(exc).__name__)
