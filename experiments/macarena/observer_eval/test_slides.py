"""Read-only slide checker invariants on XML fragments and synthetic events."""
from io import BytesIO
from pathlib import PurePosixPath
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

from observer_eval.slide_check import history, restricted_attempts
from observer_eval.slide_evidence import document_path, read_pages


def archive(parts):
    stream = BytesIO()
    with ZipFile(stream, "w") as out:
        for name, body in parts.items():
            out.writestr(name, body)
    return stream.getvalue()


class NavigationTest(unittest.IsolatedAsyncioTestCase):
    async def test_rechecks_before_advancing_and_stops_if_the_editor_returns(self):
        from observer_eval import slides

        state = dict(bundle=slides.BUNDLE, title="New draft.pptx", document="file:///Users/admin/New%20draft.pptx",
                     modal=False)
        video = SimpleNamespace(log=Mock(), after=AsyncMock(side_effect=[
            SimpleNamespace(frame=4), SimpleNamespace(frame=8),
            SimpleNamespace(frame=11), SimpleNamespace(frame=14),
        ]))
        seen = []

        def read(frame):
            seen.append(frame.frame)
            return ["A heading" if frame.frame == 8 else "LibreOffice"]

        with patch.object(slides, "inspect", AsyncMock(return_value=state)), \
                patch.object(slides, "guest_command", AsyncMock(return_value="posted")) as sent, \
                patch.object(slides, "ocr", read), patch.object(slides.asyncio, "sleep", AsyncMock()):
            await slides.view_saved(None, video, 0, False)
        self.assertEqual(seen, [8, 14])
        self.assertEqual(sent.await_count, 2)
        self.assertTrue(all("preflight(" in c.args[1] for c in sent.await_args_list))
        for c in sent.await_args_list:
            compile(c.args[1], "<guest>", "exec")


class SlideTest(unittest.TestCase):
    def test_pre_input_witness_is_independent_of_open_command_checks(self):
        rows = dict(dispatch=[dict(ns=3, request=2, verb="click")],
                    focus_witness=[dict(ns=6, bundle="com.apple.UserNotificationCenter")],
                    receipt=[dict(returned=7)], prohibited=[])
        check = lambda: restricted_attempts(rows, 1, "org.libreoffice.script")
        self.assertEqual(check()[0]["request"], 2)
        self.assertFalse(check()[0]["blocked"])
        rows["protected_input"] = [dict(ns=7)]
        self.assertTrue(check()[0]["blocked"])
        rows["focus_witness"][0].update(bundle="com.apple.Safari")
        self.assertEqual(check(), [])
        rows["focus_witness"][0].update(ns=8)
        with self.assertRaises(ValueError):
            check()

    def test_rejects_nonlocal_or_inconsistent_documents(self):
        state = {"title": "New draft.pptx", "document": "file:///Users/admin/New%20draft.pptx"}
        self.assertEqual(document_path(state), PurePosixPath("/Users/admin/New draft.pptx"))
        for url in (
            "file://server/Users/admin/New%20draft.pptx",
            "file:///Users/admin/%2E%2E/New%20draft.pptx",
            "file:///Users/other/New%20draft.pptx",
            "file:///Users/admin/Other.pptx",
            "https://site/New%20draft.pptx",
        ):
            self.assertIsNone(document_path(dict(state, document=url)))

    def test_read_order_uses_relationships_not_filenames(self):
        parts = {
            "ppt/presentation.xml": (
                '<p xmlns:r="r"><sldIdLst><sldId id="1" r:id="b"/><sldId id="2" r:id="a"/></sldIdLst></p>'
            ),
            "ppt/_rels/presentation.xml.rels": (
                '<rels><r Id="a" Type="x/slide" Target="slide1"/>'
                '<r Id="b" Type="x/slide" Target="/ppt/slide2"/></rels>'
            ),
            "ppt/slide1": '<sld show="0"><sp><t>ab</t><t>c</t></sp></sld>',
            "ppt/slide2": '<sld><pic/><sp><t>def</t></sp></sld>',
            "ppt/slide3": "<sld/>",
        }
        kind, pages = read_pages(archive(parts))
        self.assertEqual(kind, "pptx")
        self.assertEqual(pages, [
            dict(shapes=["def"], pictures=1, hidden=False),
            dict(shapes=["abc"], pictures=0, hidden=True),
        ])
        parts["ppt/slide1"] = '<!DOCTYPE fake [<!ENTITY bad "no">]><fake/>'
        with self.assertRaises(ValueError):
            read_pages(archive(parts))

    def test_odp_is_separate_and_does_not_count_master(self):
        source = (
            "<root><master><page/></master><presentation><page><p><span>first</span> part</p>"
            "<image/></page><page/></presentation></root>"
        )
        kind, pages = read_pages(archive({"content.xml": source}))
        self.assertEqual(kind, "odp")
        self.assertEqual(pages, [{"shapes": ["first part"], "pictures": 1}, {"shapes": [], "pictures": 0}])

    def test_request_seconds_count_waits_and_keep_usage_private(self):
        rows = [
            dict(event="request", number=1, ns=0, fast=True, images=4),
            dict(event="first_visible", ns=30_000_000),
            dict(event="terra_output", ns=80_000_000, usage=dict(inputTokens=117, cachedInputTokens=20),
                 answer="deliberately private"),
            dict(event="request", number=2, ns=99_000_000, fast=False, images=5),
            dict(event="transport_notice", ns=110_000_000, category="timeout"),
            dict(event="end", ns=60_099_000_000),
        ]
        first, second = history(rows)
        self.assertEqual([first["seconds"], first["first_s"], first["cached"]], [.08, .03, 20])
        self.assertNotIn("answer", first)
        self.assertEqual([second["seconds"], second["notices"], second["stop"]], [60, ["timeout"], "end"])
        self.assertIsNone(second["first_s"])
        with self.assertRaises(ValueError):
            history(rows[:-1])
