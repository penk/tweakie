"""Spacing between facing straight conductor tracks in a rendered copper layer."""

import math
from collections import Counter
from dataclasses import dataclass, replace
from typing import Optional


ANGLE_DEGREES = 2.0
_NUMERIC_MM = 1e-8
_SIDE_PROBE_MM = 0.00006
_EXCLUDED_APERTURES = {
    "NonConductor", "CopperBalancing", "ComponentPad", "SMDPad", "ViaPad",
    "EdgeConnectorPad", "TestPad", "CastellatedPad", "FiducialPad", "WasherPad",
    "HeatsinkPad", "BGA", "ViaDrill", "ComponentDrill", "MechanicalDrill", "Profile",
}


def _attribute(attrs, name):
    values = (attrs or {}).get(name, [])
    return values[0] if isinstance(values, (list, tuple)) and len(values) == 1 and values[0] else None


@dataclass(frozen=True)
class Track:
    object_number: int
    start: tuple
    end: tuple
    radius_mm: float
    net: Optional[str]
    image: object
    curved: bool
    aperture_function: Optional[str]

    def key(self):
        points = tuple(sorted(tuple(round(v, 9) for v in point) for point in (self.start, self.end)))
        return points, round(self.radius_mm, 9), self.curved


def track_from_object(item, number, image, attributes):
    """Classify a dark drawn stroke. Flash and region objects never become tracks."""
    from gerbonara.graphic_objects import Arc, Line
    from gerbonara.utils import MM

    if not isinstance(item, (Line, Arc)):
        return None
    aperture_attrs = item.aperture.attrs or {}
    functions = aperture_attrs.get(".AperFunction", ())
    function = functions[0] if functions else None
    if function in _EXCLUDED_APERTURES:
        return None
    line = item.converted(MM)
    start, end = (line.x1, line.y1), (line.x2, line.y2)
    if start == end and isinstance(item, Line):
        return None  # A zero-length round draw is a circular flash in the copper image.
    return Track(number, start, end, line.aperture.equivalent_width(MM) / 2,
                 _attribute(attributes, ".N"), image, isinstance(item, Arc), function)


def apply_net_reference(copper, tracks, reference_copper, reference_tracks):
    """Transfer net labels only from an identical composite with the same conductor objects."""
    if not copper.equals(reference_copper):
        raise ValueError("Net reference has different composite copper geometry")
    if Counter(track.key() for track in tracks) != Counter(track.key() for track in reference_tracks):
        raise ValueError("Net reference does not match the plotted conductor objects")
    labels = {}
    for track in reference_tracks:
        labels.setdefault(track.key(), set()).add(track.net)
    if any(len(nets) != 1 for nets in labels.values()):
        raise ValueError("Net reference has conflicting labels for a conductor geometry")
    resolved = []
    for track in tracks:
        net = next(iter(labels.get(track.key(), ())), None)
        if net is not None and track.net is not None and track.net != net:
            raise ValueError("Net reference conflicts with a plotted object net label")
        resolved.append(replace(track, net=track.net or net))
    return resolved


def _dot(first, last):
    return first[0] * last[0] + first[1] * last[1]


def _difference(first, last):
    return first[0] - last[0], first[1] - last[1]


def _unit(start, end):
    d = _difference(end, start)
    length = math.hypot(*d)
    return (d[0] / length, d[1] / length), length


def _geometry_parts(shape):
    if shape.is_empty:
        return
    if hasattr(shape, "geoms"):
        for member in shape.geoms:
            yield from _geometry_parts(member)
    else:
        yield shape


def _project(parts, origin, axis):
    from shapely import get_coordinates

    for shape in _geometry_parts(parts):
        coords = get_coordinates(shape)
        if len(coords) > 1:
            values = [_dot(_difference(p, origin), axis) for p in coords]
            yield min(values), max(values)


def _uncovered(lo, hi, blocked):
    cursor = lo
    for start, finish in sorted(blocked):
        start, finish = max(lo, start), min(hi, finish)
        if finish <= cursor:
            continue
        if start > cursor + _NUMERIC_MM:
            yield cursor, start
        cursor = finish
    if hi > cursor + _NUMERIC_MM:
        yield cursor, hi


