"""Install explicitly ordered, single-layer pad links along selected local axes."""

from collections import Counter, defaultdict
import itertools
import json
import math
from pathlib import Path
import time

import pcbnew as pcb

from ._router_board import _protected_digest, load_board, save_board
from .mechanical import MM, point_mm
from .profile_workflow import profile_passes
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
    return b.m_Uuid.AsString() in _connected_ids(board, a)


def _connected_ids(board, start):
    connectivity = board.GetConnectivity()
    try:
        items = connectivity.GetConnectedItems(start)
    except TypeError:
        # Older bindings do not expose the initializer_list required by GetConnectedItems.
        return _connected_through_tracks(board, connectivity, start)
    return {start.m_Uuid.AsString(), *(item.m_Uuid.AsString() for item in items)}


def _connected_through_tracks(board, connectivity, start):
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
        seen.add(identifier)
        pending.extend(connectivity.GetConnectedPads(item))
        pending.extend(connectivity.GetConnectedTracks(item))
    return seen


def _rebuild(board):
    if not board.BuildConnectivity():
        raise RuntimeError("KiCad could not rebuild native connectivity")


def _pad_groups(board):
    """Map named-net pads to their exact native, transitively connected groups."""
    _rebuild(board)
    pads = defaultdict(dict)
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            net = pad.GetNetname()
            if net and pad.GetAttribute() != pcb.PAD_ATTRIB_NPTH:
                pads[net][pad.m_Uuid.AsString()] = pad
    groups = {}
    for net, members in pads.items():
        remaining = set(members)
        by_pad = {}
        while remaining:
            first = min(remaining)
            group = members.keys() & _connected_ids(board, members[first])
            if not group <= remaining:
                raise RuntimeError(f"Inconsistent native pad connectivity on {net!r}")
            by_pad.update(dict.fromkeys(group, first))
            remaining.difference_update(group)
        groups[net] = by_pad
    return groups


def _group_changes(before, after):
    """Return pairs of pad UUIDs that were connected and are now separated."""
    for net in sorted(before):
        pieces = defaultdict(dict)
        for identifier, original in sorted(before[net].items()):
            pieces[original].setdefault(after[net][identifier], identifier)
        for subdivisions in pieces.values():
            first, *others = subdivisions.values()
            for other in others:
                yield {"net": net, "pad_uuids": [first, other]}


def _connections(groups, rows):
    return [
        groups[row["net"]][row["native_pad_uuids"][0]] == groups[row["net"]][row["native_pad_uuids"][1]]
        for row in rows
    ]


def _findings(verification):
    report = json.loads(Path(verification["drc"]).read_text(encoding="utf-8"))
    return report["violations"]


def _inheritable(item, plane_uuids):
    # An unconnected supply plane can have a pre-existing, precisely located
    # isolated island while unrelated signal links are being staged.
    return (item["type"] == "isolated_copper" and item["severity"] == "warning" and item["items"]
            and all(witness.get("uuid") in plane_uuids and witness.get("pos") for witness in item["items"]))


def _new_findings(violations, inherited):
    def key(item):
        return json.dumps(item, sort_keys=True)

    allowed = Counter(key(item) for item in inherited)
    result = []
    for item in violations:
        identity = key(item)
        if allowed[identity]:
            allowed[identity] -= 1
        else:
            result.append(item)
    return result


def _snapshot(board, verification):
    violations = _findings(verification)
    planes = {zone.m_Uuid.AsString() for zone in board.Zones()
              if not zone.GetIsRuleArea() and zone.GetNetCode() > 0}
    items = _items(board)
    return {
        "groups": _pad_groups(board),
        "opens": Counter(net for net, _, _ in _opens(verification, items)),
        "items": items,
        "critical": _passing_critical(verification),
        "quality": _passing_routing_quality(verification),
        "violations": violations,
        "plane_warnings": [item for item in violations if _inheritable(item, planes)],
    }


def _record_link(request):
    row, start, end, net, _, angles = request
    return {**row, "native_pad_uuids": [pad.m_Uuid.AsString() for pad in (start, end)],
            "net": net, "frame_angles_deg": angles,
            "pad_centers_mm": [point_mm(item.GetPosition()) for item in (start, end)]}


