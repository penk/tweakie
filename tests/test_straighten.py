import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pcbnew as pcb

import test_eco
from tweakie._router_board import load_board, save_board
from tweakie.mechanical import MM
from tweakie.project import project_hashes, sha256
from tweakie.straighten import _contacts, _proposals, _score, straighten
from tweakie.verification import verify


FIXTURE = Path(__file__).parent / "fixtures" / "repair" / "original"
SIGNAL = "4315b23a-a32a-4a7e-b760-0ecbb092df69"
JAG = [(16, 18), (22, 18), (24, 16), (28, 16), (30, 18), (42, 18)]


def _point(xy):
    return pcb.VECTOR2I(*(pcb.FromMM(value) for value in xy))


def _track(board, first, last, name, layer):
    segment = pcb.PCB_TRACK(board)
    segment.SetStart(_point(first))
    segment.SetEnd(_point(last))
    segment.SetLayer(layer)
    segment.SetNet(board.FindNet(name))
    segment.SetWidth(pcb.FromMM(.2))
    board.Add(segment)
    return segment.m_Uuid.AsString()


def _stretch(uuids, name="J1.1 to J2.1"):
    return {"name": name, "net": "/SENSE", "layer": "F.Cu", "track_uuids": uuids,
            "frames": [{"angle_deg": 0}]}


def _plan(path, ids, *stretches):
    return {"provenance": {"board_sha256": sha256(path), "source": "fixture-generated tracks",
                           "generated_track_uuids": ids},
            "stretches": list(stretches or (_stretch(ids),))}


