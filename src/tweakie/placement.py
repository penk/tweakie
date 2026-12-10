"""Headless placement and inspection of a populated KiCad board."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from fnmatch import fnmatchcase
from math import hypot, isfinite

import pcbnew as pcb

from .mechanical import (
    Geometry, MM, POLYGON_ERROR, courtyard_coverage, footprint_shapes, local_to_board_pose,
    measure_break_lines, point_mm,
)


SIDES = ("F.Cu", "B.Cu")
TOP_BOTTOM_FLIP = getattr(pcb, "FLIP_DIRECTION_TOP_BOTTOM", False)
MAX_CANDIDATES = 100_000
I32_MAX = (1 << 31) - 1


class PlacementError(ValueError):
    def __init__(self, report):
        self.report = report
        super().__init__(report["detail"])


def invalid(rule, detail, references=(), **evidence):
    raise PlacementError({
        "status": "INVALID_PLACEMENT_INPUT", "detail": detail,
        "findings": [{"severity": "error", "rule": rule, "references": list(references),
                      **evidence}],
    })


def pose(fp):
    return [*point_mm(fp.GetPosition()), fp.GetOrientationDegrees(), fp.GetLayerName()]


def set_pose(fp, x, y, angle, side):
    if fp.IsFlipped() != (side == "B.Cu"):
        fp.Flip(fp.GetPosition(), TOP_BOTTOM_FLIP)
    if fp.GetOrientationDegrees() != angle:
        fp.SetOrientationDegrees(angle)
    fp.SetPosition(pcb.VECTOR2I(x, y))


def apply_pose(fp, coords):
    x, y, angle, side = coords
    set_pose(fp, round(x * MM), round(y * MM), angle, side)


def same_pose(first, second):
    return (all(round(a * MM) == round(b * MM) for a, b in zip(first[:2], second[:2]))
            and abs((first[2] - second[2] + 180) % 360 - 180) < 1e-8
            and first[3] == second[3])


def footprints(board):
    result = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if ref in result:
            invalid("duplicate_reference", f"Footprint reference {ref} occurs more than once.", [ref])
        result[ref] = fp
    return result


def pins(fp):
    nets = defaultdict(list)
    for pad in fp.Pads():
        if pad.GetNetname():
            nets[pad.GetNetname()].append(tuple(pad.GetPosition()))
    return nets


def numbers(values, count, label):
    if not isinstance(values, (list, tuple)) or count != len(values):
        invalid("invalid_value", f"{label} must contain {count} finite numbers.")
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) or abs(v) > I32_MAX
           or not isfinite(v) for v in values):
        invalid("invalid_value", f"{label} must contain finite numbers within KiCad's coordinate range.")
    return values


def coordinates(values, label, count):
    values = numbers(values, count, label)
    if any(abs(round(v * MM)) > I32_MAX for v in values):
        invalid("coordinate_out_of_range", f"{label} exceeds KiCad's coordinate range.")
    return tuple(round(v * MM) for v in values)


def object_value(value, label):
    if not isinstance(value, dict):
        invalid("invalid_value", f"{label} must be an object.")
    return value


def checked_object(value, label, allowed):
    value = object_value(value, label)
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        invalid("unsupported_constraint", f"{label} contains unsupported fields: {', '.join(unknown)}.",
                fields=unknown, action="Use a supported placement rule or verify the constraint separately.")
    return value


def placement_brief(value):
    brief = checked_object(value, "placement brief",
                           ("anchors", "windows", "relative", "free", "protected", "keycaps",
                            "attachments", "break_lines", "pcb_openings", "critical", "routing_quality"))
    if "critical" in brief:
        object_value(brief["critical"], "critical")
    if "routing_quality" in brief:
        from .routing_quality import validate

        validate(brief["routing_quality"])
    return brief


def pose_value(value, label):
    if not isinstance(value, (tuple, list)) or len(value) != 4 or value[3] not in SIDES:
        invalid("invalid_pose", f"{label} must be [x_mm, y_mm, angle_deg, side] with side F.Cu or B.Cu.")
    x, y = coordinates(value[:2], label, 2)
    angle, = numbers(value[2:3], 1, label)
    return [x / MM, y / MM, signed_angle(angle), value[3]]


def signed_angle(angle):
    angle %= 360
    return angle - 360 if angle > 180 else angle


def ref_patterns(value, label):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or any(not isinstance(v, str) or not v for v in value):
        invalid("invalid_reference_pattern", f"{label} must be a reference pattern or a list of patterns.")
    return value


def parse_keycaps(brief, fps):
    result = {}
    for ref, value in object_value(brief.get("keycaps", {}), "keycaps").items():
        if ref not in fps:
            invalid("unknown_reference", f"Keycap envelope references unknown footprint {ref}.", [ref])
        value = checked_object(value, f"keycaps.{ref}",
                               ("width_mm", "height_mm", "offset_mm", "rotation_deg", "face"))
        size = [value.get("width_mm"), value.get("height_mm")]
        if min(coordinates(size, f"keycaps.{ref} size", 2)) < 2:
            invalid("invalid_keycap", f"Keycap {ref} needs positive width and height in millimetres.", [ref])
        offset = value.get("offset_mm", [0, 0])
        coordinates(offset, f"keycaps.{ref}.offset_mm", 2)
        angle, = numbers([value.get("rotation_deg", 0)], 1, f"keycaps.{ref}.rotation_deg")
        face = value.get("face", "F.Cu")
        if face not in SIDES:
            invalid("invalid_keycap", f"Keycap {ref} face must be F.Cu or B.Cu.", [ref])
        result[ref] = {"width_mm": size[0], "height_mm": size[1],
                       "offset_mm": offset, "rotation_deg": angle, "face": face}
    return result


def parse_break_lines(brief):
    result = []
    for name, spec in sorted(object_value(brief.get("break_lines", {}), "break_lines").items()):
        label = f"break_lines.{name}"
        if not name.strip():
            invalid("invalid_break_line", "Each break line needs a name.")
        spec = checked_object(spec, label, ("start_mm", "end_mm", "clearance_mm"))
        start = coordinates(spec.get("start_mm"), f"{label}.start_mm", 2)
        end = coordinates(spec.get("end_mm"), f"{label}.end_mm", 2)
        margin = spec.get("clearance_mm", 0)
        clearance, = coordinates([margin], f"{label}.clearance_mm", 1)
        if start == end or margin < 0 or clearance == I32_MAX:
            invalid("invalid_break_line", f"{label} needs distinct endpoints and nonnegative clearance.")
        result.append((name, pcb.VECTOR2I(*start), pcb.VECTOR2I(*end), clearance))
    return result


def parse_pcb_openings(brief, fps):
    result = {}
    for ref, spec in object_value(brief.get("pcb_openings", {}), "pcb_openings").items():
        label = f"pcb_openings.{ref}"
        if ref not in fps:
            invalid("unknown_reference", f"{label} references an unknown footprint.", [ref])
        spec = checked_object(spec, label, ("selection_mm", "owned_edge_cuts", "allow_parent_courtyard",
                                            "mount_side", "component_face", "regions"))
        has_selector, owned = "selection_mm" in spec, "owned_edge_cuts" in spec
        if has_selector == owned or (owned and spec["owned_edge_cuts"] is not True):
            invalid("invalid_pcb_opening", f"{label} needs selection_mm or owned_edge_cuts set to true.", [ref])
        selection = None
        if has_selector:
            raw = spec["selection_mm"]
            if not isinstance(raw, list) or len(raw) < 3:
                invalid("invalid_pcb_opening", f"{label} needs a polygon with at least three vertices.")
            selection = pcb.SHAPE_POLY_SET()
            selection.NewOutline()
            for point in raw:
                selection.Append(*coordinates(point, f"{label}.selection_mm", 2))
            if selection.IsSelfIntersecting() or selection.Area() <= 0:
                invalid("invalid_pcb_opening", f"{label} needs a simple nonempty polygon.")
        regions = {}
        for name, raw_bounds in object_value(spec.get("regions"), f"{label}.regions").items():
            bounds = coordinates(raw_bounds, f"{label}.regions.{name}", 4)
            if not name.strip() or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
                invalid("invalid_pcb_opening", f"{label}.regions needs named positive-area rectangles.")
            regions[name] = bounds
        if not regions or spec.get("mount_side") not in SIDES or spec.get("component_face") not in SIDES:
            invalid("invalid_pcb_opening", f"{label} needs access regions, mount_side and component_face.")
        parent = None
        if "allow_parent_courtyard" in spec:
            attachments = object_value(brief.get("attachments", {}), "attachments")
            if not owned or spec["allow_parent_courtyard"] is not True or ref not in attachments:
                invalid("invalid_opening_mate",
                        f"{label}.allow_parent_courtyard requires an owned cutout and a named attachment parent.",
                        [ref])
            parent = read_attachment(ref, attachments[ref], fps).peer
        result[ref] = {**spec, "selection": selection, "regions": regions, "parent_courtyard": parent}
    return result


@dataclass
class Domain:
    bounds: tuple
    step: int
    angles: tuple
    side: str

    @classmethod
    def read(cls, value, label, default_bounds=None, selectors=()):
        value = checked_object(value, label, ("bounds", "step_mm", "angles_deg", "side", *selectors))
        bounds = value.get("bounds", default_bounds)
        x1, y1, x2, y2 = coordinates(bounds, f"{label}.bounds", 4)
        step, = coordinates([value.get("step_mm")], f"{label}.step_mm", 1)
        angles = value.get("angles_deg")
        side = value.get("side")
        if not isinstance(angles, list) or not angles or side not in SIDES:
            invalid("invalid_search_domain", f"{label} needs angles_deg and a side of F.Cu or B.Cu.")
        angles = tuple(dict.fromkeys(signed_angle(angle) for angle in numbers(angles, len(angles), label)))
        if x1 > x2 or y1 > y2 or step <= 0:
            invalid("invalid_search_domain", f"{label} has an empty search grid.")
        count = ((x2 - x1) // step + 1) * ((y2 - y1) // step + 1) * len(angles)
        if count > MAX_CANDIDATES:
            invalid("search_domain_too_large", f"{label} exceeds {MAX_CANDIDATES} candidate poses.",
                    candidate_count=count, action="Increase step_mm or narrow the bounds or angles.")
        return cls((x1, y1, x2, y2), step, angles, side)

    def translated_bounds(self, center):
        x1, y1, x2, y2 = self.bounds
        dx, dy = center
        bounds = x1 + dx, y1 + dy, x2 + dx, y2 + dy
        if any(abs(v) > I32_MAX for v in bounds):
            invalid("coordinate_out_of_range", "The translated search window exceeds KiCad's coordinate range.")
        return bounds

    def positions(self, center):
        x1, y1, x2, y2 = self.translated_bounds(center)
        return [(x, y) for x in range(x1, x2 + 1, self.step)
                for y in range(y1, y2 + 1, self.step)]

    def contains(self, fp, center):
        x1, y1, x2, y2 = self.translated_bounds(center)
        x, y = tuple(fp.GetPosition())
        angle = fp.GetOrientationDegrees()
        return (x1 <= x <= x2 and y1 <= y <= y2 and fp.GetLayerName() == self.side
                and any(abs((angle - a + 180) % 360 - 180) < 1e-8 for a in self.angles))

    def report(self):
        return {"bounds_mm": [v / MM for v in self.bounds], "step_mm": self.step / MM,
                "angles_deg": list(self.angles), "side": self.side}


@dataclass
class Attachment:
    offset: tuple
    rotation: float
    face: str
    position_tolerance: float
    rotation_tolerance: float

    def nominal_pose(self, fp, parent):
        x, y, angle = local_to_board_pose(parent, *self.offset, self.rotation)
        x, y = round(x), round(y)
        if abs(x) > I32_MAX or abs(y) > I32_MAX:
            invalid("coordinate_out_of_range", "The attachment pose exceeds KiCad's coordinate range.",
                    [fp.GetReference(), parent.GetReference()], expected_position_mm=[x / MM, y / MM])
        side = self.face
        if side in ("same", "opposite"):
            back = parent.IsFlipped() != (side == "opposite")
            side = "B.Cu" if back else "F.Cu"
        return [x / MM, y / MM, signed_angle(angle), side]

    def measure(self, fp, parent):
        expected = self.nominal_pose(fp, parent)
        observed = pose(fp)
        x, y = fp.GetPosition()
        position_error = hypot(x - round(expected[0] * MM), y - round(expected[1] * MM)) / MM
        rotation_error = abs(signed_angle(observed[2] - expected[2]))
        face_matches = expected[3] == observed[3]
        return {
            "parent": parent.GetReference(), "offset_mm": [v / MM for v in self.offset],
            "rotation_deg": self.rotation, "face": self.face,
            "expected_pose": expected, "observed_pose": observed,
            "position_error_mm": position_error, "position_tolerance_mm": self.position_tolerance,
            "rotation_error_deg": rotation_error, "rotation_tolerance_deg": self.rotation_tolerance,
            "face_matches": face_matches,
            "within_tolerances": (face_matches and position_error <= self.position_tolerance
                                  and rotation_error <= self.rotation_tolerance + 1e-8),
        }


@dataclass
class Assignment:
    role: str
    fixed_pose: list = None
    domain: Domain = None
    peer: str = None
    nets: tuple = ()
    attachment: Attachment = None


def read_attachment(ref, value, fps):
    label = f"attachments.{ref}"
    value = checked_object(value, label, ("parent", "offset_mm", "rotation_deg", "face",
                                          "position_tolerance_mm", "rotation_tolerance_deg"))
    parent = value.get("parent")
    if not isinstance(parent, str) or not parent or parent not in fps:
        invalid("unknown_attachment_parent", f"{label} needs an exact parent footprint reference.",
                [ref], parent=parent)
    if parent == ref:
        invalid("self_attachment", f"{ref} cannot be attached to itself.", [ref])
    face = value.get("face")
    if face not in (*SIDES, "same", "opposite"):
        invalid("invalid_attachment_face", f"{label}.face must be F.Cu, B.Cu, same, or opposite.", [ref])
    offset = coordinates(value.get("offset_mm"), f"{label}.offset_mm", 2)
    angle, = numbers([value.get("rotation_deg")], 1, f"{label}.rotation_deg")
    distance, rotation = numbers([value.get("position_tolerance_mm"), value.get("rotation_tolerance_deg")],
                                 2, f"{label} tolerances")
    if distance < 0 or not 0 <= rotation <= 180:
        invalid("invalid_attachment_tolerance",
                f"{label} needs a nonnegative position tolerance and a rotation tolerance from 0 to 180°.",
                [ref, parent])
    return Assignment("attachment", peer=parent,
                      attachment=Attachment(offset, signed_angle(angle), face, distance, rotation))


def assignments(brief, fps, geometry):
    result = {}
    for ref, value in object_value(brief.get("anchors", {}), "anchors").items():
        if ref not in fps:
            invalid("unknown_reference", f"Anchor {ref} is not a board footprint.", [ref])
        result[ref] = Assignment("mechanical anchor", fixed_pose=pose_value(value, f"anchors.{ref}"))
    for ref, value in object_value(brief.get("windows", {}), "windows").items():
        add_assignment(fps, result, ref, Assignment("window", domain=Domain.read(value, f"windows.{ref}")))
    relative = brief.get("relative", [])
    for rule in groups(relative, "relative"):
        domain = Domain.read(rule, "relative", selectors=("refs", "connected_to"))
        matches = matching_refs(fps, rule, "relative")
        peers = ref_patterns(rule.get("connected_to"), "relative.connected_to")
        net_sets = {r: set(pins(fp)) for r, fp in fps.items()}
        for ref in matches:
            anchors = {r: net_sets[ref] & nets for r, nets in net_sets.items()
                       if r != ref and any(fnmatchcase(r, peer) for peer in peers)
                       and net_sets[ref] & nets}
            if len(anchors) != 1:
                invalid("relative_net_anchor", f"{ref} needs one electrically connected anchor.",
                        [ref, *sorted(anchors)], matched_anchors=sorted(anchors),
                        action="Correct connected_to or give this part an explicit window.")
            peer, nets = next(iter(anchors.items()))
            add_assignment(fps, result, ref, Assignment("relative", domain=domain,
                                                        peer=peer, nets=tuple(sorted(nets))))
    for rule in groups(brief.get("free", []), "free"):
        default_bounds = None
        if geometry.closed_outline:
            box = geometry.outline.BBox()
            default_bounds = [*point_mm(box.GetOrigin()), *point_mm(box.GetEnd())]
        domain = Domain.read(rule, "free", default_bounds, selectors=("refs",))
        matches = matching_refs(fps, rule, "free")
        for ref in matches:
            add_assignment(fps, result, ref, Assignment("region", domain=domain))
    for ref, value in object_value(brief.get("attachments", {}), "attachments").items():
        add_assignment(fps, result, ref, read_attachment(ref, value, fps))
    return result


def add_assignment(fps, assignments, ref, assignment):
    if ref not in fps:
        invalid("unknown_reference", f"Placement role references unknown footprint {ref}.", [ref])
    if ref in assignments:
        invalid("conflicting_placement_roles", f"{ref} has conflicting placement roles.", [ref],
                roles=[assignments[ref].role, assignment.role])
    assignments[ref] = assignment


def groups(value, label):
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, list):
        invalid("invalid_value", f"{label} must be an object or a list of objects.")
    return [object_value(item, label) for item in value]


def matching_refs(fps, rule, label):
    patterns = ref_patterns(rule.get("refs"), f"{label}.refs")
    refs = {ref for ref in fps if any(fnmatchcase(ref, pattern) for pattern in patterns)}
    if not refs:
        invalid("unmatched_reference_pattern", f"{label}.refs matches no board footprint.", patterns=patterns)
    return sorted(refs, key=lambda ref: (len(ref), ref))


def protected_poses(brief, fps, new_references=None):
    result = {ref: pose(fp) for ref, fp in fps.items()
              if fp.IsLocked() or (new_references is not None and ref not in new_references)}
    protected = brief.get("protected", [])
    if isinstance(protected, list):
        if any(not isinstance(ref, str) or ref not in fps for ref in protected):
            invalid("unknown_reference", "protected must list board footprint references.")
        result.update((ref, pose(fps[ref])) for ref in protected)
    elif isinstance(protected, dict):
        for ref, value in protected.items():
            if ref not in fps:
                invalid("unknown_reference", f"{ref} is not a board footprint.", [ref])
            result[ref] = pose_value(value, f"protected.{ref}")
    else:
        invalid("invalid_value", "protected must list references or map them to fixed poses.")
    return result


def drill_only(fp):
    pads = list(fp.Pads())
    return (bool(fp.GetAttributes() & pcb.FP_BOARD_ONLY) and bool(pads)
            and all(p.HasHole() and p.GetAttribute() == pcb.PAD_ATTRIB_NPTH and not p.GetNumber()
                    for p in pads)
            and not list(fp.GraphicalItems()) and not list(fp.Models()))


def footprint_record(fp, assignment, protected):
    result = {"role": assignment.role if assignment else "unassigned", "pose": pose(fp),
              "locked": fp.IsLocked(), "protected": protected,
              "courtyard_layers": courtyard_coverage(fp)}
    if assignment and assignment.role == "relative":
        result.update(anchor=assignment.peer, nets=list(assignment.nets))
    if assignment and assignment.domain:
        result["search_domain"] = assignment.domain.report()
    return result


def on_board_issue(rule, severity, fp, **other):
    return {"rule": rule, "severity": severity, "references": [fp.GetReference()],
            "location_mm": point_mm(fp.GetPosition()), "layer": fp.GetLayerName(), **other}


def constraints(fp, assignment, protected, fps, check_domain):
    findings = []
    if protected and not same_pose(protected, pose(fp)):
        findings.append(on_board_issue("protected_pose_changed", "error", fp,
                                       expected_pose=protected, observed_pose=pose(fp),
                                       action="Keep the protected footprint at its recorded pose."))
    if assignment:
        if assignment.fixed_pose and not same_pose(assignment.fixed_pose, pose(fp)):
            findings.append(on_board_issue("anchor_pose_changed", "error", fp,
                                           expected_pose=assignment.fixed_pose, observed_pose=pose(fp),
                                           action="Restore the anchor pose or revise its mechanical constraint."))
        if check_domain and assignment.domain:
            center = tuple(fps[assignment.peer].GetPosition()) if assignment.peer else (0, 0)
            if not assignment.domain.contains(fp, center):
                findings.append(on_board_issue("outside_placement_domain", "error", fp,
                                               center_mm=[v / MM for v in center],
                                               search_domain=assignment.domain.report(),
                                               action="Return the footprint to its legal placement domain."))
    return findings


def coverage_findings(fp, record):
    findings = []
    if not record["courtyard_layers"]:
        if drill_only(fp):
            record["courtyard_coverage"] = "drill_only_board_feature"
        else:
            record["courtyard_coverage"] = "missing"
            findings.append(on_board_issue("missing_courtyard", "unverified", fp,
                                           action="Provide an accurate courtyard in the footprint library."))
    else:
        record["courtyard_coverage"] = "present"
    if any(zone.GetIsRuleArea() for zone in fp.Zones()):
        findings.append(on_board_issue("footprint_local_keepout", "unverified", fp,
                                       action="Verify the footprint-local keepout independently."))
    return findings


def report(geometry, fps, plans, protected, keycaps, references=None, break_checks=None):
    findings, collisions, records = list(break_checks[0]) if break_checks else [], {}, {}
    if not geometry.closed_outline:
        findings.append({"rule": "board_outline", "severity": "error", "references": [],
                         "layer": "Edge.Cuts", "action": "Provide a closed KiCad board outline and cutouts."})
    for ref in sorted(fps if references is None else references):
        fp = fps[ref]
        assignment = plans.get(ref)
        pinned = ref in protected or bool(assignment and assignment.fixed_pose)
        if ref in protected and not assignment:
            assignment = Assignment("locked" if fp.IsLocked() else "protected")
        record = footprint_record(fp, assignment, pinned)
        records[ref] = record
        findings.extend(coverage_findings(fp, record))
        findings.extend(constraints(fp, assignment, protected.get(ref), fps, references is None))
        opening, opening_findings = geometry.opening_measurement(fp)
        if opening:
            record["pcb_opening"] = opening
            findings.extend(opening_findings)
        attachment = assignment.attachment if assignment else None
        if attachment and references is None:
            measurement = attachment.measure(fp, fps[assignment.peer])
            record["attachment"] = measurement
            if not measurement["within_tolerances"]:
                findings.append(on_board_issue(
                    "attachment_pose_mismatch", "error", fp, references=[ref, assignment.peer],
                    **measurement, action="Restore a permitted pose for the attachment.",
                ))
        movable = bool(assignment and (assignment.domain or attachment) and not pinned)
        shapes = footprint_shapes(fp, keycaps.get(ref))
        for conflict in geometry.conflicts(shapes, movable):
            finding = conflict.finding()
            if len(finding["references"]) == 2 and finding["rule"] != "board_keepout":
                finding["references"].reverse()
                finding["shapes"].reverse()
            key = (finding["rule"], tuple(finding["references"]), finding["layer"],
                   finding.get("copper_uuid"))
            strength = finding.get("overlap_mm2", 0), -finding["measured_clearance_mm"]
            if key not in collisions or strength > collisions[key][0]:
                collisions[key] = strength, finding
        geometry.add(shapes, movable)
    for _, finding in collisions.values():
        eligible = [ref for ref in finding["references"]
                    if ref in records and not records[ref]["protected"]]
        finding["movable_references"] = eligible
        if finding.get("copper_uuid"):
            finding["action"] = "Choose a new footprint pose that clears the retained copper."
        else:
            finding["action"] = ("Try another legal pose for a movable reference." if eligible else
                                 "Revise an incompatible supplied pose or mechanical constraint.")
        findings.append(finding)
    complete = not any(item["severity"] == "unverified" for item in findings)
    passes = not any(item["severity"] == "error" for item in findings)
    status = "INSPECTED"
    if not passes:
        status = "MECHANICAL_CONFLICT"
    elif not complete:
        status = "MECHANICAL_COVERAGE_INCOMPLETE"
    result = {
        "status": status, "passes_geometry": passes, "passes_required_coverage": complete,
        "findings": findings, "footprints": records,
        "coverage": {
            "board_outline": geometry.closed_outline,
            "courtyards": dict(Counter(rec["courtyard_coverage"] for rec in records.values())),
            "keycap_envelopes": sorted(keycaps),
            "height_and_connector_access": "unverified",
            "copper_layers_checked": ["F.Cu", "B.Cu"],
            "drill_polygon_tolerance_mm": POLYGON_ERROR / MM,
        },
    }
    if geometry.new_references is not None:
        result["retrofit"] = {"new_references": sorted(geometry.new_references),
                              "retained_references": sorted(fps.keys() - geometry.new_references)}
    if break_checks is not None:
        result["coverage"]["break_lines"] = break_checks[1]
    return result


def retrofit_references(fps, references):
    if isinstance(references, str):
        invalid("invalid_retrofit_references", "ECO placement needs a collection of new footprint references.")
    try:
        refs = frozenset(references)
    except TypeError:
        invalid("invalid_retrofit_references", "ECO placement needs a collection of new footprint references.")
    if not all(isinstance(ref, str) for ref in refs):
        invalid("invalid_retrofit_references", "ECO footprint references must be strings.")
    unknown = sorted(refs - fps.keys())
    if unknown:
        invalid("unknown_retrofit_references", "ECO references unknown new footprints.", unknown)
    return refs


def inspect(board, brief=None, *, new_references=None, protected_copper_uuids=None):
    """Measure saved placement. Supply original copper UUIDs when inspecting a routed ECO."""
    brief = placement_brief(brief if brief is not None else {})
    fps = footprints(board)
    if new_references is not None:
        new_references = retrofit_references(fps, new_references)
    geometry = Geometry(board, new_references, protected_copper_uuids, parse_pcb_openings(brief, fps))
    lines = parse_break_lines(brief)
    break_checks = measure_break_lines(board, lines) if lines else None
    return report(geometry, fps, assignments(brief, fps, geometry),
                  protected_poses(brief, fps, new_references), parse_keycaps(brief, fps),
                  break_checks=break_checks)


def ranked_poses(fp, domain, center, targets, pair_nets):
    positions = domain.positions(center)
    middle_x = (positions[0][0] + positions[-1][0]) // 2
    middle_y = (positions[0][1] + positions[-1][1]) // 2
    candidates = []
    for angle in domain.angles:
        set_pose(fp, 0, 0, angle, domain.side)
        nets = [(net, offsets, targets[net]) for net, offsets in pins(fp).items() if targets[net]]
        for x, y in positions:
            length = sum(min(abs(x + px - tx) + abs(y + py - ty)
                             for px, py in offsets for tx, ty in peers)
                         * (4 if net in pair_nets else 1) for net, offsets, peers in nets)
            candidates.append((length, abs(x - middle_x) + abs(y - middle_y), x, y, angle))
    return sorted(candidates)


def choose(fp, assignment, center, targets, geometry, keycap):
    ref = fp.GetReference()
    domain = assignment.domain
    rejected = Counter()
    witnesses = []
    candidates = ranked_poses(fp, domain, center, targets, assignment.nets)
    for tested, (_, _, x, y, angle) in enumerate(candidates, 1):
        set_pose(fp, x, y, angle, domain.side)
        _, opening_findings = geometry.opening_measurement(fp)
        if opening_findings:
            witness = opening_findings[0]
            rejected[witness["rule"]] += 1
            if len(witnesses) < 3 and not any(w["rule"] == witness["rule"] for w in witnesses):
                witnesses.append({**witness, "candidate_pose": pose(fp)})
            continue
        shapes = footprint_shapes(fp, keycap)
        conflict = next(geometry.conflicts(shapes, movable=True), None)
        if not conflict:
            geometry.add(shapes, movable=True)
            return tested
        rejected[conflict.rule] += 1
        if len(witnesses) < 3 and not any(w["rule"] == conflict.rule for w in witnesses):
            witnesses.append({**conflict.finding(), "candidate_pose": pose(fp)})
    raise PlacementError({
        "status": "PLACEMENT_FAILED", "detail": f"{ref} has no legal pose in its search domain.",
        "findings": [{"severity": "error", "rule": "exhausted_search", "references": [ref],
                      "center_mm": [v / MM for v in center], "search_domain": domain.report(),
                      "candidates_tested": len(candidates), "rejections": dict(rejected),
                      "witnesses": witnesses,
                      "action": "Try a larger legal region or revise the blocking constraints."}],
    })


def place_attachment(fp, attachment, parent, geometry, keycap):
    expected = attachment.nominal_pose(fp, parent)
    apply_pose(fp, expected)
    _, opening_findings = geometry.opening_measurement(fp)
    if opening_findings:
        raise PlacementError({"status": "PLACEMENT_FAILED",
                              "detail": f"{fp.GetReference()} cannot access its PCB opening.",
                              "findings": opening_findings})
    shapes = footprint_shapes(fp, keycap)
    conflict = next(geometry.conflicts(shapes, movable=True), None)
    if conflict:
        ref, parent_ref = fp.GetReference(), parent.GetReference()
        raise PlacementError({
            "status": "PLACEMENT_FAILED", "detail": f"{ref}'s nominal attachment to {parent_ref} is blocked.",
            "findings": [on_board_issue(
                "attachment_collision", "error", fp, references=[ref, parent_ref], expected_pose=expected,
                witness=conflict.finding(), action="Revise the nominal pose or the blocking constraint.",
            )],
        })
    geometry.add(shapes, movable=True)
    return 1


def add_targets(targets, fp):
    for net, points in pins(fp).items():
        targets[net].extend(points)


def place(board, brief):
    """Place every footprint using the brief. Restore input poses on failure."""
    if list(board.GetTracks()):
        invalid("unsupported_board", "Placement requires a two-layer board with zero tracks and vias.")
    return place_board(board, brief, footprints(board), None)


def place_retrofit(board, brief, new_references):
    """Place only explicitly newly populated references on an existing board."""
    fps = footprints(board)
    refs = retrofit_references(fps, new_references)
    for ref in refs:
        # KiCad 8 can leave the courtyard cache empty after loading a library footprint.
        fps[ref].BuildCourtyardCaches()
    return place_board(board, brief, fps, refs)


def position_owned_cutouts(openings, brief, fps, protected):
    """Resolve cutout-bearing poses before the board outline is evaluated."""
    pending = {ref for ref, spec in openings.items() if spec.get("owned_edge_cuts")}
    if not pending:
        return
    anchors = object_value(brief.get("anchors", {}), "anchors")
    attachments = object_value(brief.get("attachments", {}), "attachments")
    resolved = set(protected)

    def resolve(ref, ancestry):
        if ref in resolved:
            return
        if ref in ancestry:
            invalid("placement_dependency_cycle", "The owned-cutout attachment chain has a cycle.",
                    [*ancestry, ref])
        if ref in anchors:
            apply_pose(fps[ref], pose_value(anchors[ref], f"anchors.{ref}"))
        elif ref in attachments:
            assignment = read_attachment(ref, attachments[ref], fps)
            parent = assignment.peer
            resolve(parent, [*ancestry, ref])
            apply_pose(fps[ref], assignment.attachment.nominal_pose(fps[ref], fps[parent]))
        else:
            invalid("unresolved_owned_cutout_pose",
                    "A movable cutout needs an exact anchor or an attachment to a resolved pose.",
                    [*ancestry, ref])
        resolved.add(ref)

    for ref in sorted(pending):
        resolve(ref, [])


def place_board(board, brief, fps, new_references):
    if board.GetCopperLayerCount() != 2:
        invalid("unsupported_board", "Placement requires a two-layer board.")
    brief = placement_brief(brief)
    parse_break_lines(brief)
    openings = parse_pcb_openings(brief, fps)
    protected = protected_poses(brief, fps, new_references)
    keycaps = parse_keycaps(brief, fps)
    original = {ref: pose(fp) for ref, fp in fps.items()}
    for ref, fixed in protected.items():
        if not same_pose(fixed, original[ref]):
            invalid("protected_pose_changed", f"{ref} does not match its protected pose.", [ref],
                    expected_pose=fixed, observed_pose=original[ref])

    tested = {}
    try:
        position_owned_cutouts(openings, brief, fps, protected)
        geometry = Geometry(board, new_references, openings=openings)
        if not geometry.closed_outline:
            invalid("board_outline", "Placement requires a closed KiCad board outline and cutouts.")
        plans = assignments(brief, fps, geometry)
        required = fps.keys() - protected.keys() if new_references is None else new_references
        unassigned = sorted(required - plans.keys())
        if unassigned:
            invalid("unassigned_footprints", "Every footprint to be placed needs an explicit role.", unassigned,
                    action="Assign anchors, windows, attachments, relative groups, free regions, or protected poses.")
        for ref, fixed in protected.items():
            assignment = plans.get(ref)
            if assignment and assignment.fixed_pose and not same_pose(assignment.fixed_pose, fixed):
                invalid("protected_anchor_conflict", f"{ref}'s anchor and protected pose disagree.", [ref],
                        expected_pose=fixed, requested_pose=assignment.fixed_pose)
        targets = defaultdict(list)
        pinned = {ref for ref, assignment in plans.items() if assignment.fixed_pose} | protected.keys()
        for ref, fp in fps.items():
            assignment = plans.get(ref)
            if ref not in protected and assignment.fixed_pose:
                apply_pose(fp, assignment.fixed_pose)
            if ref in pinned:
                add_targets(targets, fp)
        fixed_geometry = report(geometry, fps, plans, protected, keycaps, references=pinned)
        if not fixed_geometry["passes_geometry"] or not fixed_geometry["passes_required_coverage"]:
            fixed_geometry.update(status="PLACEMENT_FAILED",
                                  detail="The fixed footprint poses failed mechanical inspection.")
            raise PlacementError(fixed_geometry)
        pending = {ref: assignment for ref, assignment in plans.items() if ref not in pinned}
        placed = set(pinned)
        while pending:
            for ref, assignment in list(pending.items()):
                if assignment.peer and assignment.peer not in placed:
                    continue
                fp = fps[ref]
                if not courtyard_coverage(fp):
                    raise PlacementError({
                        "status": "PLACEMENT_FAILED", "detail": f"{ref} needs a courtyard to be moved.",
                        "findings": [on_board_issue("missing_courtyard", "unverified", fp,
                                                   action="Supply a courtyard or a fixed mechanical pose.")],
                    })
                if assignment.attachment:
                    tested[ref] = place_attachment(fp, assignment.attachment, fps[assignment.peer],
                                                   geometry, keycaps.get(ref))
                else:
                    center = tuple(fps[assignment.peer].GetPosition()) if assignment.peer else (0, 0)
                    tested[ref] = choose(fp, assignment, center, targets, geometry, keycaps.get(ref))
                add_targets(targets, fp)
                placed.add(ref)
                del pending[ref]
                break
            else:
                if any(rule.attachment for rule in pending.values()):
                    invalid("placement_dependency_cycle", "No pending footprint has an already placed parent.",
                            sorted(pending), parents={ref: rule.peer for ref, rule in pending.items()})
                invalid("relative_dependency_cycle", "No relative footprint has an already placed anchor.",
                        sorted(pending), anchors={ref: rule.peer for ref, rule in pending.items()})

        measured = report(Geometry(board, new_references, openings=openings), fps, plans, protected, keycaps)
        for ref, count in tested.items():
            measured["footprints"][ref]["candidates_tested"] = count
        if not measured["passes_geometry"] or not measured["passes_required_coverage"]:
            measured.update(status="PLACEMENT_FAILED", detail="Placement did not pass mechanical inspection.")
            raise PlacementError(measured)
        measured.update(status="PLACED", anchors=len(brief.get("anchors", {})), solver_placed=len(tested))
        return measured
    except Exception:
        for ref, fp in fps.items():
            if ref not in protected and not same_pose(original[ref], pose(fp)):
                apply_pose(fp, original[ref])
        raise