def _propose(board, requests, original, obstacles, rules, deadline, max_span):
    additions = set()
    rows = []
    for request in requests:
        row = _record_link(request)
        rows.append(row)
        _, start, end, net, layer, angles = request
        if _connected(board, start, end):
            row["status"] = "already_connected" if _connections(original, [row])[0] else "connected_by_plan"
            continue
        ends = tuple(start.GetPosition()), tuple(end.GetPosition())
        span = math.dist(*ends) / MM
        if span > max_span:
            row.update(status="blocked", reason="span_limit", direct_span_mm=span, max_span_mm=max_span)
            continue
        dimensions = rules.dimensions(net)
        path = (None if time.monotonic() >= deadline else
                _find_path(obstacles, *ends, angles, layer, net, dimensions, deadline))
        if path is None:
            row.update(status="blocked", reason="search_budget" if time.monotonic() >= deadline else "no_clear_path")
            continue
        ids = _install(board, obstacles, net, [(*point, layer) for point in path], dimensions)
        additions.update(ids)
        _rebuild(board)
        row.update(status="proposed", copper_uuids=ids, path_mm=[[x / MM, y / MM] for x, y in path])
    return rows, additions


def _batch_findings(before, after, native, rows, physical, mechanical_ok):
    nets = {row["net"] for row in rows if row["status"] == "proposed"}
    opens_before, opens_after = before["opens"], after["opens"]
    lost = list(_group_changes(before["groups"], after["groups"]))
    joins = [item for item in _group_changes(after["groups"], before["groups"]) if item["net"] not in nets]
    for finding in lost + joins:
        pads = [after["items"][identifier] for identifier in finding["pad_uuids"]]
        finding["pads"] = [{"reference": pad.GetParentFootprint().GetReference(), "pad": pad.GetNumber(),
                            "center_mm": point_mm(pad.GetPosition())} for pad in pads]
    return {
        "new_native_violations": _new_findings(after["violations"], before["plane_warnings"]),
        "native_parity": native["parity"],
        "failed_fab_profile": not profile_passes(native),
        "open_count_regressions": {net: [opens_before[net], opens_after[net]]
                                   for net in sorted(opens_after) if opens_after[net] > opens_before[net]},
        "outside_plan_open_changes": {net: [opens_before[net], opens_after[net]]
                                      for net in sorted(opens_before.keys() | opens_after.keys())
                                      if net not in nets and opens_before[net] != opens_after[net]},
        "lost_pad_connections": lost,
        "outside_plan_pad_joins": joins,
        "failed_mechanical_check": not mechanical_ok,
        "regressed_critical": sorted(before["critical"] - after["critical"]),
        "regressed_routing_quality": sorted(before["quality"] - after["quality"]),
        "disconnected_requested_pairs": [row["native_pad_uuids"] for row, connected in zip(rows, physical)
                                         if row["status"] != "blocked" and not connected],
    }


