"""KiCad polygon checks shared by placement search and board inspection."""

from collections import defaultdict
from dataclasses import dataclass
from math import cos, radians, sin, sqrt

import pcbnew as pcb


MM = 1_000_000
POLYGON_ERROR = 5_000
PLACEMENT_SPACING = 200_000
LAYERS = ((pcb.F_Cu, pcb.F_CrtYd), (pcb.B_Cu, pcb.B_CrtYd))
# KiCad 10 removed the polygon mode argument from boolean operations.
BOOLEAN_MODE = (pcb.SHAPE_POLY_SET.PM_FAST,) if hasattr(pcb.SHAPE_POLY_SET, "PM_FAST") else ()
LAYERED_PADS = hasattr(pcb.PAD, "Padstack")


def point_mm(point):
    return [point.x / MM, point.y / MM]


def local_to_board_pose(fp, dx, dy, relative_angle):
    """Transform offsets in KiCad internal units from the unflipped footprint."""
    x, y = fp.GetPosition()
    if fp.IsFlipped():
        dy, relative_angle = -dy, -relative_angle
    angle = fp.GetOrientationDegrees()
    a = radians(angle)
    return (x + dx * cos(a) + dy * sin(a), y - dx * sin(a) + dy * cos(a),
            angle + relative_angle)


def rings(poly):
    for outline in range(poly.OutlineCount()):
        yield poly.Outline(outline)
        for hole in range(poly.HoleCount(outline)):
            yield poly.Hole(outline, hole)


def polygon_points(poly):
    for ring in rings(poly):
        for i in range(ring.PointCount()):
            yield ring.CPoint(i)


def first_point(poly):
    return poly.Outline(0).CPoint(0)


def touches(a, b, clearance):
    if not a.box.Intersects(b.spaced_box if clearance else b.box):
        return False
    if a.polygon.Collide(b.polygon, clearance):
        return True
    # KiCad's polygon Collide checks boundaries. A contained shape can miss them.
    return any(a.polygon.Contains(b.polygon.Outline(i).CPoint(0))
               for i in range(b.polygon.OutlineCount())) or any(
                   b.polygon.Contains(a.polygon.Outline(i).CPoint(0))
                   for i in range(a.polygon.OutlineCount()))


def nearest(a, b):
    """Return exact polygonal clearance and a point on the nearest segment."""
    best = None
    witness = pcb.VECTOR2I()
    for source, target in ((a, b), (b, a)):
        target_rings = list(rings(target))
        for vertex in polygon_points(source):
            for ring in target_rings:
                point = ring.NearestPoint(vertex)
                squared = (point.x - vertex.x) ** 2 + (point.y - vertex.y) ** 2
                if best is None or squared < best:
                    best, witness = squared, point
    return sqrt(best) / MM, point_mm(witness)


@dataclass
class Shape:
    ref: str
    layer: int
    kind: str
    polygon: object
    pad: object = None

    def __post_init__(self):
        self.box = self.polygon.BBox()
        self.spaced_box = self.polygon.BBox(PLACEMENT_SPACING)


def rectangle(x, y, width, height, angle):
    poly = pcb.SHAPE_POLY_SET()
    poly.NewOutline()
    a = radians(angle)
    c, s = cos(a), sin(a)
    for dx, dy in ((-width, -height), (width, -height), (width, height), (-width, height)):
        poly.Append(round(x + (dx * c + dy * s) / 2),
                    round(y + (-dx * s + dy * c) / 2))
    return poly


def keycap_shape(fp, keycap):
    dx, dy = keycap["offset_mm"]
    x, y, angle = local_to_board_pose(fp, dx * MM, dy * MM, keycap["rotation_deg"])
    layer = pcb.F_Cu if keycap["face"] == "F.Cu" else pcb.B_Cu
    return Shape(fp.GetReference(), layer, "keycap", rectangle(
        x, y, keycap["width_mm"] * MM, keycap["height_mm"] * MM, angle))


