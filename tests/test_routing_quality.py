"""Routing quality failures remain visible on an electrically closed board."""

import json
from pathlib import Path
import tempfile
import unittest

import pcbnew as pcb

import test_eco
import test_repair_workflow
from tweakie.project import copy_project, project_hashes
from tweakie.routing_quality import measure


class RoutingQuality(unittest.TestCase):
    invoke = test_eco.AdditiveEco.invoke

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name).resolve()
        source = test_repair_workflow.FIXTURE / "original/monitor.kicad_pcb"
        self.path = copy_project(source, self.work / "input")
        self.board = pcb.LoadBoard(str(self.path))
        self.branch = {"name": "Sensor tap", "net": "/SENSE", "tap": ["J3", "1"],
                       "trunk_start": ["J1", "1"], "trunk_end": ["J2", "1"], "max_branch_length_mm": 18}

    @staticmethod
    def point(x, y):
        return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))

    def track(self, start, end, layer):
        track = pcb.PCB_TRACK(self.board)
        track.SetStart(self.point(*start))
        track.SetEnd(self.point(*end))
        track.SetWidth(pcb.FromMM(.25))
        track.SetLayer(layer)
        self.board.Add(track)
        track.SetNet(self.board.FindNet("/SENSE"))

    def fixture(self):
        for track in list(self.board.GetTracks()):
            if track.GetNetname() == "/SENSE":
                self.board.RemoveNative(track)
        self.track((16, 18), (42, 18), pcb.F_Cu)
        self.track((28, 35), (28, 18), pcb.B_Cu)
        via = pcb.PCB_VIA(self.board)
        via.SetPosition(self.point(28, 18))
        via.SetViaType(pcb.VIATYPE_THROUGH)
        via.SetLayerPair(pcb.F_Cu, pcb.B_Cu)
        via.SetWidth(pcb.FromMM(.8))
        via.SetDrill(pcb.FromMM(.4))
        self.board.Add(via)
        via.SetNet(self.board.FindNet("/SENSE"))
        self.assertTrue(pcb.SaveBoard(str(self.path), self.board, True))
        return via

    def brief(self, name, maximum, branch_length):
        path = self.work / f"{name}.json"
        path.write_text(json.dumps({"routing_quality": {"max_vias": maximum,
                                   "branches": [{**self.branch, "max_branch_length_mm": branch_length}]}}))
        return path

    def test_splits_the_trunk_at_the_tap_and_checks_whole_board_vias(self):
        self.fixture()
        frozen = project_hashes(self.path)
        relaxed = self.brief("allowed", 1, 18)
        passed = self.invoke(0, "verify", self.path, "--brief", relaxed, "--out", self.work / "pass")
        check = passed["verification"]["routing_quality"]
        self.assertEqual(check["vias"]["total"], 1)
        branch = json.loads(Path(check["report"]).read_text())["branches"]["Sensor tap"]
        self.assertEqual(branch["branch_length_mm"], 17)
        self.assertEqual(branch["trunk_length_mm"], 26)
        self.assertEqual((branch["join_mm"], branch["join_layer"], branch["vias"]),
                         ([28, 18], "F.Cu", 1))

        strict = self.brief("over-budget", 0, 16)
        failed = self.invoke(2, "verify", self.path, "--brief", strict, "--out", self.work / "fail")
        self.assertEqual(test_eco.measured(failed), (0, 0, 0))
        check = failed["verification"]["routing_quality"]
        self.assertEqual(check["vias"], {"status": "incomplete", "total": 1, "max_vias": 0})
        self.assertEqual(check["findings"]["Sensor tap"]["branch_length_mm"], 17)
        self.assertEqual(project_hashes(self.path), frozen)

    def test_implicit_layer_overlap_and_centerline_loop_do_not_pass(self):
        via = self.fixture()
        self.board.RemoveNative(via)
        result = measure(self.board, {"branches": [self.branch]}, pcb)["branches"]["Sensor tap"]
        self.assertEqual(result["status"], "unmeasured")
        self.assertNotIn("branch_length_mm", result)
        self.board = pcb.LoadBoard(str(self.path))
        self.track((25, 18), (29, 14), pcb.F_Cu)
        self.track((29, 14), (33, 18), pcb.F_Cu)
        result = measure(self.board, {"branches": [self.branch]}, pcb)["branches"]["Sensor tap"]
        self.assertEqual(result["status"], "unmeasured")
        self.assertIn("loop", result["findings"][0])
        self.board = pcb.LoadBoard(str(self.path))
        self.track((31, 18.1), (38, 18.1), pcb.F_Cu)
        result = measure(self.board, {"branches": [self.branch]}, pcb)["branches"]["Sensor tap"]
        self.assertEqual(result["status"], "unmeasured")
        self.assertIn("touches without a measured local centerline junction", result["findings"][0])

    def test_centered_plated_pad_joins_layers_without_counting_as_a_via(self):
        branch = {**self.branch, "max_branch_length_mm": 25}
        result = measure(self.board, {"max_vias": 0, "branches": [branch]}, pcb)
        tap = result["branches"]["Sensor tap"]
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["vias"]["total"], 0)
        self.assertEqual(tap["vias"], 0)
        self.assertEqual(len(tap["plated_pad_uuids"]), 1)
        self.assertAlmostEqual(tap["branch_length_mm"], 22.13921066)

    def test_local_route_does_not_report_completion_when_quality_fails(self):
        self.fixture()
        strict = self.brief("strict", 0, 16)
        plan = self.work / "plan.json"
        plan.write_text(json.dumps({"links": [{"start": {"reference": "J1", "pad": "1"},
                                   "end": {"reference": "J2", "pad": "1"},
                                   "layer": "F.Cu", "frames": [{"angle_deg": 0}]}]}))
        scoped = self.invoke(2, "route-frames", self.path, "--connections", plan, "--brief", strict,
                             "--out", self.work / "frames")
        self.assertEqual(scoped["link_counts"], {"already_connected": 1})
        self.assertEqual(test_eco.measured(scoped), (0, 0, 0))
        self.assertEqual(scoped["verification"]["routing_quality"]["status"], "incomplete")
        seeded = self.invoke(2, "seed-open", self.path, "--net", "/SENSE", "--brief", strict,
                             "--out", self.work / "seed")
        self.assertEqual(test_eco.measured(seeded), (0, 0, 0))
        self.assertEqual(seeded["verification"]["routing_quality"]["status"], "incomplete")


if __name__ == "__main__":
    unittest.main()
