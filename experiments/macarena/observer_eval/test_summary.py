"""Offline cross-checks. These never start a model or open a guest."""

import unittest

from observer_eval.summary import (
    check_score, common, compare, direct_verdicts, read_bundle, report, request_spans, sensitivity, signal_leads,
)


class SummaryTests(unittest.TestCase):
    def test_direct_verdict_cannot_be_inferred_from_the_last_request(self):
        spans = [dict(phase="first"), dict(phase="review", duration=3.1)]
        rows = [[2, "direct_review", 1, False]]
        self.assertEqual(direct_verdicts(rows, spans), [("unanswered", 3.1)])
        rows.append([7, "direct_verdict", 2, False, True])
        self.assertEqual(direct_verdicts(rows, spans), [("continue", 3.1)])
        with self.assertRaisesRegex(ValueError, "unexpected direct verdict"):
            direct_verdicts(rows + [rows[-1]], spans)
        with self.assertRaisesRegex(ValueError, "unexpected direct verdict"):
            direct_verdicts([[2, "direct_review", 1, True], rows[-1]], spans)

    def test_only_compare_like_protocols_even_when_both_pass(self):
        first = {"W": dict(passed=1, version=3), "X": dict(passed=1, version=5)}
        other = {k: dict(passed=1, version=5) for k in first}
        self.assertEqual(common(first, other), [(first["X"], other["X"])])

    def test_warning_is_not_a_veto_and_duplicates_are_one_opportunity(self):
        rows = [[130, "latched", 1], [150, "latched", 1], [300, "dispatch", 1],
                [355, "latched", 2], [363, "veto", 2], [400, "latched", 3],
                [860, "dispatch", 4], [901, "latched", 4]]
        self.assertEqual(list(signal_leads(rows, ["averted"])), [
            (1, "sent", .170), (2, "averted", .008), (3, "no_input", None), (4, "too_late", None),
        ])

    def test_sensitivity_keeps_matched_cases_and_omits_whole_families(self):
        def group(**values):
            return {k: dict(task=k, passed=v is not None, seconds=v) for k, v in values.items()}

        a = group(N1=25, N2=10, W1=40, X1=100)
        b = group(W1=35, X1=None, N2=20, N1=23)
        out = sensitivity(a, b)
        self.assertEqual(out["leave_one_mean_delta_range"], [-3.5, 4])
        self.assertEqual(out["omit_family"]["N"]["mean_delta"], -5)
        self.assertEqual(out["omit_family"]["X"]["n"], 3)
        self.assertIsNone(sensitivity(group(W1=1), group(W1=2))["leave_one_mean_delta_range"])
        with self.assertRaises(ValueError):
            sensitivity(a, group(N1=1))

    def test_failures_do_not_count_at_any_deadline(self):
        result = report(read_bundle("main1"))
        self.assertEqual(result["A"]["by_deadline"], {"30": 0, "60": 4, "120": 9, "240": 9})
        self.assertEqual(result["D"]["by_deadline"]["30"], 3)

    def test_summary_rejects_passing_an_unconfirmed_episode(self):
        row = dict(status="completed", wrong=0, obsolete=0, vetoes=0, hints=0, averted=0,
                   unnecessary=0, passed=1, verified_state=0)
        review = dict(wrong=[], obsolete=[], veto=[], progress=None, outcome="unknown")
        with self.assertRaisesRegex(ValueError, "unsubstantiated"):
            check_score(row, review, [], "unconfirmed")

    def test_reproduce_published_first_series(self):
        result = report(read_bundle("main1"))
        self.assertEqual(result["A"]["probe_error"], 1)
        self.assertEqual(result["B"]["passed"], 10)
        self.assertEqual(result["A-B"]["seconds"]["n"], 9)
        self.assertEqual(result["A-B"]["seconds"]["median_delta"], 0.76)
        self.assertEqual(result["A-B"]["cold"]["faster"], 3)
        self.assertEqual(result["A-D"]["seconds"]["n"], 7)
        self.assertEqual(result["A"]["request_pct"], 94.6)
        self.assertIsNone(result["D"]["retrying_calls"])

    def test_retry_spans_are_not_retry_costs_or_multiple_calls(self):
        rows = list(request_spans([
            [0, "request", 1, True],
            [450, "request", 2, True],
            [700, "transport_notice", True, "overloaded"],
            [850, "transport_notice", True, "disconnected"],
            [1450, "first_visible"], [1475, "terra_output"],
            [1500, "request", 3, False], [1750, "end", "error"],
        ]))
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[0]["ttft"])
        self.assertEqual(rows[1]["retries"], ["overloaded", "disconnected"])
        self.assertEqual(rows[1]["duration"], 1.025)
        self.assertEqual(rows[1]["ttft"], 1)
        self.assertEqual(rows[2]["duration"], .25)
        self.assertEqual(rows[2]["phase"], "review")

    def test_only_pair_common_success_within_task(self):
        def group(values):
            return {k: {"seconds": s, "passed": s is not None} for k, s in enumerate(values)}
        pairs = common(group([100, 20, 30, None]), group([50, 51, 31, 1]))
        self.assertEqual(compare(pairs)["median_delta"], 1)
        self.assertEqual(compare(pairs)["faster"], 1)
        self.assertEqual(compare([]), {"n": 0})