def footprint_shapes(fp, keycap=None):
    ref = fp.GetReference()
    pads = []
    for pad in fp.Pads():
        hole = None
        if pad.HasHole():
            hole = pcb.SHAPE_POLY_SET()
            pad.TransformHoleToPolygon(hole, 0, POLYGON_ERROR)
        pads.append((pad, hole))
    result = []
    for layer, courtyard in LAYERS:
        body = fp.GetCourtyard(courtyard)
        if body.OutlineCount():
            result.append(Shape(ref, layer, "courtyard", pcb.SHAPE_POLY_SET(body)))
        for pad, hole in pads:
            if pad.GetAttribute() != pcb.PAD_ATTRIB_NPTH and pad.IsOnLayer(layer):
                native = pad.GetEffectivePolygon(layer) if LAYERED_PADS else pad.GetEffectivePolygon()
                copper = pcb.SHAPE_POLY_SET(native)
                if copper.OutlineCount():
                    result.append(Shape(ref, layer, "pad", copper, pad))
            if hole is not None and hole.OutlineCount():
                result.append(Shape(ref, layer, "drill", hole))
    if keycap:
        result.append(keycap_shape(fp, keycap))
    return result


def courtyard_coverage(fp):
    return [pcb.LayerName(layer) for _, layer in LAYERS if fp.GetCourtyard(layer).OutlineCount()]


def measure_break_lines(board, lines):
    """Measure assigned copper against finite separation lines on enabled copper layers."""
    layers = board.GetEnabledLayers().CuStack()
    footprints = list(board.GetFootprints())
    copper = [(item, "", item.GetClass()) for item in board.GetTracks()]
    copper.extend((pad, fp.GetReference(), "pad") for fp in footprints for pad in fp.Pads())
    zones = {zone.m_Uuid.AsString(): (zone, "") for zone in board.Zones()}
    for fp in footprints:
        zones.update({zone.m_Uuid.AsString(): (zone, fp.GetReference()) for zone in fp.Zones()})
    copper.extend((zone, ref, "filled_zone") for zone, ref in zones.values() if not zone.GetIsRuleArea())
    segments = [(name, start, end, clearance, pcb.SEG(start, end))
                for name, start, end, clearance in lines]
    findings = []
    checked = defaultdict(set)
    skipped = set()
    for item, ref, kind in copper:
        uuid = item.m_Uuid.AsString()
        if not item.GetNetname():
            skipped.add(uuid)
            continue
        references = [ref] if ref else []
        for layer in layers:
            if not item.IsOnLayer(layer):
                continue
            layer_name = board.GetLayerName(layer)
            if kind == "pad":
                if item.GetAttribute() == pcb.PAD_ATTRIB_NPTH:
                    continue
                shape = item.GetEffectivePolygon(layer) if LAYERED_PADS else item.GetEffectivePolygon()
            elif kind == "filled_zone":
                if not item.IsFilled():
                    findings.append({"rule": "break_line_unfilled_zone", "severity": "unverified",
                                     "references": references, "layer": layer_name, "net": item.GetNetname(),
                                     "copper_uuid": uuid, "action": "Fill and save the zone before verification."})
                    continue
                if not item.HasFilledPolysForLayer(layer):
                    continue
                shape = item.GetFilledPolysList(layer)
            else:
                shape = item.GetEffectiveShape(layer)
            checked[kind].add(uuid)
            for name, start, end, clearance, segment in segments:
                witness = pcb.VECTOR2I()
                close = shape.Collide(segment, clearance + 1, None, witness)
                if not close and kind in ("pad", "filled_zone"):
                    for endpoint in (start, end):
                        if shape.Contains(endpoint):
                            witness, close = endpoint, True
                            break
                if close:
                    findings.append({"rule": "break_line_copper", "severity": "error",
                                     "references": references, "layer": layer_name, "net": item.GetNetname(),
                                     "copper_uuid": uuid, "copper_kind": kind, "break_line": name,
                                     "location_mm": point_mm(witness), "required_clearance_mm": clearance / MM,
                                     "action": "Keep assigned copper clear of the PCB separation."})
    return findings, {
        "names": [line[0] for line in lines],
        "layers": [board.GetLayerName(layer) for layer in layers],
        "checked_objects_by_kind": {kind: len(ids) for kind, ids in sorted(checked.items())},
        "unassigned_objects_excluded": len(skipped),
        "covers": "Net-assigned tracks, vias, pads and saved zone fills",
    }


