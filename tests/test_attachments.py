"""Verify physical relations against saved boards and native KiCad geometry."""

import json
import tempfile
import unittest
from pathlib import Path

import pcbnew as pcb

from tweakie.placement import PlacementError, apply_pose, inspect, place, place_retrofit, pose


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "matrix"


def point(x, y):
    return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))


def add_rectangle(owner, layer, start, end):
    shape = pcb.PCB_SHAPE(owner, pcb.SHAPE_T_RECT)
    shape.SetStart(point(*start))
    shape.SetEnd(point(*end))
    shape.SetLayer(layer)
    owner.Add(shape)


def sensor_board():
    board = pcb.BOARD()
    add_rectangle(board, pcb.Edge_Cuts, (0, 0), (45, 30))
    nets = [pcb.NETINFO_ITEM(board, name) for name in ("VDD", "GND")]
    for net in nets:
        board.Add(net)
    for ref, x in (("U1", 15), ("C1", 22)):
        add_sensor_footprint(board, ref, point(x, 15), nets)
    return board


def add_sensor_footprint(board, ref, position, nets):
    fp = pcb.FOOTPRINT(board)
    fp.SetReference(ref)
    fp.SetLayer(pcb.F_Cu)
    board.Add(fp)
    add_rectangle(fp, pcb.F_CrtYd, (-2, -2), (2, 2))
    for index, net in enumerate(nets, 1):
        pad = pcb.PAD(fp)
        pad.SetNumber(str(index))
        pad.SetAttribute(pcb.PAD_ATTRIB_SMD)
        pad.SetShape(pcb.PAD_SHAPE_RECT)
        pad.SetLayer(pcb.F_Cu)
        layers = pcb.LSET()
        layers.AddLayer(pcb.F_Cu)
        pad.SetLayerSet(layers)
        pad.SetSize(point(1, 1))
        pad.SetPosition(point(0, 2 * index - 3))
        fp.Add(pad)
        pad.SetNet(net)
    fp.SetPosition(position)
    return fp


def by_reference(board):
    return {fp.GetReference(): fp for fp in board.GetFootprints()}


def by_net(footprint):
    return {pad.GetNetname(): pad for pad in footprint.Pads()}


def add_trace(board, start, end, net, locked=False):
    track = pcb.PCB_TRACK(board)
    track.SetLayer(pcb.F_Cu)
    track.SetWidth(pcb.FromMM(0.25))
    track.SetStart(start)
    track.SetEnd(end)
    track.SetLocked(locked)
    board.Add(track)
    track.SetNet(net)


def track_inventory(board):
    return sorted((track.m_Uuid.AsString(), track.GetNetname(), track.GetLayer(), track.GetWidth(),
                   tuple(track.GetStart()), tuple(track.GetEnd()), track.IsLocked())
                  for track in board.GetTracks())


