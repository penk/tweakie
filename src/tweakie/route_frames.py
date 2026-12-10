"""Install explicitly ordered, single-layer pad links along selected local axes."""

from collections import Counter
import itertools
import math
import time

import pcbnew as pcb

from ._router_board import _protected_digest, load_board, save_board
from .mechanical import MM, point_mm
from .project import check_project, copy_project, project_hashes, write_json
from .seed_open import (Obstacles, Rules, _install, _items, _mechanical, _opens, _passing_critical, _passing_routing_quality,
                        _save_candidate)
from .verification import verify


_ANGLE_TOLERANCE = .02


class PlanError(ValueError):
    def __init__(self, index, code, message, **details):
        super().__init__(f"links[{index}]: {message}")
        self.report = {"link_index": index, "code": code, **details}


def _exact_keys(obj, required, optional=()):
    return isinstance(obj, dict) and set(required) <= obj.keys() <= set(required) | set(optional)


def _pad(board, index, endpoint, footprints, layer):
    if (not _exact_keys(endpoint, ("reference", "pad"), ("kind",))
            or any(not isinstance(endpoint[key], str) or not endpoint[key] for key in ("reference", "pad"))
            or endpoint.get("kind") not in (None, "paste", "plated_through_hole")
            or "kind" in endpoint and endpoint["kind"] is None):
        raise PlanError(index, "invalid_endpoint", "Use a reference and pad number, with an optional pad kind.")
    label = f"{endpoint['reference']}.{endpoint['pad']}"
    fp = footprints.get(endpoint["reference"])
    if fp is None:
        raise PlanError(index, "unknown_reference", f"No native footprint {endpoint['reference']!r}.")
    pads = [pad for pad in fp.Pads() if pad.GetNumber() == endpoint["pad"] and pad.IsOnLayer(layer)]
    kind = endpoint.get("kind")
    if kind == "paste":
        paste = pcb.F_Paste if layer == pcb.F_Cu else pcb.B_Paste
        pads = [pad for pad in pads if pad.IsOnLayer(paste) and not pad.HasHole()]
    elif kind == "plated_through_hole":
        pads = [pad for pad in pads if pad.GetAttribute() == pcb.PAD_ATTRIB_PTH and pad.HasHole()]
    pads = [pad for pad in pads if pad.GetAttribute() != pcb.PAD_ATTRIB_NPTH]
    if len(pads) != 1:
        raise PlanError(index, "ambiguous_pad" if pads else "pad_missing_on_layer",
                        f"{label} identifies {len(pads)} pads on {board.GetLayerName(layer)}.",
                        pad_centers_mm=[point_mm(pad.GetPosition()) for pad in pads],
                        action="Choose the routing layer and specify kind paste or plated_through_hole for multipart pads.")
    return pads[0]


def _angle(frame, index, footprints):
    if _exact_keys(frame, ("reference",)) and isinstance(frame["reference"], str) and frame["reference"] in footprints:
        return footprints[frame["reference"]].GetOrientationDegrees() % 360
    if _exact_keys(frame, ("angle_deg",)):
        angle = frame["angle_deg"]
        if type(angle) in (float, int) and -360 <= angle <= 360:
            return angle % 360
    raise PlanError(index, "invalid_frame", "Use an existing footprint reference or an angle from -360 to 360 degrees.")