PAIR_RULES = {
    ("courtyard", "courtyard"): "courtyard_collision",
    ("courtyard", "drill"): "courtyard_drill_collision",
    ("courtyard", "pad"): "courtyard_pad_collision",
    ("drill", "drill"): "drill_collision",
    ("drill", "pad"): "drill_pad_collision",
    ("pad", "pad"): "pad_collision",
}


@dataclass
class Conflict:
    rule: str
    shape: Shape
    other: Shape
    clearance: int = 0
    outside_board: bool = False

    def finding(self):
        overlap = pcb.SHAPE_POLY_SET(self.shape.polygon)
        if self.outside_board:
            overlap.BooleanSubtract(self.other.polygon, *BOOLEAN_MODE)
        else:
            overlap.BooleanIntersection(self.other.polygon, *BOOLEAN_MODE)
        area = overlap.Area() / (MM * MM)
        if area > 0:
            location = point_mm(first_point(overlap))
            measured = 0.0
        else:
            measured, location = nearest(self.shape.polygon, self.other.polygon)
        layer = self.shape.layer
        if self.rule == "courtyard_collision":
            layer = pcb.F_CrtYd if layer == pcb.F_Cu else pcb.B_CrtYd
        refs = [self.shape.ref]
        if self.other.ref:
            refs.append(self.other.ref)
        return {"severity": "error", "rule": self.rule, "references": refs,
                "layer": pcb.LayerName(layer), "location_mm": location,
                "shapes": [self.shape.kind, self.other.kind],
                "required_clearance_mm": self.clearance / MM,
                "measured_clearance_mm": measured, "overlap_mm2": area}


@dataclass
class RoutedCopper:
    item: object
    shape: object
    clearance: int

    def __post_init__(self):
        self.net = self.item.GetNetname()
        self.box = self.shape.BBox(self.clearance)


@dataclass
class RoutedCopperConflict:
    shape: Shape
    copper: RoutedCopper
    clearance: int
    location: object

    rule = "protected_copper_clearance"

    def finding(self):
        item = self.copper.item
        return {
            "severity": "error", "rule": self.rule, "references": [self.shape.ref],
            "layer": pcb.LayerName(self.shape.layer), "location_mm": point_mm(self.location),
            "shapes": [self.shape.kind, item.GetClass()],
            "copper_uuid": item.m_Uuid.AsString(), "copper_net": self.copper.net,
            "required_clearance_mm": self.clearance / MM,
            "measured_clearance_mm": self.shape.polygon.GetClearance(self.copper.shape) / MM,
        }


def board_polygon(board):
    outline = pcb.SHAPE_POLY_SET()
    try:
        closed = board.GetBoardPolygonOutlines(outline)
    except TypeError:
        # Newer KiCad requires an explicit choice about inferring a missing outline.
        closed = board.GetBoardPolygonOutlines(outline, False)
    return outline, closed and outline.OutlineCount() > 0 and outline.Area() > 0


def interior_holes(outline):
    for shell in range(outline.OutlineCount()):
        for index in range(outline.HoleCount(shell)):
            hole = pcb.SHAPE_POLY_SET()
            hole.AddOutline(outline.Hole(shell, index))
            yield hole


def cutout_contours_match(first, second, tolerance):
    """Allow only mutual containment within KiCad's polygon approximation band."""
    first_box, second_box = first.BBox(), second.BBox()
    first_bounds = (*first_box.GetOrigin(), *first_box.GetEnd())
    second_bounds = (*second_box.GetOrigin(), *second_box.GetEnd())
    if any(abs(a - b) > tolerance for a, b in zip(first_bounds, second_bounds)):
        return False
    intersection = pcb.SHAPE_POLY_SET(first)
    intersection.BooleanIntersection(second, *BOOLEAN_MODE)
    if max(first.Area(), second.Area()) - intersection.Area() <= 1:
        return True
    for inside, outside in ((first, second), (second, first)):
        permitted = pcb.SHAPE_POLY_SET(outside)
        permitted.Inflate(tolerance, pcb.CORNER_STRATEGY_ROUND_ALL_CORNERS, tolerance)
        excess = pcb.SHAPE_POLY_SET(inside)
        excess.BooleanSubtract(permitted, *BOOLEAN_MODE)
        if excess.Area() > 1:
            return False
    return True


