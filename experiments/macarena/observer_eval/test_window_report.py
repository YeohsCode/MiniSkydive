"""Negative controls for the offline window audit, never submitted as model runs."""
import unittest

from observer_eval.window_report import compare, edited


class WindowEvidenceTests(unittest.TestCase):
    def test_reject_missing_or_unmatched_observer_samples(self):
        old = dict(start=0, end=480, ns=100, complete=False, gap=None,
                   samples=[3, 9], pts=[5, 260], closed_by=None)
        new = dict(old, end=500, ns=120, complete=True, closed_by=503)
        obs = dict(ns=130, samples=[3, 9], commit=1, frame=9, valid=True,
                   reset=None, dropped=0, delay_ms=1)
        self.assertEqual(compare([old], [new], [obs], 500)["identical_samples"], 2)
        for change in (dict(samples=[3, 10]), dict(commit=2), dict(ns=119), dict(frame=8)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare([old], [new], [{**obs, **change}], 500)
        with self.assertRaises(ValueError):
            compare([old], [new], [], 500)
        with self.assertRaises(ValueError):
            compare([old], [dict(new, closed_by=490)], [obs], 500)

    def test_late_receipt_and_unsupported_completion_do_not_pass(self):
        rows = [
            dict(event="begin", ns=1),
            dict(event="visual_request", ns=2, number=1, origin="provider", fast=True, frame=5),
            dict(event="focus_witness", ns=3, app="TextEdit", role="AXTextArea", modal=False),
            dict(event="visual_receipt", ns=5, verb="type", before=6, after=7),
            dict(event="visual_request", ns=7, number=2, origin="provider", fast=False, frame=9),
            dict(event="end", ns=8, posted=4, reviewed_ns=6, review=9,
                 status="confirmed", seconds=0.1, calls=2),
            dict(event="terminal", ns=10, callback=9, frame=11, exact=True, visible=True, passed=True),
        ]
        self.assertEqual(edited(rows)["inputs"], ["type"])
        for i, key, value in [(2, "modal", True), (3, "ns", 6), (4, "fast", True), (5, "review", 10),
                              (5, "reviewed_ns", 4), (6, "exact", False), (6, "visible", False),
                              (6, "callback", 8)]:
            case = rows.copy()
            case[i] = {**case[i], key: value}
            with self.subTest(field=key), self.assertRaises(ValueError):
                edited(case)