def _resolve(board, plan):
    if not _exact_keys(plan, ("links",)) or not isinstance(plan["links"], list) or not plan["links"]:
        raise ValueError("Frame plan requires a nonempty links array")
    footprints = {fp.GetReference(): fp for fp in board.GetFootprints()}
    layers = {"F.Cu": pcb.F_Cu, "B.Cu": pcb.B_Cu}
    result = []
    for index, row in enumerate(plan["links"]):
        if (not _exact_keys(row, ("start", "end", "layer", "frames"))
                or not isinstance(row["layer"], str) or row["layer"] not in layers
                or not isinstance(row["frames"], list) or not 1 <= len(row["frames"]) <= 2):
            raise PlanError(index, "invalid_link", "Provide start, end, F.Cu or B.Cu, and one or two local frames.")
        layer = layers[row["layer"]]
        start, end = [_pad(board, index, row[key], footprints, layer) for key in ("start", "end")]
        net = start.GetNetname()
        if not net or net != end.GetNetname():
            raise PlanError(index, "net_mismatch", "Both pads must belong to the same named native net.",
                            start_net=net, end_net=end.GetNetname())
        if start.m_Uuid.AsString() == end.m_Uuid.AsString():
            raise PlanError(index, "identical_endpoints", "Choose two different physical pads.")
        angles = tuple(dict.fromkeys(_angle(frame, index, footprints) for frame in row["frames"]))
        result.append((row, start, end, net, layer, angles))
    return result


def _shift(point, unit, length):
    return point[0] + unit[0] * length, point[1] + unit[1] * length


def _direction(angle):
    rad = math.radians(angle)
    return math.cos(rad), -math.sin(rad)


def _axes(angle):
    return _direction(angle), _direction(angle - 90)


def _delta(a, b):
    return b[0] - a[0], b[1] - a[1]


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def _cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def _octiles(start, end, angle):
    u, v = _axes(angle)
    delta = _delta(start, end)
    a, b = _dot(delta, u), _dot(delta, v)
    diagonal = min(abs(a), abs(b))
    u_step, v_step = math.copysign(diagonal, a), math.copysign(diagonal, b)
    unit, excess = (u, a - u_step) if abs(a) >= abs(b) else (v, b - v_step)
    for fraction in (0, 1, .5, .25, .75):
        bend = _shift(start, unit, excess * fraction)
        other = _shift(_shift(bend, u, u_step), v, v_step)
        yield start, bend, other, end


def _mixed_bends(start, end, angles):
    delta = _delta(start, end)
    directions = [[_direction(angle + 45 * step) for step in range(8)] for angle in angles]
    for left, right in itertools.product(*directions):
        determinant = _cross(left, right)
        if abs(determinant) < .001:
            continue
        a, b = _cross(delta, right) / determinant, _cross(left, delta) / determinant
        if a >= 0 and b >= 0 and a + b <= math.hypot(*delta) + 10 * MM:
            yield start, _shift(start, left, a), end


def _detours(start, end, angle):
    u, v = _axes(angle)
    delta = _delta(start, end)
    if abs(_dot(delta, u)) < abs(_dot(delta, v)):
        u, v = v, u
    along = _dot(delta, u)
    for distance in (.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 7):
        for side in (-1, 1):
            for margin in range(1, 6):
                step = math.copysign(min(margin * MM, abs(along) / 3), along)
                entrance = _shift(_shift(start, v, distance * side * MM), u, step)
                exit_ = _shift(entrance, u, along - 2 * step)
                for head, tail in itertools.product(_octiles(start, entrance, angle), _octiles(exit_, end, angle)):
                    yield (*head, *tail)


def _simplify(points):
    path = []
    for xy in points:
        point = tuple(round(axis) for axis in xy)
        if path and math.dist(path[-1], point) <= 3:
            if xy == points[-1]:
                path[-1] = point
            continue
        if len(path) >= 2:
            before, after = _delta(*path[-2:]), _delta(path[-1], point)
            if _dot(before, after) > 0 and abs(_cross(before, after)) <= .000005 * math.hypot(*before) * math.hypot(*after):
                path.pop()
        path.append(point)
    return tuple(path)


def _axis_error(a, b, angles):
    dx, dy = _delta(a, b)
    direction = math.degrees(math.atan2(-dy, dx))
    return min(abs((direction - angle + 22.5) % 45 - 22.5) for angle in angles)


def _paths(candidates, angles):
    valid = {}
    for points in candidates:
        path = _simplify(points)
        if path in valid or len(path) < 2:
            continue
        edges = list(zip(path, path[1:]))
        if all(_axis_error(a, b, angles) <= _ANGLE_TOLERANCE for a, b in edges):
            valid[path] = sum(math.dist(a, b) for a, b in edges)
    return sorted(valid, key=lambda p: (valid[p], len(p), p))