class Straightening(unittest.TestCase):
    invoke = test_eco.AdditiveEco.invoke

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        shutil.copytree(FIXTURE, self.work / "input")
        self.source = self.work / "input" / "monitor.kicad_pcb"

    def fixture(self, path=JAG, *, edit=None):
        board = load_board(self.source)
        original = next(t for t in board.GetTracks() if t.m_Uuid.AsString() == SIGNAL)
        board.RemoveNative(original)
        uuids = [_track(board, a, b, "/SENSE", pcb.F_Cu) for a, b in zip(path, path[1:])]
        if edit is not None:
            edit(board)
        save_board(self.source, board)
        return uuids

    def plan_file(self, plan):
        path = self.work / "plan.json"
        path.write_text(json.dumps(plan))
        return path

    def test_public_zigzag_improves_and_is_idempotent(self):
        ids = self.fixture()
        before, footprints = test_eco.snapshot(self.source)
        original = project_hashes(self.source)
        inventory = self.invoke(0, "inspect", self.source, "--copper-net", "/SENSE")
        self.assertEqual(inventory["board_sha256"], original[self.source.name])
        self.assertEqual({row["uuid"] for row in inventory["copper"] if row["layer"] == "F.Cu"}, set(ids))
        self.assertTrue(all(row["kind"] == "track" and not row["locked"] for row in inventory["copper"]))
        plan = self.plan_file(_plan(self.source, ids))
        result = self.invoke(0, "straighten", self.source, "--plan", plan, "--out", self.work / "first")
        self.assertEqual(test_eco.measured(result), (0, 0, 0))
        receipt = json.loads(Path(result["straightening"]).read_text())
        stretch = receipt["stretches"][0]
        self.assertEqual(stretch["before"]["corners"], 4)
        self.assertEqual(stretch["after"]["corners"], 0)
        self.assertEqual(stretch["after"]["planar_length_mm"], 26)
        made = stretch["added_track_uuids"]
        self.assertEqual(len(made), 1)
        output = Path(result["board"])
        after, after_footprints = test_eco.snapshot(output)
        self.assertEqual(after_footprints, footprints)
        self.assertEqual({uid: item for uid, item in after.items() if uid not in made},
                         {uid: item for uid, item in before.items() if uid not in ids})
        self.assertEqual(project_hashes(self.source), original)
        repeated = self.invoke(0, "straighten", output, "--plan", result["next_plan"], "--out", self.work / "again")
        self.assertEqual(repeated["stretch_counts"], {"unchanged": 1})
        self.assertEqual(repeated["board_sha256"], result["board_sha256"])
        self.assertEqual(json.loads(Path(repeated["next_plan"]).read_text()), json.loads(Path(result["next_plan"]).read_text()))
        error = self.invoke(1, "straighten", output, "--plan", plan, "--out", self.work / "wrong")
        self.assertIn("SHA-256", json.dumps(error))

    def test_aperture_prevents_direct_shortcut(self):
        def aperture(board):
            hole = pcb.PCB_SHAPE(board, pcb.SHAPE_T_CIRCLE)
            hole.SetLayer(pcb.Edge_Cuts)
            hole.SetCenter(_point((26, 18)))
            hole.SetEnd(_point((26.6, 18)))
            hole.SetWidth(pcb.FromMM(.05))
            board.Add(hole)

        ids = self.fixture(edit=aperture)
        before = test_eco.snapshot(self.source)
        result = self.invoke(2, "straighten", self.source, "--plan", self.plan_file(_plan(self.source, ids)),
                             "--out", self.work / "blocked")
        receipt = json.loads(Path(result["straightening"]).read_text())
        self.assertEqual(test_eco.measured(result), (0, 0, 0))
        self.assertEqual(receipt["stretches"][0]["attempts"][0]["reason"], "clearance_or_keepout")
        self.assertEqual(test_eco.snapshot(result["board"]), before)

    @unittest.skipUnless(pcb.Version().lstrip("v").split(".")[0] == "10", "Native plane partition needs KiCad 10")
    def test_refill_rejects_a_shortcut_that_cuts_a_ground_neck(self):
        def ground_neck(board):
            ground = next(t for t in board.GetTracks() if t.GetLayer() == pcb.F_Cu and t.GetNetname() == "/GND")
            board.RemoveNative(ground)
            via = pcb.PCB_VIA(board)
            via.SetPosition(_point((35, 15)))
            via.SetLayerPair(pcb.F_Cu, pcb.B_Cu)
            via.SetWidth(pcb.FromMM(.6))
            via.SetDrill(pcb.FromMM(.3))
            via.SetNet(board.FindNet("/GND"))
            board.Add(via)
            points = [(35, 15), (35, 18.54), (37, 20.54), (42, 20.54)]
            for a, b in zip(points, points[1:]):
                _track(board, a, b, "/GND", pcb.B_Cu)
            zone = pcb.ZONE(board)
            zone.SetLayer(pcb.F_Cu)
            zone.SetNet(board.FindNet("/GND"))
            zone.SetPadConnection(pcb.ZONE_CONNECTION_FULL)
            zone.SetLocalClearance(pcb.FromMM(.2))
            zone.SetMinThickness(pcb.FromMM(.2))
            outline = zone.Outline()
            outline.NewOutline()
            for xy in [(14.5, 19), (25.8, 19), (25.8, 17), (25, 17), (25, 14), (37, 14),
                       (37, 17), (26.5, 17), (26.5, 19), (30, 19), (30, 22), (14.5, 22)]:
                outline.Append(_point(xy))
            board.Add(zone)

        ids = self.fixture([(16, 18), (20, 18), (25, 13), (37, 13), (42, 18)], edit=ground_neck)
        result = self.invoke(2, "straighten", self.source, "--plan", self.plan_file(_plan(self.source, ids)),
                             "--out", self.work / "ground-neck")
        receipt = json.loads(Path(result["straightening"]).read_text())
        self.assertEqual(test_eco.measured(result), (0, 0, 0), receipt["baseline"]["drc"])
        attempt = receipt["stretches"][0]["attempts"][0]
        self.assertEqual(attempt["reason"], "changed_native_connectivity")
        self.assertTrue(any(item["net"] == "/GND" and "pad" in item for item in attempt["witnesses"]))
        self.assertEqual(test_eco.snapshot(result["board"]), test_eco.snapshot(self.source))

    def test_native_candidate_timeout_returns_the_last_verified_stretch(self):
        ids = self.fixture([(16, 18), (20, 18), (22, 16), (24, 16), (26, 18), (29, 18),
                            (30, 18), (32, 16), (35, 16), (37, 18), (42, 18)])
        plan = _plan(self.source, ids, _stretch(ids[:5], "first"), _stretch(ids[6:], "second"))
        original = project_hashes(self.source)
        out = self.work / "timeout"
        out.mkdir()

        def check_until_second_candidate(path, output_dir, **kwargs):
            if output_dir.name == "check-02-01":
                raise RuntimeError("KiCad verification timed out after candidate budget")
            return verify(path, output_dir=output_dir, **kwargs)

        with patch("tweakie.straighten.verify", side_effect=check_until_second_candidate):
            run = straighten(self.source, out, plan=plan, brief=None, kicad_cli=test_eco.KICAD, timeout=30,
                             drc_timeout=10, edge_clearance=.2)
        self.assertEqual(run["status"], "incomplete")
        self.assertEqual(test_eco.measured(run), (0, 0, 0))
        receipt = json.loads(Path(run["straightening"]).read_text())
        first, second = receipt["stretches"]
        self.assertEqual(first["status"], "straightened")
        self.assertEqual(second["reason"], "timeout")
        self.assertEqual(second["attempts"][0]["reason"], "native_timeout")
        copper, _ = test_eco.snapshot(run["board"])
        self.assertTrue(set(first["added_track_uuids"]) <= copper.keys())
        self.assertTrue(set(ids[6:]) <= copper.keys())
        self.assertFalse(set(ids[:5]) & copper.keys())
        self.assertEqual(project_hashes(self.source), original)


class StraighteningGeometry(unittest.TestCase):
    def test_track_end_tee_touching_middle_of_selected_segment(self):
        edge = pcb.SHAPE_SEGMENT(_point((5, 0)), _point((5, 2)), pcb.FromMM(.2))
        anchors, blocker = _contacts(((0, 0), (10 * MM, 0)), pcb.FromMM(.2), [("tee", edge)])
        self.assertIsNone(anchors)
        self.assertEqual(blocker, "tee")

    def test_equal_length_path_can_improve_frame_alignment(self):
        path = tuple((x * MM, y * MM) for x, y in ((0, 0), (3, 4), (10, 5)))
        score = _score(path, (0,))
        self.assertGreater(score[1], 0)
        candidates = list(_proposals(path, (0,), score, score[2]))
        self.assertTrue(candidates)
        candidate, metrics = candidates[0]
        self.assertEqual((candidate[0], candidate[-1]), (path[0], path[-1]))
        self.assertEqual(metrics, (1, 0, score[2]))
