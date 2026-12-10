"""Verify that footprint inspection normalizes a native copy on both KiCad bindings."""

import unittest

import pcbnew as pcb

from tweakie.footprint_inspection import inspect_footprint


def _point(x, y):
    return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))


class FootprintInspection(unittest.TestCase):
    def test_rear_footprint_keeps_embedded_nets_and_courtyard(self):
        board = pcb.BOARD()
        footprint = pcb.FOOTPRINT(board)
        footprint.SetReference("J17")
        footprint.SetFPIDAsString("Legacy:Connector")
        board.Add(footprint)
        net = pcb.NETINFO_ITEM(board, "/SIGNAL")
        board.Add(net)
        pad = pcb.PAD(footprint)
        pad.SetNumber("3")
        pad.SetPosition(_point(1, 2))
        pad.SetSize(_point(1.8, 1.8))
        pad.SetDrillSize(_point(0.9, 0.9))
        pad.SetNet(net)
        footprint.Add(pad)
        courtyard = pcb.PCB_SHAPE(footprint, pcb.SHAPE_T_RECT)
        courtyard.SetLayer(pcb.F_CrtYd)
        courtyard.SetWidth(pcb.FromMM(0.05))
        courtyard.SetStart(_point(-3, -4))
        courtyard.SetEnd(_point(3, 4))
        footprint.Add(courtyard)
        footprint.Flip(footprint.GetPosition(), getattr(pcb, "FLIP_DIRECTION_TOP_BOTTOM", False))
        footprint.SetOrientationDegrees(90)
        footprint.SetPosition(_point(20, 25))
        initial_pad = tuple(pad.GetPosition())

        report = inspect_footprint(board, None, "J17", None, pcb)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["library"]["id"], "Legacy:Connector")
        self.assertEqual(report["pose"], [20, 25, 90, "B.Cu"])
        self.assertTrue(report["embedded"]["courtyards_mm"]["F.Courtyard"])
        (measurement,) = report["embedded"]["pads"]
        self.assertEqual(measurement["number"], "3")
        self.assertEqual(measurement["net"], "/SIGNAL")
        self.assertEqual(measurement["position_mm"], [1, 2])
        self.assertEqual(measurement["drill_mm"], [0.9, 0.9])
        self.assertEqual(tuple(pad.GetPosition()), initial_pad)
        self.assertEqual(footprint.GetLayer(), pcb.B_Cu)
