"""Verify that an owned opening exempts only the owner's courtyard."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pcbnew as pcb

from tweakie.mechanical import Geometry, POLYGON_ERROR, Shape, cutout_contours_match, rectangle
from tweakie.placement import PlacementError, parse_pcb_openings, place, place_retrofit, inspect


def _point(x, y):
    return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))


def _rectangle(parent, layer, start, end):
    shape = pcb.PCB_SHAPE(parent, pcb.SHAPE_T_RECT)
    shape.SetLayer(layer)
    shape.SetStart(_point(*start))
    shape.SetEnd(_point(*end))
    parent.Add(shape)


class PcbOpenings(unittest.TestCase):
    def test_existing_copper_blocks_owned_opening(self):
        board = pcb.BOARD()
        board.GetDesignSettings().m_CopperEdgeClearance = pcb.FromMM(0.2)
        _rectangle(board, pcb.Edge_Cuts, (0, 0), (12, 12))
        owner = pcb.FOOTPRINT(board)
        owner.SetReference("X1")
        _rectangle(owner, pcb.Edge_Cuts, (-0.8, -0.8), (0.8, 0.8))
        _rectangle(owner, pcb.F_CrtYd, (-1, -1), (1, 1))
        board.Add(owner)
        net = pcb.NETINFO_ITEM(board, "RETAINED_SIGNAL")
        board.Add(net)
        track = pcb.PCB_TRACK(board)
        track.SetLayer(pcb.B_Cu)
        track.SetWidth(pcb.FromMM(0.25))
        track.SetStart(_point(4, 6))
        track.SetEnd(_point(8, 6))
        track.SetNet(net)
        board.Add(track)
        brief = {
            "anchors": {"X1": [6, 6, 0, "F.Cu"]},
            "pcb_openings": {"X1": {"owned_edge_cuts": True, "mount_side": "F.Cu",
                                     "component_face": "F.Cu", "regions": {"body": [-.5, -.5, .5, .5]}}},
        }
        with self.assertRaises(PlacementError) as failed:
            place_retrofit(board, brief, {"X1"})
        expected = [item for item in failed.exception.report["findings"]
                    if item["rule"] == "pcb_owned_cutout_copper"]
        self.assertEqual(len(expected), 1)
        self.assertEqual(expected[0]["copper_uuid"], track.m_Uuid.AsString())
        self.assertEqual(expected[0]["copper_net"], "RETAINED_SIGNAL")
        self.assertEqual(expected[0]["layer"], "B.Cu")
        owner.SetPosition(_point(6, 6))
        self.assertFalse(inspect(board, brief)["passes_geometry"])
        track.SetStart(_point(5.8, 6))
        track.SetEnd(_point(6.2, 6))
        self.assertFalse(inspect(board, brief)["passes_geometry"])
        board.RemoveNative(track)
        self.assertTrue(place_retrofit(board, brief, {"X1"})["passes_geometry"])

    def test_scoped_open_edge_and_occupied_access(self):
        board = pcb.BOARD()
        board.GetDesignSettings().m_CopperEdgeClearance = 0
        perimeter = [(0, 0), (3, 0), (3, 4), (7, 4), (7, 0), (10, 0), (10, 10), (0, 10)]
        for start, end in zip(perimeter, perimeter[1:] + perimeter[:1]):
            edge = pcb.PCB_SHAPE(board, pcb.SHAPE_T_SEGMENT)
            edge.SetLayer(pcb.Edge_Cuts)
            edge.SetStart(_point(*start))
            edge.SetEnd(_point(*end))
            board.Add(edge)
        owner = pcb.FOOTPRINT(board)
        owner.SetReference("U1")
        owner.SetPosition(_point(5, 5))
        board.Add(owner)
        brief = {"pcb_openings": {"U1": {
            "selection_mm": [[2.9, -1], [7.1, -1], [7.1, 4.1], [2.9, 4.1]],
            "component_face": "F.Cu", "mount_side": "B.Cu",
            "regions": {"button": [-1, -3, 1, -2]},
        }}}
        geometry = Geometry(board, openings=parse_pcb_openings(brief, {"U1": owner}))
        envelope = rectangle(pcb.FromMM(5), pcb.FromMM(4.5), pcb.FromMM(3), pcb.FromMM(5), 0)
        self.assertIsNone(geometry.edge_conflict(Shape("U1", pcb.F_Cu, "courtyard", envelope), True))
        self.assertIsNotNone(geometry.edge_conflict(Shape("U2", pcb.F_Cu, "courtyard", envelope), True))
        self.assertIsNotNone(geometry.edge_conflict(Shape("U1", pcb.F_Cu, "pad", envelope), True))
        result, findings = geometry.opening_measurement(owner)
        self.assertEqual(findings, [])
        self.assertEqual(result["regions"]["button"]["blocked_area_mm2"], 0)
        owner.SetPosition(_point(5, 8))
        _, findings = geometry.opening_measurement(owner)
        self.assertEqual([finding["rule"] for finding in findings], ["pcb_opening_access"])

    def test_move_owned_aperture_and_reject_saved_attachment_displacement(self):
        board = pcb.BOARD()
        board.GetDesignSettings().m_CopperEdgeClearance = pcb.FromMM(0.5)
        _rectangle(board, pcb.Edge_Cuts, (0, 0), (40, 35))
        parent = pcb.FOOTPRINT(board)
        parent.SetReference("X1")
        _rectangle(parent, pcb.F_CrtYd, (-1, -1), (1, 1))
        _rectangle(parent, pcb.B_CrtYd, (6, -2), (10, 2))
        board.Add(parent)
        owner = pcb.FOOTPRINT(board)
        owner.SetReference("X2")
        _rectangle(owner, pcb.Edge_Cuts, (-0.8, -0.8), (0.8, 0.8))
        _rectangle(owner, pcb.F_CrtYd, (-1.6, -1.6), (1.6, 1.6))
        owner.SetPosition(_point(46, 34))
        board.Add(owner)
        for footprint in (parent, owner):
            footprint.BuildCourtyardCaches()
        brief = {
            "anchors": {"X1": [25, 20, 180, "B.Cu"]},
            "attachments": {"X2": {"parent": "X1", "offset_mm": [8, 0],
                                     "rotation_deg": 0, "face": "same",
                                     "position_tolerance_mm": 0.15, "rotation_tolerance_deg": 1}},
            "pcb_openings": {"X2": {"owned_edge_cuts": True, "mount_side": "F.Cu",
                                   "component_face": "B.Cu",
                                   "allow_parent_courtyard": True,
                                   "regions": {"transmission": [-0.5, -0.5, 0.5, 0.5]}}},
        }
        result = place(board, brief)
        self.assertEqual(result["status"], "PLACED")
        self.assertEqual(result["footprints"]["X2"]["pose"][:2], [17, 20])
        self.assertEqual(result["footprints"]["X2"]["pcb_opening"]["selected_void_mm2"], 2.56)
        geometry = Geometry(board, openings=parse_pcb_openings(brief, {"X1": parent, "X2": owner}))
        in_hole = rectangle(pcb.FromMM(17), pcb.FromMM(20), pcb.FromMM(1), pcb.FromMM(1), 0)
        self.assertIsNone(geometry.edge_conflict(Shape("X2", pcb.B_Cu, "courtyard", in_hole), True))
        self.assertIsNotNone(geometry.edge_conflict(Shape("X2", pcb.F_Cu, "courtyard", in_hole), True))
        self.assertIsNotNone(geometry.edge_conflict(Shape("X1", pcb.B_Cu, "courtyard", in_hole), True))
        self.assertIsNone(geometry.edge_conflict(Shape("X1", pcb.F_Cu, "courtyard", in_hole), True))
        self.assertIsNotNone(geometry.edge_conflict(Shape("X3", pcb.F_Cu, "courtyard", in_hole), True))
        for kind in ("pad", "drill"):
            self.assertIsNotNone(geometry.edge_conflict(Shape("X2", pcb.B_Cu, kind, in_hole), True))
        owner.Move(_point(0.3, 0))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "offset.kicad_pcb"
            self.assertTrue(pcb.SaveBoard(str(path), board, True))
            saved = pcb.LoadBoard(str(path))
            checked = inspect(saved, brief)
        self.assertFalse(checked["passes_geometry"])
        self.assertEqual([finding["rule"] for finding in checked["findings"]], ["attachment_pose_mismatch"])
        self.assertEqual(checked["findings"][0]["position_error_mm"], 0.3)
        self.assertEqual(checked["findings"][0]["references"], ["X2", "X1"])
        self.assertEqual(checked["footprints"]["X2"]["pcb_opening"]["regions"]["transmission"]["blocked_area_mm2"], 0)

    def test_board_cutout_cannot_be_claimed_as_footprint_owned(self):
        board = pcb.BOARD()
        _rectangle(board, pcb.Edge_Cuts, (0, 0), (12, 12))
        _rectangle(board, pcb.Edge_Cuts, (5, 5), (7, 7))
        footprint = pcb.FOOTPRINT(board)
        footprint.SetReference("X1")
        footprint.SetPosition(_point(6, 6))
        board.Add(footprint)
        brief = {"pcb_openings": {"X1": {
            "owned_edge_cuts": True, "mount_side": "B.Cu", "component_face": "F.Cu",
            "regions": {"path": [-0.5, -0.5, 0.5, 0.5]},
        }}}
        geometry = Geometry(board, openings=parse_pcb_openings(brief, {"X1": footprint}))
        opening, findings = geometry.opening_measurement(footprint)
        self.assertEqual(opening["selected_void_mm2"], 0)
        self.assertEqual(findings[0]["rule"], "pcb_owned_cutout_unverified")
        self.assertEqual(findings[0]["reason"], "footprint_has_no_edge_cuts")

    def test_contour_matching_only_accepts_native_approximation_band(self):
        fixed = rectangle(pcb.FromMM(6), pcb.FromMM(6), pcb.FromMM(2), pcb.FromMM(2), 0)
        approximation = rectangle(pcb.FromMM(6.002), pcb.FromMM(6), pcb.FromMM(2), pcb.FromMM(2), 0)
        shifted = rectangle(pcb.FromMM(6.012), pcb.FromMM(6), pcb.FromMM(2), pcb.FromMM(2), 0)
        oversized = rectangle(pcb.FromMM(6), pcb.FromMM(6), pcb.FromMM(2.02), pcb.FromMM(2), 0)
        notched = pcb.SHAPE_POLY_SET()
        notched.NewOutline()
        for x, y in ((5, 5), (5.99, 5), (5.99, 5.02), (6.01, 5.02), (6.01, 5), (7, 5), (7, 7), (5, 7)):
            notched.Append(pcb.FromMM(x), pcb.FromMM(y))
        self.assertTrue(cutout_contours_match(fixed, approximation, POLYGON_ERROR))
        for different in (shifted, oversized, notched):
            self.assertFalse(cutout_contours_match(fixed, different, POLYGON_ERROR))


if __name__ == "__main__":
    unittest.main()
