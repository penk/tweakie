"""Check electrical copper witnesses against a specified breakaway."""

import unittest

import pcbnew as pcb

from tweakie.mechanical import measure_break_lines
from tweakie.placement import PlacementError, parse_break_lines


def _point(x, y):
    return pcb.VECTOR2I(pcb.FromMM(x), pcb.FromMM(y))


class BreakLines(unittest.TestCase):
    def test_assigned_copper_reports_pads_tracks_vias_and_filled_inner_layers(self):
        board = pcb.BOARD()
        board.SetCopperLayerCount(4)
        net = pcb.NETINFO_ITEM(board, "SIGNAL")
        board.Add(net)

        track = pcb.PCB_TRACK(board)
        track.SetWidth(pcb.FromMM(0.2))
        track.SetLayer(pcb.F_Cu)
        track.SetStart(_point(1, 2))
        track.SetEnd(_point(3, 2))
        board.Add(track)
        track.SetNet(net)

        via = pcb.PCB_VIA(board)
        via.SetViaType(pcb.VIATYPE_THROUGH)
        via.SetLayerPair(pcb.F_Cu, pcb.B_Cu)
        via.SetPosition(_point(2, 4))
        via.SetWidth(pcb.FromMM(0.6))
        via.SetDrill(pcb.FromMM(0.3))
        board.Add(via)
        via.SetNet(net)

        fp = pcb.FOOTPRINT(board)
        fp.SetReference("U1")
        pad = pcb.PAD(fp)
        pad.SetNumber("1")
        pad.SetShape(pcb.PAD_SHAPE_RECT)
        pad.SetSize(_point(1, 1))
        pad.SetPosition(_point(2, 6))
        fp.Add(pad)
        board.Add(fp)
        pad.SetNet(net)

        layers = list(board.GetEnabledLayers().CuStack())
        inner = layers[1]
        zone = pcb.ZONE(board)
        zone.SetLayer(inner)
        board.Add(zone)
        zone.SetNet(net)
        polygon = pcb.SHAPE_POLY_SET()
        polygon.NewOutline()
        for x, y in ((1.5, 7), (2.5, 7), (2.5, 8), (1.5, 8)):
            point = _point(x, y)
            polygon.Append(point.x, point.y)
        zone.SetFilledPolysList(inner, polygon)
        zone.SetIsFilled(True)

        lines = parse_break_lines({"break_lines": {"tab": {"start_mm": [2, 1], "end_mm": [2, 9]}}})
        findings, coverage = measure_break_lines(board, lines)
        self.assertEqual({f["copper_kind"] for f in findings},
                         {"PCB_TRACK", "PCB_VIA", "pad", "filled_zone"})
        self.assertEqual({f["net"] for f in findings}, {"SIGNAL"})
        self.assertEqual({f["copper_uuid"] for f in findings},
                         {item.m_Uuid.AsString() for item in (track, via, pad, zone)})
        self.assertEqual({f["layer"] for f in findings if f["copper_kind"] == "PCB_VIA"},
                         {board.GetLayerName(layer) for layer in layers})
        self.assertIn(board.GetLayerName(inner), coverage["layers"])

        zone.SetIsFilled(False)
        findings, _ = measure_break_lines(board, lines)
        self.assertTrue(any(f["rule"] == "break_line_unfilled_zone" for f in findings))

    def test_invalid_break_line(self):
        with self.assertRaises(PlacementError):
            parse_break_lines({"break_lines": {"cut": {"start_mm": [1, 1], "end_mm": [1, 1]}}})
        with self.assertRaises(PlacementError):
            parse_break_lines({"break_lines": {"cut": {
                "start_mm": [1, 1], "end_mm": [1, 2], "clearance_mm": -0.1,
            }}})


if __name__ == "__main__":
    unittest.main()