def _find_path(obstacles, start, end, angles, layer, net, dimensions, deadline):
    direct = [(start, end), *(p for angle in angles for p in _octiles(start, end, angle))]
    if len(angles) == 2:
        direct.extend(_mixed_bends(start, end, angles))
        direct.extend(_mixed_bends(start, end, angles[::-1]))
    for candidates in (direct, (p for angle in angles for p in _detours(start, end, angle))):
        for path in _paths(candidates, angles):
            if time.monotonic() >= deadline:
                return None
            if all(obstacles.segment(first, last, layer, net, dimensions) for first, last in zip(path, path[1:])):
                return path
    return None


def _connected(board, a, b):
    ending = b.m_Uuid.AsString()
    connectivity = board.GetConnectivity()
    try:
        items = connectivity.GetConnectedItems(a)
    except TypeError:
        # Older bindings do not expose the initializer_list required by GetConnectedItems.
        return _connected_through_tracks(board, connectivity, a, ending)
    return any(item.m_Uuid.AsString() == ending for item in items)


def _connected_through_tracks(board, connectivity, start, ending):
    net = start.GetNetCode()
    if any(not zone.GetIsRuleArea() and zone.GetNetCode() == net for zone in board.Zones()):
        raise ValueError(f"Native connectivity for {start.GetNetname()!r} with a copper zone requires KiCad 10.")
    pending = [start]
    seen = set()
    while pending:
        item = pending.pop()
        identifier = item.m_Uuid.AsString()
        if identifier in seen or item.GetNetCode() != net:
            continue
        if identifier == ending:
            return True
        seen.add(identifier)
        pending.extend(connectivity.GetConnectedPads(item))
        pending.extend(connectivity.GetConnectedTracks(item))
    return False


def _rebuild(board):
    if not board.BuildConnectivity():
        raise RuntimeError("KiCad could not rebuild native connectivity")


def _read_connections(board, requests):
    _rebuild(board)
    return [_connected(board, start, end) for _, start, end, *_ in requests]