def owned_cutout(footprint, holes):
    """Match one independently closed footprint contour to the saved PCB void."""
    edges = [item.GetBoundingBox() for item in footprint.GraphicalItems() if item.GetLayer() == pcb.Edge_Cuts]
    if not edges:
        return None, "footprint_has_no_edge_cuts"
    # A separate native perimeter ensures KiCad assembles and validates the
    # footprint's lines, arcs and curves as an interior cutout.
    isolated = pcb.BOARD()
    max_error = max(1, footprint.GetBoard().GetDesignSettings().m_MaxError)
    isolated.GetDesignSettings().m_MaxError = max_error
    try:
        copied = footprint.Duplicate(False)
    except TypeError:
        copied = footprint.Duplicate()
    copied.SetParent(isolated)
    isolated.Add(copied)
    left = min(edge.GetX() for edge in edges) - MM
    top = min(edge.GetY() for edge in edges) - MM
    right = max(edge.GetRight() for edge in edges) + MM
    bottom = max(edge.GetBottom() for edge in edges) + MM
    if any(not -(1 << 31) <= value < (1 << 31) for value in (left, top, right, bottom)):
        return None, "footprint_cutout_outside_native_coordinate_range"
    outer = pcb.PCB_SHAPE(isolated, pcb.SHAPE_T_RECT)
    outer.SetLayer(pcb.Edge_Cuts)
    outer.SetStart(pcb.VECTOR2I(left, top))
    outer.SetEnd(pcb.VECTOR2I(right, bottom))
    isolated.Add(outer)
    outline, closed = board_polygon(isolated)
    selected = list(interior_holes(outline)) if closed else []
    if len(selected) != 1:
        return None, "footprint_needs_one_closed_cutout"
    shape = selected[0]
    tolerance = min(POLYGON_ERROR, max_error)
    matches = [hole for hole in holes if cutout_contours_match(shape, hole, tolerance)]
    if len(matches) != 1:
        return None, "footprint_cutout_does_not_match_one_pcb_hole"
    return matches[0], None