class PhysicalAttachments(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()

    def reopen(self, board, name):
        path = self.work / f"{name}.kicad_pcb"
        self.assertTrue(pcb.SaveBoard(str(path), board, True))
        return pcb.LoadBoard(str(path))

    def sensor_brief(self):
        return {
            "anchors": {"U1": [15, 15, 0, "F.Cu"]},
            "attachments": {"C1": {
                "parent": "U1", "offset_mm": [7, 0], "rotation_deg": 0, "face": "same",
                "position_tolerance_mm": 0.25, "rotation_tolerance_deg": 1,
            }},
        }

    def assert_sensor_connected(self, board):
        fps = by_reference(board)
        sensor, cap = by_net(fps["U1"]), by_net(fps["C1"])
        tracks = {track.GetNetname(): track for track in board.GetTracks()}
        self.assertEqual(set(tracks), {"VDD", "GND"})
        self.assertTrue(board.BuildConnectivity())
        for net, track in tracks.items():
            self.assertEqual(tuple(track.GetStart()), tuple(sensor[net].GetPosition()))
            self.assertEqual(tuple(track.GetEnd()), tuple(cap[net].GetPosition()))
            self.assertFalse(board.GetConnectivity().TestTrackEndpointDangling(track, False))

    def test_rotated_rear_parent_with_unrelated_nets(self):
        board = pcb.LoadBoard(str(FIXTURE / "matrix.kicad_pcb"))
        refs = by_reference(board)
        self.assertFalse(by_net(refs["S1"]).keys() & by_net(refs["D2"]).keys())
        brief = json.loads((FIXTURE / "brief.json").read_text())
        brief["anchors"]["S1"] = [18, 18, 90, "B.Cu"]
        brief["relative"]["refs"] = ["D1", "D7", "D8"]
        brief["attachments"] = {"D2": {
            "parent": "S1", "offset_mm": [7, 10], "rotation_deg": 30, "face": "opposite",
            "position_tolerance_mm": 0, "rotation_tolerance_deg": 0,
        }}
        result = place(board, brief)
        self.assertEqual(result["status"], "PLACED")
        # Rear reflection maps (7, 10) to (7, -10). Rotation moves it to (-10, -7).
        self.assertEqual(result["footprints"]["D2"]["pose"], [8, 11, 60, "F.Cu"])
        checked = inspect(self.reopen(board, "rear-rotated"), brief)
        attachment = checked["footprints"]["D2"]["attachment"]
        self.assertTrue(checked["passes_geometry"])
        self.assertTrue(attachment["within_tolerances"])
        self.assertEqual((attachment["position_error_mm"], attachment["rotation_error_deg"]), (0, 0))

    def test_rerouted_capacitor_displacement_after_reload(self):
        board = sensor_board()
        brief = self.sensor_brief()
        self.assertEqual(place(board, brief)["status"], "PLACED")
        fps = by_reference(board)
        sensor, cap = by_net(fps["U1"]), by_net(fps["C1"])
        for name, pad in sensor.items():
            add_trace(board, pad.GetPosition(), cap[name].GetPosition(), pad.GetNet())
        saved = self.reopen(board, "sensor")
        self.assert_sensor_connected(saved)
        self.assertTrue(inspect(saved, brief)["passes_geometry"])

        child = by_reference(saved)["C1"]
        child.SetPosition(point(23, 15))
        for track in saved.GetTracks():
            track.SetEnd(by_net(child)[track.GetNetname()].GetPosition())
        displaced = self.reopen(saved, "sensor-displaced")
        self.assert_sensor_connected(displaced)
        self.assertTrue(inspect(displaced)["passes_geometry"])
        checked = inspect(displaced, brief)
        self.assertFalse(checked["passes_geometry"])
        conflict, = checked["findings"]
        self.assertEqual(conflict["rule"], "attachment_pose_mismatch")
        self.assertEqual(conflict["references"], ["C1", "U1"])
        self.assertEqual(conflict["location_mm"], [23, 15])
        self.assertEqual((conflict["position_error_mm"], conflict["position_tolerance_mm"]), (1, 0.25))

    def test_locked_pose_and_nominal_collision(self):
        board = sensor_board()
        child = by_reference(board)["C1"]
        child.SetPosition(point(23, 15))
        child.SetLocked(True)
        brief = self.sensor_brief()
        with self.assertRaises(PlacementError) as fixed:
            place(board, brief)
        self.assertEqual(fixed.exception.report["findings"][0]["rule"], "attachment_pose_mismatch")
        self.assertEqual(pose(child), [23, 15, 0, "F.Cu"])
        brief["attachments"]["C1"]["position_tolerance_mm"] = 1
        self.assertEqual(place(board, brief)["status"], "PLACED")
        self.assertEqual(pose(child), [23, 15, 0, "F.Cu"])
        self.assertTrue(child.IsLocked())

        child.SetLocked(False)
        brief["attachments"]["C1"]["offset_mm"] = [0, 0]
        with self.assertRaises(PlacementError) as blocked:
            place(board, brief)
        conflict, = blocked.exception.report["findings"]
        self.assertEqual(conflict["rule"], "attachment_collision")
        self.assertEqual(conflict["references"], ["C1", "U1"])
        self.assertEqual(set(conflict["witness"]["references"]), {"C1", "U1"})
        self.assertEqual(pose(child), [23, 15, 0, "F.Cu"])

    def test_orientation_wrap_and_exact_face(self):
        board = sensor_board()
        brief = self.sensor_brief()
        brief["attachments"]["C1"]["rotation_deg"] = 179.5
        place(board, brief)
        child = by_reference(board)["C1"]
        apply_pose(child, [22, 15, -179.5, "F.Cu"])
        self.assertTrue(inspect(board, brief)["passes_geometry"])

        apply_pose(child, [22, 15, -178.5, "B.Cu"])
        checked = inspect(self.reopen(board, "wrong-face"), brief)
        conflict, = checked["findings"]
        self.assertEqual(conflict["rule"], "attachment_pose_mismatch")
        self.assertAlmostEqual(conflict["rotation_error_deg"], 2)
        self.assertFalse(conflict["face_matches"])
        self.assertEqual(conflict["position_error_mm"], 0)

    def routed_sensor_with_new_footprint(self):
        board = sensor_board()
        fps = by_reference(board)
        fps["U1"].SetLocked(True)
        fps["C1"].SetPosition(point(32, 15))
        sensor, cap = by_net(fps["U1"]), by_net(fps["C1"])
        for name, pad in sensor.items():
            add_trace(board, pad.GetPosition(), cap[name].GetPosition(), pad.GetNet(), locked=name == "VDD")
        # Reverse the new pad order so insertion over the old tracks encounters foreign nets.
        add_sensor_footprint(board, "C2", point(0, 0), [sensor["GND"].GetNet(), sensor["VDD"].GetNet()])
        return board

    def test_retrofit_keeps_existing_poses_locks_and_copper(self):
        board = self.routed_sensor_with_new_footprint()
        existing = {ref: (pose(fp), fp.IsLocked()) for ref, fp in by_reference(board).items() if ref != "C2"}
        copper = track_inventory(board)
        brief = {"attachments": {"C2": {
            "parent": "U1", "offset_mm": [8, 8], "rotation_deg": 0, "face": "same",
            "position_tolerance_mm": 0.1, "rotation_tolerance_deg": 1,
        }}}
        result = place_retrofit(board, brief, {"C2"})
        self.assertEqual(result["status"], "PLACED")
        self.assertEqual(result["footprints"]["C2"]["pose"], [23, 23, 0, "F.Cu"])
        self.assertEqual(result["retrofit"],
                         {"new_references": ["C2"], "retained_references": ["C1", "U1"]})
        saved = self.reopen(board, "retrofit")
        for ref, state in existing.items():
            fp = by_reference(saved)[ref]
            self.assertEqual((pose(fp), fp.IsLocked()), state)
        self.assertEqual(track_inventory(saved), copper)
        self.assertTrue(inspect(saved, brief, new_references={"C2"})["passes_geometry"])

    def test_retrofit_rejects_bad_anchor_and_rolls_back(self):
        board = self.routed_sensor_with_new_footprint()
        original = {ref: pose(fp) for ref, fp in by_reference(board).items()}
        copper = track_inventory(board)
        for x, y, expected in ((15, 15, "courtyard_collision"),
                               (22, 15, "protected_copper_clearance"),
                               (-1, 15, "board_edge_or_cutout")):
            with self.subTest(rule=expected):
                brief = {"anchors": {"C2": [x, y, 0, "F.Cu"]}}
                with self.assertRaises(PlacementError) as rejected:
                    place_retrofit(board, brief, ["C2"])
                self.assertEqual(rejected.exception.report["status"], "PLACEMENT_FAILED")
                finding = next(f for f in rejected.exception.report["findings"] if f["rule"] == expected)
                self.assertIn("C2", finding["references"])
                if expected == "protected_copper_clearance":
                    self.assertIn(finding["copper_uuid"], {item[0] for item in copper})
                    self.assertEqual(finding["measured_clearance_mm"], 0)
                    self.assertEqual(finding["layer"], "F.Cu")
                self.assertEqual({ref: pose(fp) for ref, fp in by_reference(board).items()}, original)
                self.assertEqual(track_inventory(board), copper)

    def test_retrofit_rejects_movement_of_retained_reference(self):
        board = self.routed_sensor_with_new_footprint()
        brief = {"anchors": {"C1": [33, 15, 0, "F.Cu"], "C2": [23, 23, 0, "F.Cu"]}}
        with self.assertRaises(PlacementError) as rejected:
            place_retrofit(board, brief, ["C2"])
        self.assertEqual(rejected.exception.report["findings"][0]["rule"], "protected_anchor_conflict")
        self.assertEqual(rejected.exception.report["findings"][0]["references"], ["C1"])
        self.assertEqual(pose(by_reference(board)["C1"]), [32, 15, 0, "F.Cu"])


if __name__ == "__main__":
    unittest.main()