def _facing_run(first, last, copper, limit):
    from shapely.geometry import LineString, Polygon

    u, length = _unit(first.start, first.end)
    v, last_length = _unit(last.start, last.end)
    if _dot(u, v) < 0:
        v = -v[0], -v[1]
        second_origin = last.end
    else:
        second_origin = last.start
    projection = _dot(u, v)
    if projection < math.cos(math.radians(ANGLE_DEGREES)):
        return None
    n = -u[1], u[0]
    offset = _difference(second_origin, first.start)
    if _dot(offset, n) + _dot(v, n) * last_length / 2 < 0:
        n = -n[0], -n[1]
    normal = -v[1], v[0]
    if _dot(normal, n) < 0:
        normal = -normal[0], -normal[1]

    # Work with the flat sides of each conductor capsule, excluding round endpoints.
    facing_start = _difference(offset, (normal[0] * last.radius_mm, normal[1] * last.radius_mm))
    projected_start = _dot(facing_start, u)
    lo, hi = max(0, projected_start), min(length, projected_start + last_length * projection)
    if hi <= lo + _NUMERIC_MM:
        return None
    slope = _dot(v, n) / projection

    def gap(t):
        return _dot(facing_start, n) + slope * (t - projected_start) - first.radius_mm

    if abs(slope) < _NUMERIC_MM:
        if not _NUMERIC_MM < gap(lo) < limit - _NUMERIC_MM:
            return None
    else:
        candidates = sorted((lo + (_NUMERIC_MM - gap(lo)) / slope, lo + (limit - gap(lo)) / slope))
        lo, hi = max(lo, candidates[0]), min(hi, candidates[1])
        if hi <= lo + _NUMERIC_MM:
            return None
    # Shrink only the tested strip edges, avoiding numeric overlap with the shaft borders.
    # The clearance measurement itself still uses the exact native shaft geometry.
    inset = min(_SIDE_PROBE_MM, min(gap(lo), gap(hi)) / 4)

    def xy(t, y):
        return first.start[0] + u[0] * t + n[0] * y, first.start[1] + u[1] * t + n[1] * y

    def a(t, margin=0):
        return xy(t, first.radius_mm + margin)

    def b(t, margin=0):
        return xy(t, first.radius_mm + gap(t) + margin)

    void_strip = Polygon([a(lo, inset), a(hi, inset), b(hi, -inset), b(lo, -inset)])
    obstructed = copper.intersection(void_strip)
    blocked = list(_project(obstructed, first.start, u))
    # Clear Gerber operations may erase a nominal shaft. Require both facing walls
    # to be backed by actual copper over the proposed open run.
    for side, margin in ((a, -_SIDE_PROBE_MM), (b, _SIDE_PROBE_MM)):
        border = LineString([side(lo, margin), side(hi, margin)])
        blocked.extend(_project(border.difference(copper), first.start, u))
    exposed = list(_uncovered(lo, hi, blocked))
    if first.image.intersects(last.image):
        # A short opening adjacent to an intentional join is a corner, not a
        # facing run. A longer divergent portion still leaves a measurable slot.
        stroke_width = 2 * max(first.radius_mm, last.radius_mm)
        exposed = [(left, right) for left, right in exposed if right - left > stroke_width + _NUMERIC_MM]
    if not exposed:
        return None
    # Measure away from occluder edges. Report the exact infimum over exposed
    # straight portions and a visible interior line for locating the violation.
    left, right = min(exposed, key=lambda span: min(map(gap, span)))
    witness = (left + right) / 2
    return {
        "gap_mm": round(gap(witness), 7),
        "minimum_facing_gap_mm": round(min(gap(left), gap(right)), 7),
        "max_exposed_facing_run_mm": round(max(right - left for left, right in exposed), 7),
        "endpoints_mm": [[round(v, 6) for v in point] for point in (a(witness), b(witness))],
        "plot_objects": [first.object_number, last.object_number],
        "conductor_strokes": [
            {"plot_object": track.object_number, "width_mm": round(2 * track.radius_mm, 7),
             "centerline_mm": [list(track.start), list(track.end)]}
            for track in (first, last)
        ],
        "net": first.net,
    }


def check_same_net_spacing(copper, tracks, limit):
    """Audit visible parallel shafts and report unavailable net/geometry coverage."""
    from shapely import STRtree

    active = [track for track in tracks if copper.intersects(track.image)]
    unlabelled = [track.object_number for track in active if track.net is None]
    curved = [track.object_number for track in active if track.curved]
    nets_by_stroke = {}
    for track in active:
        if track.net is not None:
            nets_by_stroke.setdefault(track.key(), set()).add(track.net)
    ambiguous = {track.object_number for track in active if len(nets_by_stroke.get(track.key(), ())) > 1}
    straight = [track for track in active if track.net is not None and not track.curved
                and track.object_number not in ambiguous]
    shapes = [track.image for track in straight]
    findings = []
    nearby_pairs = STRtree(shapes).query(shapes, predicate="dwithin", distance=limit).T if shapes else ()
    for i, j in nearby_pairs:
        if i >= j or straight[i].net != straight[j].net:
            continue
        finding = _facing_run(straight[i], straight[j], copper, limit)
        if finding is not None:
            findings.append(finding)
    return {
        "status": "fail" if findings else "unverified" if unlabelled or curved or ambiguous else "pass",
        "minimum_spacing_mm": limit,
        "max_parallel_angle_degrees": ANGLE_DEGREES,
        "scope": "Straight conductor shafts compared within the reported analysis angle. "
                 "A corner next to a joined pair needs an exposed run longer than the wider stroke.",
        "active_drawn_conductors": len(active),
        "checked_labelled_straight_conductors": len(straight),
        "unlabelled_conductors": unlabelled,
        "ambiguous_conductors": sorted(ambiguous),
        "unsupported_curved_conductors": curved,
        "findings": sorted(findings, key=lambda result: (result["gap_mm"], result["plot_objects"])),
    }