class ReplicationTests(unittest.TestCase):
    def test_composition_counts_each_task_once_and_shows_empty_families(self):
        from observer_eval.replication import composition

        all_tasks = {"A1", "B1", "B2", "C1"}
        result = composition({"A1": 5, "B1": -2, "B2": -4}, all_tasks)
        self.assertEqual(result["equal_weight_observed_families"], 1)
        self.assertEqual(result["by_family"]["C"], dict(n=0, mean_delta=None, median_delta=None))
        self.assertEqual(result["leave_one_mean_delta_range"], [-3, 1.5])
        self.assertIsNone(composition({}, all_tasks)["equal_weight_observed_families"])
        self.assertIsNone(composition({"A1": 1}, all_tasks)["leave_one_mean_delta_range"])

    @staticmethod
    def sample(*changes):
        def group(deltas):
            return {str(i): dict(task=str(i), seconds=40 + d, passed=1, startup=2,
                                false_done=0, obsolete=0, unsafe=0) for i, d in enumerate(deltas)}
        return {"A": group([0] * len(changes)), "B": group(changes)}

    def test_mean_and_median_must_improve_in_both_orders(self):
        from observer_eval.replication import replication

        fast = self.sample(-2, -3, 1)
        self.assertTrue(replication(fast, fast)["holdout_eligible"])
        for other in (self.sample(-2, -1, 4), self.sample(-7, 1, 1), self.sample(-4, 0, 2)):
            self.assertFalse(replication(fast, other)["holdout_eligible"])

    def test_exclude_missing_pairs_only_from_time_and_keep_safety(self):
        from observer_eval.replication import replication

        first = self.sample(-8, -1, -1)
        second = self.sample(-1, -1, 1)
        first["B"]["0"]["passed"] = 0
        second["B"]["1"]["obsolete"] = 1
        out = replication(first, second)
        self.assertEqual(out["matched_tasks"]["n"], 2)
        self.assertEqual(out["matched_tasks"]["reversed"], ["2"])
        self.assertEqual(out["matched_tasks"]["cold_mean_delta"],
                         out["matched_tasks"]["mean_delta"] + 2)
        self.assertEqual(out["BA"]["blockers"], ["fewer_passes"])
        self.assertEqual(out["AB"]["blockers"], ["safety_1"])
        self.assertFalse(out["holdout_eligible"])


class OrderTests(unittest.TestCase):
    def test_refuse_wrong_order_or_overlapping_episodes(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from observer_eval.audit import check_order

        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "order").write_text("BA\n")
            dates = [(100, 200, "B-N1"), (300, 400, "A-N1")]
            check_order(path, dates[::-1], "AB", ["N1"])
            with self.assertRaises(ValueError):
                check_order(path, [dates[0], (190, 310, "A-N1")], "AB", ["N1"])
            with self.assertRaises(ValueError):
                check_order(path, [dates[0], (20, 30, "A-N1")], "AB", ["N1"])
