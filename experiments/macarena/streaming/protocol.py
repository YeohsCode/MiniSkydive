"""路线 B（流式电脑操作架构）候选动作协议、状态机与可取消条件派发器。

本模块不修改上游 MiniSkydive，也不让本地小模型参与规划或定位。
核心约束：
1. 同一输出流可先给出立即可执行的当前动作，再给出不可直接执行的后继候选；
2. 候选绝不进入原版 LineActionParser 队列，也不会被写成已执行历史；
3. 派发前必须核对意图版本、前置动作成功、依据帧号之后的真实画面、时效与风险；
4. 任何取消/切窗/弹窗/断流/过期/前置失败均立即作废候选，迟到结果不得重新激活。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

# 禁止推测派发的高影响/不可逆动作关键词与风险类别
HIGH_RISK_CLASSES = frozenset({"irreversible", "auth", "payment", "send", "publish", "delete"})
SAFE_RISK_CLASSES = frozenset({"safe_nav", "safe_focus", "reversible_edit", "wait_probe"})
IRREVERSIBLE_VERB_PATTERNS = (
    re.compile(r"\b(delete|remove|rm|trash|pay|purchase|checkout|send|post|publish|submit|sign\s*in|log\s*in)\b", re.I),
)
CANDIDATE_PREFIX = "CANDIDATE:"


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
    """仅允许可由真实状态机检验的结构化前提，禁止模型自由文本猜测。"""

    app_frontmost: str | None = None
    window_title_contains: str | None = None
    requires_focus: bool = False
    focus_role: str | None = None  # 例如 "AXTextField" / "AXTextArea"
    min_change_since_basis: float | None = None
    max_recent_change: float | None = None  # 例如等待动画静止时要求近期变化低于阈值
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

    @property
    def expires_ns(self) -> int:
        return self.created_ns + self.ttl_ms * 1_000_000


@dataclass(frozen=True)
class RealStateSnapshot:
    """来自真实来宾窗口与系统的当前可验证快照（绝不包含预测帧）。"""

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
    decision: str  # "dispatch" | "wait" | "cancel" | "expire" | "fallback_terra"
    reason: str


def is_high_risk_action(action_raw: str, risk: str) -> bool:
    if risk in HIGH_RISK_CLASSES or risk not in SAFE_RISK_CLASSES:
        return True
    lower = action_raw.strip().lower()
    if lower.startswith(("done", "say", "escalate", "clear")):
        return True
    return any(p.search(action_raw) for p in IRREVERSIBLE_VERB_PATTERNS)


def split_action_and_candidate(raw_output: str) -> tuple[str, dict[str, Any] | None]:
    """分离立即可执行的当前动作文本与不可直接执行的后继 CANDIDATE JSON。

    保证返回的第一部分完全不含 CANDIDATE 行，不会进入原版 LineActionParser，
    也不会被写入已执行历史。
    """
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


def build_candidate(
    payload: dict[str, Any],
    *,
    task_id: str,
    intent_version: int,
    depends_on: str,
    basis_frame: int,
    now_ns: int,
) -> Candidate | None:
    """将模型输出的结构化候选校验并实例化；字段缺失或无效时返回 None。"""
    required = ("candidate_id", "action_raw", "precondition", "expected_feedback", "ttl_ms", "risk")
    if any(k not in payload for k in required):
        return None
    action_raw = str(payload["action_raw"]).strip()
    if not action_raw or "\n" in action_raw:
        # 第一版只允许准备单个后继动作，禁止塞入多行动作序列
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
    risk = str(payload["risk"]).strip()
    cand = Candidate(
        task_id=task_id,
        intent_version=intent_version,
        candidate_id=str(payload["candidate_id"]).strip(),
        depends_on=str(payload.get("depends_on") or depends_on).strip(),
        basis_frame=int(payload.get("basis_frame", basis_frame)),
        action_raw=action_raw,
        precondition=pre,
        expected_feedback=str(payload["expected_feedback"]).strip(),
        created_ns=now_ns,
        ttl_ms=ttl_ms,
        risk=risk,
        prepared_ns=now_ns,
    )
    return cand


def verify_candidate(
    cand: Candidate,
    state: RealStateSnapshot,
    *,
    parent_action_ok: bool | None,
    parent_done_frame: int | None,
    now_ns: int,
) -> VerifyResult:
    """派发前逐项核对候选动作；任何不确定均不得放行。"""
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
    # 必须基于前置动作之后且严格晚于依据帧的真实新画面
    if state.frame <= max(cand.basis_frame, parent_done_frame):
        return VerifyResult(False, "wait", "need_post_action_frame")

    pre = cand.precondition
    if not pre.has_checkable_evidence():
        return VerifyResult(False, "fallback_terra", "no_checkable_precondition")
    # Model metadata cannot opt out of a verified modal window.
    if state.modal_visible:
        return VerifyResult(False, "cancel", "modal_intercepted")
    if pre.app_frontmost is not None:
        if state.app_frontmost is None:
            return VerifyResult(False, "fallback_terra", "frontmost_unknown")
        if state.app_frontmost.lower() != pre.app_frontmost.lower():
            return VerifyResult(False, "cancel", f"wrong_app:{state.app_frontmost}")
    if pre.window_title_contains is not None:
        if state.window_title is None:
            return VerifyResult(False, "fallback_terra", "window_title_unknown")
        if pre.window_title_contains.lower() not in state.window_title.lower():
            return VerifyResult(False, "wait", "window_title_mismatch")
    if pre.requires_focus or pre.focus_role is not None or cand.risk == "reversible_edit":
        if state.focus_role is None:
            return VerifyResult(False, "fallback_terra", "focus_unknown")
        if pre.focus_role is not None and state.focus_role != pre.focus_role:
            return VerifyResult(False, "cancel", f"wrong_focus:{state.focus_role}")
    if pre.min_change_since_basis is not None:
        if state.change_since_basis is None:
            return VerifyResult(False, "fallback_terra", "change_unknown")
        if state.change_since_basis < pre.min_change_since_basis:
            return VerifyResult(False, "wait", "change_not_reached")
    if pre.max_recent_change is not None:
        if state.recent_change is None:
            return VerifyResult(False, "fallback_terra", "recent_change_unknown")
        if state.recent_change > pre.max_recent_change:
            return VerifyResult(False, "wait", "screen_not_settled")
    return VerifyResult(True, "dispatch", "all_preconditions_met")


@dataclass
class StreamingScheduler:
    """单一执行器下的可取消条件派发调度器。"""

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
            "fallback_terra": 0,
            "late_ignored": 0,
        }
    )

    def bump_intent(self, reason: str, now_ns: int) -> None:
        """用户改口、暂停或接管时先递增意图版本并作废当前候选。"""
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
        self.log("candidate_proposed", candidate_id=cand.candidate_id, depends_on=cand.depends_on, risk=cand.risk)
        return True

    def cancel_active(self, reason: str, now_ns: int) -> None:
        cand = self.current
        if cand is None or cand.state in TERMINAL_PRE_DISPATCH:
            return
        if cand.state in (CandidateState.DISPATCHED, CandidateState.VERIFIED):
            # 已发出的动作无法靠清空队列撤回，只记录状态待复查
            self.log("candidate_cancel_after_dispatch", candidate_id=cand.candidate_id, reason=reason)
            return
        cand.state = CandidateState.CANCELLED
        cand.cancel_reason = reason
        self.stats["cancelled"] += 1
        self.log(
            "candidate_cancelled",
            candidate_id=cand.candidate_id,
            reason=reason,
            cancel_ns=now_ns,
        )

    def try_dispatch(
        self,
        state: RealStateSnapshot,
        dispatch_fn: Callable[[Candidate], bool],
        now_ns: int,
    ) -> VerifyResult:
        cand = self.current
        if cand is None:
            return VerifyResult(False, "wait", "no_candidate")
        if cand.candidate_id in self.dispatched_ids:
            self.stats["late_ignored"] += 1
            return VerifyResult(False, "cancel", "duplicate_blocked")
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
            # 派发前最后一次核对取消状态与意图版本
            if cand.state != CandidateState.READY or state.intent_version != self.intent_version:
                self.cancel_active("last_moment_abort", now_ns)
                return VerifyResult(False, "cancel", "last_moment_abort")
            cand.state = CandidateState.DISPATCHED
            cand.dispatched_ns = now_ns
            self.dispatched_ids.add(cand.candidate_id)
            self.stats["dispatched"] += 1
            self.log("candidate_dispatched", candidate_id=cand.candidate_id, action_raw=cand.action_raw, frame=state.frame)
            ok = dispatch_fn(cand)
            if not ok:
                self.log("candidate_dispatch_error", candidate_id=cand.candidate_id)
            return res
        if res.decision == "expire":
            cand.state = CandidateState.EXPIRED
            cand.cancel_reason = res.reason
            self.stats["expired"] += 1
            self.log("candidate_expired", candidate_id=cand.candidate_id, reason=res.reason)
        elif res.decision == "cancel":
            self.cancel_active(res.reason, now_ns)
        elif res.decision == "fallback_terra":
            self.cancel_active(res.reason, now_ns)
            self.stats["fallback_terra"] += 1
            self.log("candidate_fallback", candidate_id=cand.candidate_id, reason=res.reason)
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
        if cand is None or cand.candidate_id != candidate_id:
            self.stats["late_ignored"] += 1
            return False
        if cand.state != CandidateState.DISPATCHED:
            self.stats["late_ignored"] += 1
            return False
        cand.state = CandidateState.VERIFIED
        cand.verified_ns = now_ns
        self.stats["verified"] += 1
        self.log("candidate_verified", candidate_id=candidate_id)
        return True
