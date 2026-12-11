"""Verify named shape reports against saved native copper geometry."""

import json
import math
from pathlib import Path
import tempfile
import unittest

import pcbnew as pcb

import test_eco
import test_repair_workflow
from tweakie.critical import measure
from tweakie.project import copy_project, project_hashes


class PathShape(unittest.TestCase):
    invoke = test_eco.AdditiveEco.invoke

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.board = pcb.BOARD()
        self.net = pcb.NETINFO_ITEM(self.board, "SENSE")
        self.board.Add(self.net)
        self.spec = {"name": "Signal", "net": "SENSE", "start": ["J1", "1"], "end": ["J2", "1"]}

    def point(self, x, y):
        return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))

    def terminal(self, ref, at, layer, angle=0):
        fp = pcb.FOOTPRINT(self.board)
        fp.SetReference(ref)
        fp.SetLayer(layer)
        self.board.Add(fp)
        pad = pcb.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcb.PAD_ATTRIB_SMD)
        pad.SetShape(pcb.PAD_SHAPE_CIRCLE)
        pad.SetSize(self.point(1, 1))
        lands = pcb.LSET()
        lands.AddLayer(layer)
        pad.SetLayerSet(lands)
        fp.Add(pad)
        pad.SetNet(self.net)
        fp.SetOrientationDegrees(angle)
        fp.SetPosition(self.point(*at))

    def track(self, first, last, layer=pcb.F_Cu, middle=None):
        item = pcb.PCB_TRACK(self.board) if middle is None else pcb.PCB_ARC(self.board)
        item.SetStart(self.point(*first))
        item.SetEnd(self.point(*last))
        if middle is not None:
            item.SetMid(self.point(*middle))
        item.SetLayer(layer)
        item.SetWidth(pcb.FromMM(.25))
        self.board.Add(item)
        item.SetNet(self.net)
        return item

    def via(self, at):
        item = pcb.PCB_VIA(self.board)
        item.SetViaType(pcb.VIATYPE_THROUGH)
        item.SetLayerPair(pcb.F_Cu, pcb.B_Cu)
        item.SetPosition(self.point(*at))
        item.SetWidth(pcb.FromMM(.6))
        item.SetDrill(pcb.FromMM(.3))
        self.board.Add(item)
        item.SetNet(self.net)

    def inspect_saved(self, shape=None):
        path = self.work / "signal.kicad_pcb"
        self.assertTrue(pcb.SaveBoard(str(path), self.board, True))
        loaded = pcb.LoadBoard(str(path))
        spec = self.spec if shape is None else {**self.spec, "shape": shape}
        return measure(loaded, {"paths": [spec]}, pcb)["paths"]["Signal"]

    def test_equal_geometry_ignores_serialization_and_reports_a_pad_escape_turn(self):
        angle = math.degrees(math.atan(.5))
        self.terminal("J1", (5, 5), pcb.F_Cu)
        self.terminal("J2", (12, 3.5), pcb.B_Cu, angle)
        self.track((5, 5), (7, 5))
        self.track((7, 5), (7, 4.5))
        self.track((7, 4.5), (10, 4.5))
        self.via((10, 4.5))
        self.via((3, 5))  # An isolated same-net via is outside the named walk.
        self.track((10, 4.5), (12, 3.5), pcb.B_Cu)
        shape = {"frames": [{"angle_deg": 0}, {"reference": "J2"}]}
        before = self.inspect_saved(shape)["shape"]
        self.assertEqual(before["status"], "measured")
        self.assertEqual(before["bend_count"], 2)
        self.assertEqual([bend["direction"] for bend in before["bends"]], ["left", "right"])
        self.assertEqual([bend["turn_deg"] for bend in before["bends"]], [90, -90])
        self.assertEqual(before["bends"][0]["at_mm"], [7, 5])
        self.assertEqual(before["start_pad_leg_mm"], 2)
        self.assertEqual(before["end_pad_leg_mm"], math.sqrt(5))
        self.assertEqual(before["via_transitions"], 1)
        self.assertEqual(before["straight_leg_count"], 4)
        self.assertEqual(before["shortest_leg_mm"], .5)
        self.assertEqual(before["counterturn_count"], 1)
        self.assertEqual(before["short_counterturn_count"], 1)
        self.assertEqual(before["short_counterturns"][0]["intervening_leg_mm"], .5)
        self.assertAlmostEqual(before["frame_alignment"]["applicable_mm"], 5.5 + math.sqrt(5))
        self.assertEqual(before["frame_alignment"]["aligned_percent"], 100)

        # KiCad can split an existing line at a new junction or serialize
        # overlapping copper. The resulting route has the same centerline.
        self.track((5, 5), (6, 5))
        self.track((6, 5), (7, 5))
        self.assertEqual(self.inspect_saved(shape)["shape"], before)
        board_axes = self.inspect_saved({"frames": [{"angle_deg": 0}]})["shape"]["frame_alignment"]
        self.assertEqual(board_axes["aligned_mm"], 5.5)
        self.assertAlmostEqual(board_axes["applicable_mm"], before["straight_mm"])
        self.assertAlmostEqual(board_axes["aligned_percent"], 550 / before["straight_mm"])

    def test_equal_length_alternatives_leave_shape_unmeasured_without_failing_the_path(self):
        self.terminal("J1", (5, 5), pcb.F_Cu)
        self.terminal("J2", (9, 5), pcb.F_Cu)
        for middle in ((7, 3), (7, 7)):
            self.track((5, 5), middle)
            self.track(middle, (9, 5))
        baseline = self.inspect_saved()
        measured = self.inspect_saved({"frames": [{"angle_deg": 0}]})
        shape = measured.pop("shape")
        self.assertEqual(measured, baseline)
        self.assertEqual(measured["status"], "complete")
        self.assertEqual(shape["status"], "unmeasured")
        self.assertIn("Multiple saved centerlines", shape["findings"][0])
        self.assertIsNone(shape["frame_alignment"]["aligned_percent"])

    def test_arc_is_excluded_from_alignment_and_ends_the_turn_sequence(self):
        self.terminal("J1", (5, 5), pcb.F_Cu)
        self.terminal("J2", (11, 6), pcb.F_Cu)
        self.track((5, 5), (7, 5))
        self.track((7, 5), (9, 5), middle=(8, 4))
        self.track((9, 5), (11, 6))
        shape = self.inspect_saved({"frames": [{"angle_deg": 0}]})["shape"]
        self.assertEqual(shape["arc_count"], 1)
        self.assertAlmostEqual(shape["arc_mm"], math.pi)
        self.assertEqual(shape["bend_count"], 0)
        self.assertEqual(shape["straight_leg_count"], 2)
        self.assertAlmostEqual(shape["frame_alignment"]["applicable_mm"], 2 + math.sqrt(5))
        self.assertEqual(shape["frame_alignment"]["aligned_mm"], 2)

    def test_via_only_and_open_paths_have_no_alignment_score(self):
        self.terminal("J1", (5, 5), pcb.F_Cu)
        self.terminal("J2", (5, 5), pcb.B_Cu)
        options = {"frames": [{"angle_deg": 0}]}
        opened = self.inspect_saved(options)
        self.assertEqual(opened["status"], "unmeasured")
        self.assertIsNone(opened["shape"]["frame_alignment"]["aligned_percent"])
        self.via((5, 5))
        joined = self.inspect_saved(options)
        self.assertEqual(joined["status"], "complete")
        self.assertEqual(joined["shape"]["status"], "unmeasured")
        self.assertEqual(joined["shape"]["via_transitions"], 1)
        self.assertIsNone(joined["shape"]["bend_count"])
        self.assertEqual(joined["shape"]["frame_alignment"]["applicable_mm"], 0)
        self.assertIsNone(joined["shape"]["frame_alignment"]["aligned_percent"])

    def test_invalid_options_are_rejected_even_when_no_copper_is_present(self):
        self.terminal("J1", (5, 5), pcb.F_Cu)
        self.terminal("J2", (5, 5), pcb.B_Cu)
        for spec in ({"frames": []}, {"frames": [{"reference": "missing"}]},
                     {"frames": [{"angle_deg": True}]}, {"angle_tolerance_deg": 22.5},
                     {"short_counterturn_leg_mm": -1}, {"max_bends": 1}):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                self.inspect_saved(spec)

    def test_public_checks_and_brief_report_shapes_without_mutating_the_board(self):
        source = test_repair_workflow.FIXTURE / "original/monitor.kicad_pcb"
        board = copy_project(source, self.work / "input")
        before = project_hashes(board)
        critical = {"paths": [
            {"name": "Sense", "net": "/SENSE", "start": ["J1", "1"], "end": ["J2", "1"],
             "shape": {"frames": [{"angle_deg": 0}]}},
            {"name": "Return", "net": "/GND", "start": ["J1", "2"], "end": ["J2", "2"]},
        ]}
        checks = self.work / "checks.json"
        brief = self.work / "brief.json"
        checks.write_text(json.dumps(critical))
        brief.write_text(json.dumps({"critical": critical}))
        direct = self.invoke(0, "critical", board, "--checks", checks, "--out", self.work / "direct")
        verified = self.invoke(0, "verify", board, "--brief", brief, "--out", self.work / "verify")
        reports = [json.loads(Path(value["report"]).read_text())
                   for value in (direct["critical"], verified["verification"]["critical"])]
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0]["paths"]["Sense"]["shape"]["status"], "measured")
        self.assertNotIn("shape", reports[0]["paths"]["Return"])
        self.assertEqual(project_hashes(board), before)


if __name__ == "__main__":
    unittest.main()
