"""Verify that a retry guards DSN routing clearance without changing pad rules."""

import json
import re
import tempfile
import unittest
from pathlib import Path

import pcbnew as pcb

from tweakie._router_board import _guard_dsn_clearance, _inset_outline, _protected_digest, _track_key
from tweakie.mechanical import board_polygon
from tweakie.routing import _artifact_worker, clearance_retry_guard


class RoutingClearance(unittest.TestCase):
    def test_refill_empty_zone_defaults_do_not_change_protected_digest(self):
        baseline = "(kicad_pcb\n\t(setup\n\t\t(filling no)\n\t\t(aux_axis_origin 2 3)\n\t)\n)"
        with tempfile.TemporaryDirectory() as work:
            baseline_path = Path(work) / "baseline.kicad_pcb"
            baseline_path.write_text(baseline)
            snapshot = Path(work) / "refilled.kicad_pcb"
            snapshot.write_text(baseline.replace("\n\t\t(aux_axis_origin", "\n\t\t(zone_defaults)\n\t\t(aux_axis_origin"))
            self.assertEqual(_protected_digest(snapshot), _protected_digest(baseline_path))
            snapshot.write_text(snapshot.read_text().replace("(zone_defaults)", '(zone_defaults (property "example"))'))
            self.assertNotEqual(_protected_digest(snapshot), _protected_digest(baseline_path))

    def test_adjacent_apertures_and_outline_notch_remain_in_native_dsn(self):
        board = pcb.BOARD()
        board.GetDesignSettings().m_CopperEdgeClearance = pcb.FromMM(0.20)
        owner = pcb.FOOTPRINT(board)
        owner.SetFPID(pcb.LIB_ID("Fixture", "Cutout"))
        owner.SetReference("H1")
        owner.SetAttributes(pcb.FP_BOARD_ONLY)
        board.Add(owner)
        for parent, first, last in (
            (board, (0, 0), (20, 15)),
            (board, (5, 5), (6, 6)),
            (owner, (6.2, 5), (7.2, 6)),
            (board, (0.3, 9), (0.8, 10)),
        ):
            self.add_rectangle(parent, first, last)
        original, closed = board_polygon(board)
        self.assertTrue(closed)
        self.assertEqual(original.HoleCount(0), 3)

        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            board_path = work / "fixture.kicad_pcb"
            self.assertTrue(pcb.SaveBoard(str(board_path), board, True))
            board_path.with_suffix(".kicad_pro").write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.20}}},
            }))
            path = work / "board.dsn"
            receipt = _artifact_worker("export", board_path, path, work / "export.json", work, 10)
            self.assertEqual(receipt["outline_inset_mm"], 0.21)
            design = path.read_text(encoding="utf-8")
        boundary, = re.findall(r"\(path pcb 0\s+([^()]*)\)", design)
        self.assertGreater(len(boundary.split()), 10, "Expected the notched contour, not a bounding box")
        self.assertEqual(len(re.findall(r'\(keepout "" \(polygon signal', design)), 1)

        retained = []
        self.assertEqual(_inset_outline(board, retained), pcb.FromMM(0.21))
        outline, closed = board_polygon(board)
        self.assertTrue(closed)
        self.assertEqual(len(retained), 4)
        self.assertEqual(outline.HoleCount(0), 1)
        for point in [(5.5, 5.5), (6.7, 5.5), (6.1, 5.5), (0.25, 9.5)]:
            self.assertFalse(outline.Contains(self.point(*point)), point)
        self.assertTrue(outline.Contains(self.point(2, 2)))
        self.assertTrue(outline.Contains(self.point(0.25, 8)))

    def test_one_routing_region_is_still_required(self):
        board = pcb.BOARD()
        board.GetDesignSettings().m_CopperEdgeClearance = pcb.FromMM(0.20)
        perimeter = [(0, 0), (5, 0), (5, 2.4), (7, 2.4), (7, 0), (12, 0),
                     (12, 5), (7, 5), (7, 2.6), (5, 2.6), (5, 5), (0, 5)]
        for start, end in zip(perimeter, perimeter[1:] + perimeter[:1]):
            segment = pcb.PCB_SHAPE(board, pcb.SHAPE_T_SEGMENT)
            segment.SetLayer(pcb.Edge_Cuts)
            segment.SetStart(self.point(*start))
            segment.SetEnd(self.point(*end))
            board.Add(segment)
        with self.assertRaisesRegex(ValueError, "no single connected routing outline"):
            _inset_outline(board, [])
        self.assertEqual(len(list(board.GetDrawings())), len(perimeter))

    @staticmethod
    def point(x, y):
        return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))

    def add_rectangle(self, parent, start, end):
        rectangle = pcb.PCB_SHAPE(parent, pcb.SHAPE_T_RECT)
        rectangle.SetLayer(pcb.Edge_Cuts)
        rectangle.SetStart(self.point(*start))
        rectangle.SetEnd(self.point(*end))
        parent.Add(rectangle)

    def test_native_via_width_is_retained_in_the_routing_key(self):
        board = pcb.BOARD()
        via = pcb.PCB_VIA(board)
        via.SetWidth(pcb.FromMM(0.8))
        via.SetDrill(pcb.FromMM(0.4))
        self.assertEqual(_track_key(via)[3:5], (pcb.FromMM(0.8), pcb.FromMM(0.4)))

    def test_only_a_native_clearance_finding_requests_the_guard(self):
        types = {"track_dangling": 1}
        backend = {"checked_candidates": [
            {"error": "Native timeout"},
            {"verification": {"findings": {"violations": {"by_type": types}}}},
        ]}
        self.assertEqual(clearance_retry_guard(backend), 0)
        types["clearance"] = 4
        self.assertEqual(clearance_retry_guard(backend), 5)

    def test_transport_guard_preserves_width_and_pad_clearance_override(self):
        design = ("(pcb demo\n  (resolution um 10)\n  (unit um)\n"
                  "  (structure\n    (rule\n      (width 250)\n"
                  "      (clearance 200)\n      (clearance 50 (type smd_smd))))\n"
                  "  (network\n    (class default\n      (rule\n"
                  "        (clearance 212.5)))))\n")
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "board.dsn"
            path.write_text(design, encoding="utf-8")
            self.assertEqual(_guard_dsn_clearance(path, 0), 0)
            self.assertEqual(path.read_text(encoding="utf-8"), design)
            self.assertEqual(_guard_dsn_clearance(path, 5), 2)
            expected = design.replace("(clearance 200)", "(clearance 205)").replace(
                "(clearance 212.5)", "(clearance 217.5)")
            self.assertEqual(path.read_text(encoding="utf-8"), expected)