def route_frames(source, out, *, plan, brief, kicad_cli, timeout, drc_timeout, edge_clearance, max_span):
    original = project_hashes(source)
    starting = copy_project(source, out / "project")
    board = load_board(starting)
    if board.GetCopperLayerCount() != 2:
        raise ValueError("Local-frame routes require a two-layer PCB")
    rows = [_record_link(request) for request in _resolve(board, plan)]
    critical = brief.get("critical") if brief is not None else None
    quality = brief.get("routing_quality") if brief is not None else None
    companions = {name: sha for name, sha in original.items() if name != source.name}
    protected = out / "protected.kicad_pcb"
    save_board(protected, board)
    digest = _protected_digest(protected)
    protected.unlink()

    # Evaluate the input and each trial on fresh, saved fills. The original
    # project is read-only and fill is excluded from the protected digest.
    if any(not zone.GetIsRuleArea() and zone.GetNetCode() > 0 for zone in board.Zones()):
        board = _save_candidate(starting, board, digest, companions, ())
    mechanical_ok = _mechanical(board, brief, out / "mechanical-baseline.json")
    baseline = verify(starting, kicad_cli=kicad_cli, output_dir=out / "baseline", timeout=drc_timeout,
                      critical_checks=critical, routing_quality=quality)
    batches = []
    report = {"baseline": baseline, "links": rows, "preserved_copper": len(list(board.GetTracks())),
              "batches": batches, "axis_tolerance_deg": _ANGLE_TOLERANCE, "edge_clearance_mm": edge_clearance}
    accepted = {"board": str(starting), "verification": baseline}
    state = _snapshot(board, baseline)
    original_groups = state["groups"]
    report["inherited_plane_warnings"] = state["plane_warnings"]
    native_ok = (baseline["violations"] == len(state["plane_warnings"]) and not baseline["parity"]
                 and mechanical_ok and profile_passes(baseline))
    if native_ok:
        deadline = time.monotonic() + timeout
        pending = [(0, len(rows))]
        while pending:
            first, stop = pending.pop()
            if time.monotonic() >= deadline:
                for row in rows[first:stop]:
                    row.update(status="blocked", reason="search_budget")
                continue
            input_path = Path(accepted["board"])
            candidate = load_board(input_path)
            resolved = _resolve(candidate, plan)[first:stop]
            _rebuild(candidate)
            rules = Rules(input_path, candidate)
            obstacles = Obstacles(candidate, rules, pcb.FromMM(edge_clearance))
            proposed, additions = _propose(candidate, resolved, original_groups, obstacles, rules, deadline, max_span)
            if not additions:
                rows[first:stop] = proposed
                continue
            batch_id = len(batches) + 1
            batch_dir = out / "batches" / f"{batch_id:03d}"
            work = copy_project(input_path, batch_dir / "project")
            retained = digest if input_path == starting else _protected_digest(input_path)
            saved = _save_candidate(work, candidate, retained, companions, additions)
            batch = {"id": batch_id, "link_range": [first, stop], "input_board": str(input_path),
                     "board": str(work)}
            batches.append(batch)
            accepted_batch = False
            remaining = deadline - time.monotonic()
            if remaining > 0:
                try:
                    native = verify(work, kicad_cli=kicad_cli, output_dir=batch_dir / "check",
                                    timeout=min(drc_timeout, remaining), critical_checks=critical, routing_quality=quality)
                except RuntimeError as error:
                    if time.monotonic() < deadline or not any(
                        text in str(error) for text in ("verification timed out", "No time left")
                    ):
                        raise
                    batch["reason"] = "verification_budget"
                else:
                    newest = _snapshot(saved, native)
                    physical = _connections(newest["groups"], proposed)
                    mechanical = _mechanical(saved, brief, batch_dir / "mechanical.json")
                    findings = _batch_findings(state, newest, native, proposed, physical, mechanical)
                    batch.update(verification=native, findings=findings, requested_connectivity=physical,
                                 opens_preserved_outside_plan=not findings["outside_plan_open_changes"],
                                 regressed_routing_quality=findings["regressed_routing_quality"])
                    accepted_batch = not any(findings.values())
            else:
                batch["reason"] = "verification_budget"
            report.setdefault("candidate", batch)
            if accepted_batch:
                accepted = {"board": str(work), "verification": native}
                state = newest
                batch["status"] = "admitted"
                report["protected_geometry_sha256"] = digest
                for row in proposed:
                    if row["status"] == "proposed":
                        row.update(status="routed", batch=batch_id)
                rows[first:stop] = proposed
            elif stop - first > 1 and time.monotonic() < deadline:
                batch["status"] = "split"
                middle = first + (stop - first) // 2
                pending.extend(((middle, stop), (first, middle)))
            else:
                unverified = batch.get("reason") == "verification_budget"
                batch["status"] = "unverified" if unverified else "rejected"
                for row in proposed:
                    if row["status"] == "proposed":
                        row["attempted_copper_uuids"] = row.pop("copper_uuids")
                    if (row["status"] in ("proposed", "connected_by_plan")
                            and not _connections(state["groups"], [row])[0]):
                        row.update(status="blocked" if unverified else "rejected",
                                   reason=batch.get("reason", "native_admission"), batch=batch_id)
                rows[first:stop] = proposed
    else:
        for row in rows:
            row.update(status="blocked", reason="baseline_admission")
    check_project(source, original, include_board=True)
    for row, is_connected in zip(rows, _connections(state["groups"], rows)):
        row["connected_on_output"] = is_connected
        if native_ok and is_connected and row["status"] not in ("routed", "already_connected"):
            row.pop("reason", None)
            row["status"] = "already_connected" if _connections(original_groups, [row])[0] else "connected_by_plan"
    complete = all(row["status"] in ("routed", "already_connected", "connected_by_plan") for row in rows)
    if not profile_passes(accepted["verification"]) or accepted["verification"]["violations"] or (
        accepted["verification"].get("routing_quality", {}).get("status") == "incomplete"
    ):
        complete = False
    counts = dict(Counter(row["status"] for row in rows))
    receipt = out / "route-frames.json"
    write_json(receipt, {**report, "accepted": accepted, "counts": counts})
    return {**accepted, "status": "complete" if complete else "incomplete", "link_counts": counts,
            "frame_routes": str(receipt), "remaining_opens": accepted["verification"]["unconnected"]}
