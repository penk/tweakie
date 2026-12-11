"""Public explicit local-frame links on a non-keyboard two-layer fixture."""

import json
from pathlib import Path
import tempfile
import unittest

import pcbnew as pcb

import test_eco
import test_repair_workflow
from tweakie.project import copy_project, project_hashes
from tweakie.route_frames import _axis_error, _group_changes, _new_findings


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
        model = pcb.FP_3DMODEL()
        model_path = Path("3d-models/nested/header.step")
        model.m_Filename = "${KIPRJMOD}/" + model_path.as_posix()
        board.FindFootprintByReference("J1").Add3DModel(model)
        asset = self.board.parent / model_path
        asset.parent.mkdir(parents=True)
        asset.write_bytes(b"fixture 3D model")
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
        self.assertEqual((Path(result["board"]).parent / model_path).read_bytes(), asset.read_bytes())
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

    def plane_fixture(self, *, filled, island=False):
        if int(pcb.Version().split(".", 1)[0]) < 10:
            self.skipTest("Exact native pad group membership with a filled zone requires KiCad 10")
        target = copy_project(self.board, self.work / ("filled" if filled else "unfilled"))
        board = pcb.LoadBoard(str(target))
        for item in list(board.GetTracks()):
            board.RemoveNative(item)
        pads = {}
        for ref, x, y, angle in (("J1", 30, 20, -90), ("J2", 30, 38, 90), ("J3", 40, 20, 90)):
            part = board.FindFootprintByReference(ref)
            part.SetOrientationDegrees(angle)
            part.SetPosition(pcb.VECTOR2I_MM(x, y))
            pads[ref] = part.FindPadByNumber("2").m_Uuid.AsString()

        def zone(points, retain_island=False):
            plane = pcb.ZONE(board)
            plane.SetLayer(pcb.B_Cu)
            plane.SetZoneName("Fixture island" if retain_island else "Fixture ground")
            plane.SetPadConnection(pcb.ZONE_CONNECTION_FULL)
            if retain_island:
                plane.SetIslandRemovalMode(pcb.ISLAND_REMOVAL_MODE_NEVER)
            outline = plane.Outline()
            outline.NewOutline()
            for x, y in points:
                outline.Append(pcb.FromMM(x), pcb.FromMM(y))
            board.Add(plane)
            plane.SetNet(board.FindNet("/GND"))

        # Two grounded lobes joined by a narrow passage. A vertical B.Cu
        # J1.1–J2.1 trace fits all obstacles but splits the passage on refill.
        zone(((25.5, 18), (29, 18), (29, 28.6), (31.5, 28.6), (31.5, 28),
              (35, 28), (35, 40), (31.5, 40), (31.5, 29.4), (29, 29.4), (29, 30), (25.5, 30)))
        if island:
            zone(((49, 24), (53, 24), (53, 28), (49, 28)), retain_island=True)
        if filled:
            self.assertTrue(board.BuildConnectivity())
            self.assertTrue(pcb.ZONE_FILLER(board).Fill(board.Zones()))
        self.assertTrue(pcb.SaveBoard(str(target), board, True))
        return target, pads

    def plane_plan(self, *ends):
        plan = {"links": [{"start": {"reference": "J1", "pad": "1"},
                          "end": {"reference": end, "pad": "1"},
                          "layer": "B.Cu", "frames": [{"angle_deg": 0}]} for end in ends]}
        path = self.work / "plane-links.json"
        path.write_text(json.dumps(plan))
        return path

    def test_refill_and_split_preserve_unrelated_plane_connections(self):
        plan = self.plane_plan("J3", "J2")
        for filled in (False, True):
            with self.subTest(filled=filled):
                source, pads = self.plane_fixture(filled=filled)
                frozen = project_hashes(source)
                result = self.run_plan(2, plan, f"plane-{filled}", board=source)
                self.assertEqual(result["link_counts"], {"routed": 1, "rejected": 1})
                readback = json.loads(Path(result["frame_routes"]).read_text())
                self.assertEqual([batch["status"] for batch in readback["batches"]],
                                 ["split", "admitted", "rejected"])
                self.assertEqual(readback["baseline"]["unconnected"], 3)
                self.assertEqual(result["remaining_opens"], 2)
                unsafe = readback["batches"][2]
                self.assertEqual(unsafe["findings"]["outside_plan_open_changes"], {"/GND": [1, 2]})
                lost, = unsafe["findings"]["lost_pad_connections"]
                self.assertEqual(lost["net"], "/GND")
                self.assertEqual(set(lost["pad_uuids"]), {pads["J1"], pads["J2"]})
                self.assertEqual({(pad["reference"], pad["pad"]) for pad in lost["pads"]},
                                 {("J1", "2"), ("J2", "2")})
                board = pcb.LoadBoard(result["board"])
                saved, = list(board.GetTracks())
                self.assertEqual(saved.GetStart().y, saved.GetEnd().y)
                self.assertEqual(project_hashes(source), frozen)
                rerun = self.run_plan(2, plan, f"plane-rerun-{filled}", board=result["board"])
                self.assertEqual(rerun["link_counts"], {"already_connected": 1, "rejected": 1})
                self.assertEqual(project_hashes(Path(rerun["board"])), project_hashes(Path(result["board"])))

    def test_an_existing_plane_warning_remains_visible_on_checked_partial_route(self):
        source, _ = self.plane_fixture(filled=False, island=True)
        result = self.run_plan(2, self.plane_plan("J3"), "island", board=source)
        self.assertEqual(result["link_counts"], {"routed": 1})
        self.assertEqual(result["verification"]["violations"], 1)
        report = json.loads(Path(result["frame_routes"]).read_text())
        inherited, = report["inherited_plane_warnings"]
        self.assertEqual(inherited["type"], "isolated_copper")
        self.assertEqual(report["batches"][0]["findings"]["new_native_violations"], [])

    def test_equal_counts_can_hide_a_split_and_join_on_the_same_net(self):
        before = {"GND": {"A": "A", "B": "A", "C": "C", "D": "D"}}
        after = {"GND": {"A": "A", "B": "B", "C": "C", "D": "C"}}
        self.assertEqual(list(_group_changes(before, after)), [{"net": "GND", "pad_uuids": ["A", "B"]}])
        self.assertEqual(list(_group_changes(after, before)), [{"net": "GND", "pad_uuids": ["C", "D"]}])

    def test_inheritance_requires_an_exact_warning_at_the_same_position(self):
        prior = {"type": "isolated_copper", "severity": "warning",
                 "items": [{"uuid": "zone", "pos": {"x": 1, "y": 2}}]}
        shifted = {**prior, "items": [{"uuid": "zone", "pos": {"x": 1, "y": 3}}]}
        self.assertEqual(_new_findings([prior, shifted, prior], [prior]), [shifted, prior])


if __name__ == "__main__":
    unittest.main()