class Geometry:
    def __init__(self, board, new_references=None, protected_copper_uuids=None, openings=None):
        self.new_references = new_references
        self.outline, self.closed_outline = board_polygon(board)
        settings = board.GetDesignSettings()
        self.edge_clearance = max(0, settings.m_CopperEdgeClearance)
        self.minimum_clearance = max(0, settings.m_MinClearance)
        self.hole_clearance = max(0, settings.m_HoleClearance)
        self.inset = pcb.SHAPE_POLY_SET(self.outline)
        if self.closed_outline and self.edge_clearance:
            self.inset.Inflate(-self.edge_clearance,
                               pcb.CORNER_STRATEGY_ROUND_ALL_CORNERS, POLYGON_ERROR)
        self.openings = {}
        self.owned_courtyard_voids = defaultdict(list)
        self.owned_courtyard_insets = {}
        if any(spec.get("owned_edge_cuts") for spec in (openings or {}).values()):
            holes = list(interior_holes(self.outline)) if self.closed_outline else []
            footprints = {fp.GetReference(): fp for fp in board.GetFootprints()}
        for ref, spec in (openings or {}).items():
            if spec.get("owned_edge_cuts"):
                void, reason = owned_cutout(footprints[ref], holes)
                if void is not None:
                    self.owned_courtyard_voids[ref, spec["component_face"]].append(void)
                    if spec["parent_courtyard"]:
                        self.owned_courtyard_voids[spec["parent_courtyard"], spec["mount_side"]].append(void)
            else:
                void, reason = pcb.SHAPE_POLY_SET(spec["selection"]), None
                void.BooleanSubtract(self.outline, *BOOLEAN_MODE)
            self.openings[ref] = {**spec, "void": void, "error": reason}
        self.keepouts = defaultdict(list)
        for index, zone in enumerate(board.Zones(), 1):
            if not zone.GetIsRuleArea():
                continue
            name = zone.GetZoneName() or f"keepout #{index}"
            for layer, _ in LAYERS:
                if not zone.IsOnLayer(layer):
                    continue
                for kind, applies in (
                    ("footprint keepout", zone.GetDoNotAllowFootprints()),
                    ("pad keepout", zone.GetDoNotAllowPads()),
                ):
                    if applies:
                        poly = pcb.SHAPE_POLY_SET(zone.Outline())
                        if poly.OutlineCount():
                            self.keepouts[layer].append(Shape(name, layer, kind, poly))
        self.used = defaultdict(list)
        self.routed_copper = defaultdict(list)
        if new_references or self.owned_courtyard_voids:
            for item in board.GetTracks():
                if protected_copper_uuids is not None and item.m_Uuid.AsString() not in protected_copper_uuids:
                    continue
                for layer, _ in LAYERS:
                    if item.IsOnLayer(layer):
                        clearance = max(self.minimum_clearance, item.GetOwnClearance(layer))
                        copper = item.GetEffectiveShape(layer)
                        self.routed_copper[layer].append(RoutedCopper(item, copper, clearance))

    def add(self, shapes, movable=False):
        for shape in shapes:
            self.used[shape.layer].append((shape, movable))

    def opening_measurement(self, footprint):
        ref = footprint.GetReference()
        spec = self.openings.get(ref)
        if spec is None:
            return None, []
        layer = footprint.GetLayerName()
        if spec["error"]:
            measurement = {"source": "owned_edge_cuts", "mount_side": spec["mount_side"],
                           "component_face": layer, "regions": {}, "selected_void_mm2": 0}
            return measurement, [{"rule": "pcb_owned_cutout_unverified", "severity": "error",
                                  "references": [ref], "layer": "Edge.Cuts", "reason": spec["error"],
                                  "location_mm": point_mm(footprint.GetPosition()),
                                  "action": "Provide one closed, footprint-owned interior PCB cutout."}]
        region_reports = {}
        findings = []
        for name, (left, top, right, bottom) in spec["regions"].items():
            x, y, angle = local_to_board_pose(footprint, (left + right) / 2, (top + bottom) / 2, 0)
            region = rectangle(x, y, right - left, bottom - top, angle)
            uncovered = pcb.SHAPE_POLY_SET(region)
            uncovered.BooleanSubtract(spec["void"], *BOOLEAN_MODE)
            area = uncovered.Area() / (MM * MM)
            region_reports[name] = {"vertices_mm": [point_mm(p) for p in polygon_points(region)],
                                    "blocked_area_mm2": area,
                                    "pcb_edge_clearance_mm": max(0, region.GetClearance(self.outline)) / MM}
            if area > 0:
                findings.append({"rule": "pcb_opening_access", "severity": "error",
                                 "references": [ref], "layer": layer, "region": name,
                                 "location_mm": point_mm(first_point(uncovered)), "blocked_area_mm2": area,
                                 "action": "Place the required access region within the nominated PCB opening."})
        if layer != spec["component_face"]:
            findings.append({"rule": "pcb_opening_component_face", "severity": "error",
                             "references": [ref], "layer": layer, "expected_face": spec["component_face"],
                             "action": "Use the declared component face for this PCB opening."})
        if spec.get("owned_edge_cuts"):
            void = spec["void"]
            box = void.BBox(self.edge_clearance)
            for copper_layer, obstacles in self.routed_copper.items():
                for obstacle in obstacles:
                    if not box.Intersects(obstacle.shape.BBox()):
                        continue
                    location = pcb.VECTOR2I()
                    if void.Collide(obstacle.shape, self.edge_clearance, None, location):
                        finding = RoutedCopperConflict(
                            Shape(ref, copper_layer, "PCB opening", void), obstacle, self.edge_clearance, location,
                        ).finding()
                        findings.append({**finding, "rule": "pcb_owned_cutout_copper",
                                         "action": "Reroute the indicated copper or revise the opening's pose."})
        measurement = {"mount_side": spec["mount_side"], "component_face": layer, "regions": region_reports,
                       "source": "owned_edge_cuts" if spec.get("owned_edge_cuts") else "board_selection",
                       "selected_void_mm2": spec["void"].Area() / (MM * MM)}
        if spec["parent_courtyard"]:
            measurement["parent_courtyard"] = spec["parent_courtyard"]
        return measurement, findings

    def conflicts(self, shapes, movable=False):
        for shape in shapes:
            new = self.new_references is None or shape.ref in self.new_references
            for other, other_movable in self.used[shape.layer]:
                if not new and other.ref not in self.new_references:
                    continue
                conflict = self.pair_conflict(shape, other, movable or other_movable)
                if conflict:
                    yield conflict
            if not new or shape.kind == "keycap":
                continue
            yield from self.routed_conflicts(shape)
            for keepout in self.keepouts[shape.layer]:
                if (keepout.kind == "footprint keepout" or shape.kind == "pad") and touches(
                    shape, keepout, 0,
                ):
                    yield Conflict("board_keepout", shape, keepout)
            if self.closed_outline:
                conflict = self.edge_conflict(shape, movable)
                if conflict:
                    yield conflict

    def routed_conflicts(self, shape):
        obstacles = self.routed_copper.get(shape.layer)
        if not self.new_references or not obstacles or shape.kind not in ("pad", "drill"):
            return
        pad = shape.pad
        net = pad.GetNetname() if pad is not None else None
        pad_clearance = pad.GetOwnClearance(shape.layer) if pad is not None else 0
        for obstacle in obstacles:
            if net and net == obstacle.net:
                # The native verifier still checks same-net rules and via-in-pad details.
                continue
            clearance = (max(pad_clearance, obstacle.clearance) if pad is not None
                         else self.hole_clearance)
            box = obstacle.box if clearance <= obstacle.clearance else obstacle.shape.BBox(clearance)
            if not shape.box.Intersects(box):
                continue
            location = pcb.VECTOR2I()
            if shape.polygon.Collide(obstacle.shape, clearance, None, location):
                yield RoutedCopperConflict(shape, obstacle, clearance, location)

    @staticmethod
    def pair_conflict(shape, other, movable):
        if "keycap" in (shape.kind, other.kind):
            if shape.kind == other.kind and touches(shape, other, 0):
                return Conflict("keycap_collision", shape, other)
            return None
        clearance = PLACEMENT_SPACING if movable else 0
        if touches(shape, other, clearance):
            rule = PAIR_RULES[tuple(sorted((shape.kind, other.kind)))]
            return Conflict(rule, shape, other, clearance)
        return None

    def edge_conflict(self, shape, movable):
        clearance = self.edge_clearance if movable or shape.kind == "pad" else 0
        allowed = self.inset if clearance else self.outline
        opening = self.openings.get(shape.ref) if shape.kind == "courtyard" else None
        selected_void = opening["void"] if opening and not opening.get("owned_edge_cuts") else None
        if shape.kind == "courtyard":
            key = (shape.ref, pcb.LayerName(shape.layer))
            voids = self.owned_courtyard_voids.get(key)
            cache_key = (*key, clearance)
            if voids and cache_key not in self.owned_courtyard_insets:
                allowed_with_hole = pcb.SHAPE_POLY_SET(self.outline)
                for void in voids:
                    allowed_with_hole.BooleanAdd(void, *BOOLEAN_MODE)
                if clearance:
                    allowed_with_hole.Inflate(-clearance, pcb.CORNER_STRATEGY_ROUND_ALL_CORNERS, POLYGON_ERROR)
                self.owned_courtyard_insets[cache_key] = allowed_with_hole
            if voids:
                allowed = self.owned_courtyard_insets[cache_key]
        outside = pcb.SHAPE_POLY_SET(shape.polygon)
        outside.BooleanSubtract(allowed, *BOOLEAN_MODE)
        if selected_void is not None:
            outside.BooleanSubtract(selected_void, *BOOLEAN_MODE)
        if outside.Area() <= 0:
            return None
        # Report against the actual edge. The inset is a conservative test
        # region, so clipping it alone would misreport clearance as overlap.
        return Conflict("board_edge_or_cutout", shape,
                        Shape("", shape.layer, "board outline", self.outline),
                        clearance, outside_board=True)
