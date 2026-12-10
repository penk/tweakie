"""Public local repair on the non-keyboard service-header project."""

import json
import os
import tempfile
import unittest
from pathlib import Path

import test_eco
import test_repair_workflow
from tweakie.project import copy_project, project_hashes


class SeedOpen(unittest.TestCase):
    invoke = test_eco.AdditiveEco.invoke

    def setUp(self):
        evidence = os.environ.get("TWEAKIE_SEED_EVIDENCE")
        if evidence:
            self.work = Path(evidence).resolve() / self._testMethodName
            self.work.mkdir(parents=True)
        else:
            scratch = tempfile.TemporaryDirectory()
            self.addCleanup(scratch.cleanup)
            self.work = Path(scratch.name).resolve()

    def fixture(self, *, blocked):
        import pcbnew as pcb

        source = test_repair_workflow.FIXTURE / "original/monitor.kicad_pcb"
        staged = copy_project(source, self.work / "input")
        settings = staged.with_suffix(".kicad_pro")
        project = json.loads(settings.read_text())
        project["net_settings"] = {
            "meta": {"version": 3},
            "classes": [{"name": "Default", "clearance": .2, "track_width": .32,
                         "via_diameter": .82, "via_drill": .4}],
        }
        settings.write_text(json.dumps(project))
        board = pcb.LoadBoard(str(staged))
        for item in list(board.GetTracks()):
            if max(item.GetStart().x, item.GetEnd().x) > pcb.FromMM(31):
                board.RemoveNative(item)
            else:
                item.SetLocked(True)

        def keepout(x, layers):
            zone = pcb.ZONE(board)
            zone.SetIsRuleArea(True)
            zone.SetDoNotAllowTracks(True)
            zone.SetDoNotAllowVias(True)
            layer_set = pcb.LSET()
            for layer in layers:
                layer_set.AddLayer(layer)
            zone.SetLayerSet(layer_set)
            shape = zone.Outline()
            shape.NewOutline()
            for first, last in ((x, -1), (x + .8, -1), (x + .8, 56), (x, 56)):
                shape.Append(pcb.FromMM(first), pcb.FromMM(last))
            board.Add(zone)

        if blocked:
            keepout(34, (pcb.F_Cu, pcb.B_Cu))
            # A plated ground lead connects both guard loops around J2.1.
            guard = ((40.73, 16.73), (43.27, 16.73), (43.27, 19.27),
                     (42, 19.27), (40.73, 19.27), (40.73, 16.73))
            for layer in (pcb.F_Cu, pcb.B_Cu):
                for first, last in [*zip(guard, guard[1:]), ((42, 19.27), (42, 20.54))]:
                    track = pcb.PCB_TRACK(board)
                    track.SetLayer(layer)
                    track.SetWidth(pcb.FromMM(.32))
                    track.SetStart(pcb.VECTOR2I(*(pcb.FromMM(value) for value in first)))
                    track.SetEnd(pcb.VECTOR2I(*(pcb.FromMM(value) for value in last)))
                    board.Add(track)
                    track.SetNet(board.FindNet("/GND"))
        else:
            keepout(32, (pcb.F_Cu,))
            keepout(37, (pcb.B_Cu,))
        self.assertTrue(pcb.SaveBoard(str(staged), board, True))
        return staged

    def test_scoped_repair_crosses_layers_with_native_dimensions(self):
        source = self.fixture(blocked=False)
        frozen = project_hashes(source)
        before, poses = test_eco.snapshot(source)
        result = self.invoke(2, "seed-open", source, "--net", "/SENSE", "--out", self.work / "repair",
                             "--step-mm", ".35", "--timeout", "25")
        self.assertEqual(test_eco.measured(result), (0, 1, 0))
        self.assertTrue(result["admitted"])
        receipt = json.loads(Path(result["seed_open"]).read_text())
        self.assertEqual((receipt["baseline"]["unconnected"], receipt["preserved_copper"]), (2, len(before)))
        self.assertEqual(set(receipt["candidate"]["opens_by_net"]), {"/GND"})
        now, current_poses = test_eco.snapshot(Path(result["board"]))
        self.assertEqual({name: now[name] for name in before}, before)
        self.assertEqual(current_poses, poses)
        new = [now[name] for name in now.keys() - before.keys()]
        self.assertEqual({item["net"] for item in new}, {"/SENSE"})
        self.assertEqual({item["layer"] for item in new if item["kind"] == "segment"}, {"F.Cu", "B.Cu"})
        self.assertTrue(any(item["kind"] == "via" for item in new))
        self.assertEqual({item["width"] for item in new if item["kind"] == "segment"}, {320000})
        self.assertEqual({(item["width"], item["drill"]) for item in new if item["kind"] == "via"}, {(820000, 400000)})
        self.assertEqual(project_hashes(source), frozen)

    def test_full_depth_barrier_preserves_input_and_reports_witnesses(self):
        source = self.fixture(blocked=True)
        frozen = project_hashes(source)
        result = self.invoke(2, "seed-open", source, "--net", "/SENSE", "--out", self.work / "blocked",
                             "--step-mm", ".5", "--timeout", "4")
        self.assertEqual(test_eco.measured(result), (0, 2, 0))
        self.assertFalse(result["admitted"])
        receipt = json.loads(Path(result["seed_open"]).read_text())
        self.assertEqual(receipt["proposed"], [])
        self.assertEqual([row["net"] for row in receipt["blocked"]], ["/SENSE"])
        terminals = receipt["blocked"][0]["terminal_access"]
        trapped, = [item for item in terminals if "J2" in item["description"]]
        available, = [item for item in terminals if item is not trapped]
        self.assertEqual(trapped["status"], "no_exit_in_sample")
        self.assertEqual(available["status"], "sampled_exit_available")
        self.assertTrue(any(row["kind"] == "copper" and row.get("net") == "/GND" and row.get("uuid")
                            for row in trapped["nearby_sample_blockers"]))
        self.assertTrue(any(probe["track_exits"] for probe in available["probes"]))
        self.assertEqual(project_hashes(Path(result["board"])), frozen)
        self.assertEqual(project_hashes(source), frozen)

    def test_terminal_access_can_name_native_board_edge(self):
        import pcbnew as pcb
        from tweakie.seed_open import Obstacles, Rules, _terminal_access

        source = self.fixture(blocked=False)
        board = pcb.LoadBoard(str(source))
        footprint = board.FindFootprintByReference("J2")
        footprint.SetPosition(pcb.VECTOR2I(pcb.FromMM(1.5), pcb.FromMM(18)))
        terminal, = [item for item in footprint.Pads() if item.GetNumber() == "1"]
        native_edges = {item.m_Uuid.AsString() for item in board.GetDrawings() if item.GetLayer() == pcb.Edge_Cuts}
        rules = Rules(source, board)
        obstacles = Obstacles(board, rules, pcb.FromMM(.30))
        result = _terminal_access(terminal, obstacles, "/SENSE", rules.dimensions("/SENSE"))
        self.assertTrue(any(row["kind"] == "edge_or_cutout" and row.get("uuid") in native_edges
                            for row in result["nearby_sample_blockers"]))
