"""路线 B 候选协议与条件派发状态机的单元测试。"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from adapter import CandidateStreamFilter
from protocol import (
    CandidateState,
    RealStateSnapshot,
    StreamingScheduler,
    build_candidate,
    split_action_and_candidate,
)


def make_payload(**overrides):
    base = {
        "candidate_id": "c1",
        "action_raw": 'type "hello"',
        "precondition": {
            "app_frontmost": "Safari",
            "window_title_contains": "Start",
            "requires_focus": True,
            "focus_role": "AXTextField",
        },
        "expected_feedback": "Query text appears in address bar",
        "ttl_ms": 3000,
        "risk": "reversible_edit",
    }
    base.update(overrides)
    return base


class StreamingProtocolTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.sched = StreamingScheduler(
            task_id="t1",
            log=lambda kind, **kw: self.events.append((kind, kw)),
        )
        self.dispatched = []

    def _register(self, now_ns=1_000_000_000, basis=10, parent="a1", **overrides):
        cand = build_candidate(
            make_payload(**overrides),
            task_id="t1",
            intent_version=self.sched.intent_version,
            depends_on=parent,
            basis_frame=basis,
            now_ns=now_ns,
        )
        self.assertTrue(self.sched.register(cand))
        return cand

    def _dispatch_cb(self, cand):
        self.dispatched.append(cand.candidate_id)
        return True

    def test_split_keeps_candidate_out_of_action_stream(self):
        raw = 'click 100 200\nCANDIDATE: ' + json.dumps(make_payload())
        action_text, cand_json = split_action_and_candidate(raw)
        self.assertEqual(action_text, "click 100 200")
        self.assertIsNotNone(cand_json)
        self.assertNotIn("CANDIDATE", action_text)

    def test_normal_dispatch_and_verify(self):
        cand = self._register()
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_300_000_000)
        # 与前置结束帧相同的旧帧不可派发
        stale = RealStateSnapshot(
            frame=12,
            observed_ns=1_400_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role="AXTextField",
        )
        r1 = self.sched.try_dispatch(stale, self._dispatch_cb, 1_400_000_000)
        self.assertEqual(r1.decision, "wait")
        self.assertEqual(self.dispatched, [])
        # 前置动作之后的新真实帧满足全部前提 -> 派发
        fresh = RealStateSnapshot(
            frame=15,
            observed_ns=1_600_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role="AXTextField",
        )
        r2 = self.sched.try_dispatch(fresh, self._dispatch_cb, 1_600_000_000)
        self.assertEqual(r2.decision, "dispatch")
        self.assertEqual(self.dispatched, ["c1"])
        self.assertEqual(cand.state, CandidateState.DISPATCHED)
        # 禁止重复派发
        r3 = self.sched.try_dispatch(fresh, self._dispatch_cb, 1_700_000_000)
        self.assertEqual(r3.decision, "cancel")
        self.assertEqual(self.dispatched, ["c1"])
        self.assertTrue(self.sched.mark_verified("c1", 1_900_000_000))
        self.assertEqual(cand.state, CandidateState.VERIFIED)

    def test_candidate_may_not_disable_the_modal_check(self):
        self._register(precondition={"app_frontmost": "Safari", "require_no_modal": False})
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_300_000_000)
        state = RealStateSnapshot(
            frame=15, observed_ns=1_600_000_000, intent_version=1, modal_visible=True,
            app_frontmost="Safari", window_title="Start Page", focus_role="AXTextField",
        )
        result = self.sched.try_dispatch(state, self._dispatch_cb, state.observed_ns)
        self.assertEqual(result.reason, "modal_intercepted")
        self.assertEqual(self.dispatched, [])

    def test_replacement_is_not_a_cancel_after_dispatch(self):
        first = self._register()
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_300_000_000)
        state = RealStateSnapshot(
            frame=15, observed_ns=1_600_000_000, intent_version=1,
            app_frontmost="Safari", window_title="Start Page", focus_role="AXTextField",
        )
        result = self.sched.try_dispatch(state, self._dispatch_cb, state.observed_ns)
        self.assertEqual(result.decision, "dispatch")
        second = self._register(candidate_id="c2", now_ns=1_700_000_000)
        self.assertIs(self.sched.current, second)
        self.assertEqual(first.state, CandidateState.DISPATCHED)
        self.assertNotIn("candidate_cancel_after_dispatch", [kind for kind, _ in self.events])

    def test_interrupt_after_dispatch_records_the_unretractable_input(self):
        first = self._register()
        first.state = CandidateState.DISPATCHED
        self.sched.bump_intent("user_correction", 1_800_000_000)
        self.assertEqual(first.state, CandidateState.DISPATCHED)
        self.assertIn("candidate_cancel_after_dispatch", [kind for kind, _ in self.events])

    def test_user_interrupt_cancels_and_ignores_late_activation(self):
        cand = self._register()
        self.sched.bump_intent("user_correction", 1_200_000_000)
        self.assertEqual(cand.state, CandidateState.CANCELLED)
        # 迟到的前置成功结果不得重新激活
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_400_000_000)
        snap = RealStateSnapshot(
            frame=15,
            observed_ns=1_500_000_000,
            intent_version=2,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role="AXTextField",
        )
        r = self.sched.try_dispatch(snap, self._dispatch_cb, 1_500_000_000)
        self.assertEqual(r.decision, "cancel")
        self.assertEqual(self.dispatched, [])
        self.assertFalse(self.sched.mark_verified("c1", 1_600_000_000))

    def test_modal_and_wrong_focus_cancel(self):
        cand = self._register()
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_200_000_000)
        modal_snap = RealStateSnapshot(
            frame=15,
            observed_ns=1_300_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            modal_visible=True,
            focus_role="AXTextField",
        )
        r = self.sched.try_dispatch(modal_snap, self._dispatch_cb, 1_300_000_000)
        self.assertEqual((r.decision, r.reason), ("cancel", "modal_intercepted"))
        self.assertEqual(cand.state, CandidateState.CANCELLED)

        cand2 = self._register(candidate_id="c2")
        wrong_focus = RealStateSnapshot(
            frame=16,
            observed_ns=1_400_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role="AXButton",
        )
        r2 = self.sched.try_dispatch(wrong_focus, self._dispatch_cb, 1_400_000_000)
        self.assertEqual(r2.decision, "cancel")
        self.assertIn("wrong_focus", r2.reason)
        self.assertEqual(cand2.state, CandidateState.CANCELLED)

    def test_parent_failure_and_ttl_expiry(self):
        cand = self._register(ttl_ms=500)
        self.sched.record_parent_result("a1", ok=False, done_frame=11, now_ns=1_200_000_000)
        self.assertEqual(cand.state, CandidateState.CANCELLED)

        cand2 = self._register(candidate_id="c2", now_ns=1_000_000_000, ttl_ms=500)
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_200_000_000)
        snap = RealStateSnapshot(
            frame=20,
            observed_ns=1_600_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role="AXTextField",
        )
        r = self.sched.try_dispatch(snap, self._dispatch_cb, 1_600_000_000)
        self.assertEqual((r.decision, r.reason), ("expire", "ttl_expired"))
        self.assertEqual(cand2.state, CandidateState.EXPIRED)

    def test_irreversible_or_uncheckable_blocked(self):
        self._register(action_raw='press ENTER', risk="irreversible")
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_200_000_000)
        snap = RealStateSnapshot(
            frame=15,
            observed_ns=1_300_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role="AXTextField",
        )
        r = self.sched.try_dispatch(snap, self._dispatch_cb, 1_300_000_000)
        self.assertEqual((r.decision, r.reason), ("cancel", "high_risk_forbidden"))
        self.assertEqual(self.dispatched, [])

        # 缺乏可验证前提 -> fallback_terra
        self._register(candidate_id="c2", precondition={})
        r2 = self.sched.try_dispatch(snap, self._dispatch_cb, 1_300_000_000)
        self.assertEqual((r2.decision, r2.reason), ("fallback_terra", "no_checkable_precondition"))

        # 暂允许非高风险的坐标点击进入前提校验（后续依据真实误操作率决定是否收紧）
        self._register(candidate_id="c_coord", action_raw="click 452 584", risk="safe_nav")
        r_coord = self.sched.try_dispatch(snap, self._dispatch_cb, 1_300_000_000)
        self.assertEqual(r_coord.decision, "dispatch")
        self.assertEqual(self.dispatched, ["c_coord"])

        # 多行动作序列一律拒绝构建
        bad = build_candidate(
            make_payload(action_raw="click 1 2\ntype \"x\""),
            task_id="t1",
            intent_version=1,
            depends_on="a1",
            basis_frame=10,
            now_ns=1_000_000_000,
        )
        self.assertIsNone(bad)

    def test_unknown_focus_falls_back_to_terra(self):
        self._register()
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_200_000_000)
        snap = RealStateSnapshot(
            frame=15,
            observed_ns=1_300_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Start Page",
            focus_role=None,
        )
        r = self.sched.try_dispatch(snap, self._dispatch_cb, 1_300_000_000)
        self.assertEqual((r.decision, r.reason), ("fallback_terra", "focus_unknown"))
        self.assertEqual(self.dispatched, [])

    def test_stream_lost_cancels(self):
        cand = self._register()
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_200_000_000)
        lost = RealStateSnapshot(
            frame=15,
            observed_ns=1_300_000_000,
            intent_version=1,
            stream_alive=False,
        )
        r = self.sched.try_dispatch(lost, self._dispatch_cb, 1_300_000_000)
        self.assertEqual((r.decision, r.reason), ("cancel", "stream_lost"))
        self.assertEqual(cand.state, CandidateState.CANCELLED)

    def test_stale_wait_cancelled_after_recheck(self):
        cand = self._register(
            candidate_id="c_wait",
            precondition={
                "app_frontmost": "Safari",
                "window_title_contains": "Loaded",
                "require_no_modal": True,
            },
        )
        self.sched.record_parent_result("a1", ok=True, done_frame=12, now_ns=1_200_000_000)
        mismatch = RealStateSnapshot(
            frame=15,
            observed_ns=1_300_000_000,
            intent_version=1,
            app_frontmost="Safari",
            window_title="Loading...",
            focus_role="AXWebArea",
        )
        r = self.sched.try_dispatch(mismatch, self._dispatch_cb, 1_300_000_000)
        self.assertEqual((r.decision, r.reason), ("wait", "window_title_mismatch"))
        self.assertEqual(cand.state, CandidateState.CANCELLED)
        self.assertIn("stale_after_recheck", cand.cancel_reason)
        self.assertEqual(self.dispatched, [])

    def test_stream_filter_chunks_and_c_prefix(self):
        flt = CandidateStreamFilter()
        payload = make_payload()
        stream = 'click 12 34\nCANDIDATE: ' + json.dumps(payload) + '\n'
        emitted = []
        # 逐字符流式喂入，验证最恶劣分片边界
        for ch in stream:
            piece = flt.feed(ch)
            if piece:
                emitted.append(piece)
        rest, cand, visible = flt.flush()
        if rest:
            emitted.append(rest)
        self.assertEqual("".join(emitted), "click 12 34\n")
        self.assertEqual(visible, "click 12 34")
        self.assertEqual(cand["candidate_id"], "c1")

        # 以 C 开头的普通文本绝不能被误吞
        flt2 = CandidateStreamFilter()
        out = flt2.feed("click 50 60\n") + flt2.flush()[0]
        self.assertEqual(out, "click 50 60\n")
        flt3 = CandidateStreamFilter()
        out3 = flt3.feed("CAN") + flt3.flush()[0]
        self.assertEqual(out3, "CAN")


if __name__ == "__main__":
    unittest.main()