def route_frames(source, out, *, plan, brief, kicad_cli, timeout, drc_timeout, edge_clearance, max_span):
    original = project_hashes(source)
    starting = copy_project(source, out / "project")
    board = load_board(starting)
    if board.GetCopperLayerCount() != 2:
        raise ValueError("Local-frame routes require a two-layer PCB")
    requests = _resolve(board, plan)
    critical = brief.get("critical") if brief is not None else None
    quality = brief.get("routing_quality") if brief is not None else None
    mechanical_ok = _mechanical(board, brief, out / "mechanical-baseline.json")

    def verify_stage(path, name):
        return verify(path, kicad_cli=kicad_cli, output_dir=out / name,
                      timeout=drc_timeout, critical_checks=critical, routing_quality=quality)

    baseline = verify_stage(starting, "baseline")
    rows = []
    additions = set()
    report = {"baseline": baseline, "links": rows, "preserved_copper": len(list(board.GetTracks())),
              "axis_tolerance_deg": _ANGLE_TOLERANCE, "edge_clearance_mm": edge_clearance}
    accepted = {"board": str(starting), "verification": baseline}
    original_connections = _read_connections(board, requests)
    accepted_connections = original_connections
    native_ok = not baseline["violations"] and not baseline["parity"] and mechanical_ok
    if native_ok:
        old_counts = Counter(net for net, _, _ in _opens(baseline, _items(board)))
        work = copy_project(starting, out / "trial")
        candidate = load_board(work)
        resolved = _resolve(candidate, plan)
        protected = out / "protected.kicad_pcb"
        save_board(protected, candidate)
        digest = _protected_digest(protected)
        protected.unlink()
        rules = Rules(work, candidate)
        obstacles = Obstacles(candidate, rules, pcb.FromMM(edge_clearance))
        _rebuild(candidate)
        deadline = time.monotonic() + timeout
        for (request, start, end, net, layer, angles), originally_connected in zip(resolved, original_connections):
            ids = [pad.m_Uuid.AsString() for pad in (start, end)]
            record = {**request, "native_pad_uuids": ids, "net": net, "frame_angles_deg": angles,
                      "pad_centers_mm": [point_mm(item.GetPosition()) for item in (start, end)]}
            rows.append(record)
            if _connected(candidate, start, end):
                record["status"] = "already_connected" if originally_connected else "connected_by_plan"
                continue
            ends = tuple(start.GetPosition()), tuple(end.GetPosition())
            span = math.dist(*ends) / MM
            if span > max_span:
                record.update(status="blocked", reason="span_limit", direct_span_mm=span, max_span_mm=max_span)
                continue
            dimensions = rules.dimensions(net)
            path = _find_path(obstacles, *ends, angles, layer, net, dimensions, deadline)
            if not path:
                record.update(status="blocked", reason="search_budget" if time.monotonic() >= deadline else "no_clear_path")
                continue
            ids = _install(candidate, obstacles, net, [(*point, layer) for point in path], dimensions)
            additions.update(ids)
            _rebuild(candidate)
            record.update(status="proposed", copper_uuids=ids, path_mm=[[x / MM, y / MM] for x, y in path])
        if additions:
            companions = {name: sha for name, sha in original.items() if name != source.name}
            saved = _save_candidate(work, candidate, digest, companions, additions)
            native = verify_stage(work, "check")
            fresh_counts = Counter(net for net, _, _ in _opens(native, _items(saved)))
            checked_nets = {row["net"] for row in rows if row["status"] == "proposed"}
            monotonic = all(count <= old_counts[net] for net, count in fresh_counts.items())
            unaffected = all(fresh_counts[net] == count for net, count in old_counts.items() if net not in checked_nets)
            stable = _mechanical(saved, brief, out / "mechanical.json") and not (
                _passing_critical(baseline) - _passing_critical(native)
            )
            quality_regressed = _passing_routing_quality(baseline) - _passing_routing_quality(native)
            physical = _read_connections(saved, _resolve(saved, plan))
            checked = all(connected for row, connected in zip(rows, physical) if row["status"] != "blocked")
            report["candidate"] = {"board": str(work), "verification": native,
                                   "opens_preserved_outside_plan": unaffected, "requested_connectivity": physical}
            if quality is not None:
                report["candidate"]["regressed_routing_quality"] = sorted(quality_regressed)
            if (not native["violations"] and not native["parity"] and monotonic and unaffected and stable and checked
                    and not quality_regressed):
                accepted = {"board": str(work), "verification": native}
                accepted_connections = physical
                report["protected_geometry_sha256"] = digest
                for row, is_connected in zip(rows, physical):
                    if row["status"] == "proposed":
                        row["status"] = "routed"
                    elif row["status"] == "blocked" and is_connected:
                        row.pop("reason")
                        row["status"] = "connected_by_plan"
            else:
                for row in rows:
                    if row["status"] in ("proposed", "connected_by_plan"):
                        row.update(status="rejected", reason="native_admission")
    else:
        for request, *_ in requests:
            rows.append({**request, "status": "blocked", "reason": "baseline_admission"})
    check_project(source, original, include_board=True)
    for row, is_connected in zip(rows, accepted_connections):
        row["connected_on_output"] = is_connected
    complete = all(row["status"] in ("routed", "already_connected", "connected_by_plan") for row in rows)
    if accepted["verification"].get("routing_quality", {}).get("status") == "incomplete":
        complete = False
    counts = dict(Counter(row["status"] for row in rows))
    receipt = out / "route-frames.json"
    write_json(receipt, {**report, "accepted": accepted, "counts": counts})
    return {**accepted, "status": "complete" if complete else "incomplete", "link_counts": counts,
            "frame_routes": str(receipt), "remaining_opens": accepted["verification"]["unconnected"]}
