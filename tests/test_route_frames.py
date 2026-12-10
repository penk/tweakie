"""Public explicit local-frame links on a non-keyboard two-layer fixture."""

import json
from pathlib import Path
import tempfile
import unittest

import pcbnew as pcb

import test_eco
import test_repair_workflow
from tweakie.project import copy_project, project_hashes
from tweakie.route_frames import _axis_error


EXAMPLE_PLAN = Path(__file__).parent / "fixtures" / "route-frames" / "monitor-sense.json"


class RouteFrames(unittest.TestCase):
    invoke = test_eco.AdditiveEco.invoke

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name).resolve()
        source = test_repair_workflow.FIXTURE / "original/monitor.kicad_pcb"
        self.board = copy_project(source, self.work / "input")

    def plan(self, *, end_pad="1", name="connections.json"):
        plan = {"links": [{"start": {"reference": "J1", "pad": "1"},
                          "end": {"reference": "J2", "pad": end_pad},
                          "layer": "F.Cu", "frames": [{"angle_deg": 30}]}]}
        path = self.work / name
        path.write_text(json.dumps(plan))
        return path

    def run_plan(self, expected, plan, tag, *, board=None):
        return self.invoke(expected, "route-frames", board or self.board, "--connections", plan,
                           "--out", self.work / tag)

    def test_scoped_plan_preserves_other_copper_and_skips_rerun(self):
        board = pcb.LoadBoard(str(self.board))
        # Remove the two native straight J1–J2 links, keeping both complete J1–J3 branches.
        by_net = {}
        for item in board.GetTracks():
            if item.GetStart().y == item.GetEnd().y and max(item.GetStart().x, item.GetEnd().x) == pcb.FromMM(42):
                by_net[item.GetNetname()] = item
        self.assertEqual(set(by_net), {"/SENSE", "/GND"})
        for item in by_net.values():
            board.RemoveNative(item)
        self.assertTrue(pcb.SaveBoard(str(self.board), board, True))
        frozen = project_hashes(self.board)
        old, poses = test_eco.snapshot(self.board)
        plan = self.work / "repeated-connections.json"
        repeated = json.loads(EXAMPLE_PLAN.read_text(encoding="utf-8"))
        repeated["links"].append(repeated["links"][0])
        plan.write_text(json.dumps(repeated))
        result = self.run_plan(0, plan, "routed")
        self.assertEqual(test_eco.measured(result), (0, 1, 0))
        self.assertEqual(result["verification"]["status"], "incomplete")
        self.assertEqual(result["link_counts"], {"routed": 1, "connected_by_plan": 1})
        added, placed = test_eco.snapshot(result["board"])
        self.assertEqual({name: added[name] for name in old}, old)
        self.assertEqual(placed, poses)
        new = [copper for name, copper in added.items() if name not in old]
        self.assertGreaterEqual(len(new), 2)
        for copper in new:
            self.assertEqual((copper["net"], copper["layer"]), ("/SENSE", "F.Cu"))
            self.assertLessEqual(_axis_error(copper["start"], copper["end"], (30,)), .02)
        rerun = self.run_plan(0, plan, "rerun", board=result["board"])
        self.assertEqual(rerun["link_counts"], {"already_connected": 2})
        self.assertEqual(project_hashes(Path(rerun["board"])), project_hashes(Path(result["board"])))
        self.assertEqual(project_hashes(self.board), frozen)

    def test_rejects_cross_net_endpoint(self):
        frozen = project_hashes(self.board)
        result = self.run_plan(1, self.plan(end_pad="2"), "rejected")
        self.assertEqual(result["findings"], {"link_index": 0, "code": "net_mismatch",
                                             "start_net": "/SENSE", "end_net": "/GND"})
        self.assertEqual(project_hashes(self.board), frozen)

    def test_requires_multipart_pad_selector(self):
        board = pcb.LoadBoard(str(self.board))
        header = next(fp for fp in board.GetFootprints() if fp.GetReference() == "J1")
        prior = next(pad for pad in header.Pads() if pad.GetNumber() == "1")
        pad = pcb.PAD(header)
        pad.SetNumber(prior.GetNumber())
        pad.SetPosition(prior.GetPosition())
        pad.SetSize(pcb.VECTOR2I(pcb.FromMM(.8), pcb.FromMM(.8)))
        pad.SetShape(pcb.PAD_SHAPE_RECT)
        pad.SetAttribute(pcb.PAD_ATTRIB_SMD)
        pad.SetLayerSet(pcb.PAD.SMDMask())
        header.Add(pad)
        pad.SetNet(board.FindNet("/SENSE"))
        self.assertTrue(pcb.SaveBoard(str(self.board), board, True))
        result = self.run_plan(1, self.plan(), "ambiguous")
        self.assertEqual(result["findings"]["code"], "ambiguous_pad")
        self.assertEqual(len(result["findings"]["pad_centers_mm"]), 2)
        self.assertIn("plated_through_hole", result["findings"]["action"])


if __name__ == "__main__":
    unittest.main()
