"""Measure explicit routing quality limits from saved copper."""

from collections import defaultdict
import itertools
import math

from .critical import _MM, _between, _link, _named, _pad, _pad_nodes, _shortest, _track_graph


_BRANCH_KEYS = {"name", "net", "tap", "trunk_start", "trunk_end", "max_branch_length_mm"}
_ENDPOINT_KEYS = ("tap", "trunk_start", "trunk_end")


def validate(policy):
    if not isinstance(policy, dict) or not policy or policy.keys() - {"max_vias", "branches"}:
        raise ValueError("routing_quality requires max_vias, branches, or both")
    if "max_vias" in policy and (type(policy["max_vias"]) is not int or policy["max_vias"] < 0):
        raise ValueError("routing_quality.max_vias must be a nonnegative integer")
    if "branches" not in policy:
        return
    branches = _named(policy["branches"], _BRANCH_KEYS, _BRANCH_KEYS, "routing_quality branches")
    if not branches:
        raise ValueError("routing_quality.branches must contain at least one branch")
    for item in branches:
        name = item["name"]
        if not isinstance(item["net"], str) or not item["net"].strip():
            raise ValueError(f"{name}: routing_quality branch net must be a nonempty string")
        limit = item["max_branch_length_mm"]
        if (type(limit) not in (int, float) or limit < 0
                or type(limit) is float and not math.isfinite(limit)):
            raise ValueError(f"{name}: max_branch_length_mm must be a nonnegative finite number")
        for key in _ENDPOINT_KEYS:
            end = item[key]
            if not isinstance(end, list) or len(end) != 2 or any(
                not isinstance(text, str) or not text.strip() for text in end
            ):
                raise ValueError(f"{name}: {key} must be [reference, pad_number]")
        if len({tuple(item[key]) for key in _ENDPOINT_KEYS}) != 3:
            raise ValueError(f"{name}: tap and trunk ends must name three different pads")


def _component(graph, node, allowed=None):
    seen = {node}
    pending = [node]
    while pending:
        for other, *_ in graph[pending.pop()]:
            if other not in seen and (allowed is None or other in allowed):
                seen.add(other)
                pending.append(other)
    return seen


def _unique_edges(graph):
    # A short overlapping straight segment sometimes serializes twice at a tee.
    # It describes the same planar centerline, rather than a second route.
    result = {}
    for node, edges in graph.items():
        by_node = {}
        for edge in edges:
            neighbor = edge[0]
            if neighbor not in by_node or edge < by_node[neighbor]:
                by_node[neighbor] = edge
        result[node] = list(by_node.values())
    return result


def _unsplit_crossing(tracks, graph):
    def orientation(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    for first, last in itertools.combinations(tracks, 2):
        if first.GetLayer() != last.GetLayer():
            continue
        a, b = tuple(first.GetStart()), tuple(first.GetEnd())
        c, d = tuple(last.GetStart()), tuple(last.GetEnd())
        if (orientation(a, b, c) * orientation(a, b, d) < 0
                and orientation(c, d, a) * orientation(c, d, b) < 0
                and not any(node[2] == first.GetLayer() and _between(node[:2], a, b) and _between(node[:2], c, d)
                            for node in graph)):
            return True
    return False


def _pad_junctions(graph, pads, copper, pcb):
    for pad in pads:
        if pad.GetAttribute() != pcb.PAD_ATTRIB_PTH or not pad.HasHole():
            continue
        position = tuple(pad.GetPosition())
        first, last = [(*position, layer) for layer in copper]
        if first in graph and last in graph and all(pad.FlashLayer(layer) for layer in copper):
            _link(graph, first, last, 0.0, "plated_pad", pad.m_Uuid.AsString())


def _check_track_contacts(graph, geometry, tracks, component, pcb):
    shapes = defaultdict(list)
    by_id = {item.m_Uuid.AsString(): item for item in tracks}
    for node, edges in geometry.items():
        for last, _, kind, uid in edges:
            if node >= last or kind == "plated_pad":
                continue
            item = by_id[uid]
            if kind == "track":
                width = item.GetWidth()
                shape = pcb.SHAPE_SEGMENT(pcb.VECTOR2I(*node[:2]), pcb.VECTOR2I(*last[:2]), width)
                shapes[node[2]].append((shape, shape.BBox(), {node, last}, width / (2 * _MM), uid))
            elif kind == "via":
                for position in (node, last):
                    layer = position[2]
                    shape = item.GetEffectiveShape(layer)
                    if shape is None:
                        raise ValueError(f"Native via {uid} has no copper shape on {pcb.LayerName(layer)}")
                    box = shape.BBox()
                    shapes[layer].append((shape, box, {position}, box.GetWidth() / (2 * _MM), uid))
    for layer, items in shapes.items():
        planar = {node: [edge for edge in edges if edge[0][2] == layer]
                  for node, edges in graph.items() if node[2] == layer}
        for (first, box, near, radius, one), (last, bounds, far, other_radius, two) in itertools.combinations(items, 2):
            if (not (near | far) & component or near & far or not box.Intersects(bounds)
                    or not pcb.SHAPE.Collide(first, last, 0)):
                continue
            # Rounded ends can touch across a tiny segment within an otherwise explicit junction.
            close = _shortest(planar, near, far)
            if close is None or close[0] > radius + other_radius:
                raise ValueError(f"Same-net copper touches without a measured local centerline junction "
                                 f"on {pcb.LayerName(layer)} ({one}, {two})")


def _track_branch(board, spec, footprints, tracks, pcb):
    net = spec["net"]
    copper = list(board.GetEnabledLayers().CuStack())
    if len(copper) != 2:
        raise ValueError("Branch measurement currently requires two enabled copper layers")
    if any(zone.GetNetname() == net and not zone.GetIsRuleArea() for zone in board.Zones()):
        raise ValueError("Branch measurement does not support a copper zone assigned to this net")
    drawings = itertools.chain(board.GetDrawings(),
                              (item for group in footprints.values() for fp in group for item in fp.GraphicalItems()))
    if any(item.GetLayer() in copper and hasattr(item, "GetNetname") and item.GetNetname() == net
           for item in drawings):
        raise ValueError("Branch measurement does not support graphical copper assigned to this net")
    start, end, tap = [_pad(spec[key], footprints, net) for key in ("trunk_start", "trunk_end", "tap")]
    wires = [item for item in tracks if not isinstance(item, pcb.PCB_VIA)]
    if any(item.GetClass() != "PCB_TRACK" for item in wires):
        raise ValueError("Branch measurement needs straight native trace centerlines on the selected net")
    geometry = _track_graph(tracks, pcb, copper)
    if _unsplit_crossing(wires, geometry):
        raise ValueError("Intersecting same-layer traces need an explicit shared junction")
    pads = [pad for group in footprints.values() for fp in group for pad in fp.Pads() if pad.GetNetname() == net]
    _pad_junctions(geometry, pads, copper, pcb)
    graph = _unique_edges(geometry)
    sources, targets, taps = [_pad_nodes(pad, graph, pcb) for pad in (start, end, tap)]
    trunk = _shortest(graph, sources, targets)
    if trunk is None or not taps:
        raise ValueError("No continuous centerline reaches the declared trunk ends and tap")
    trunk_length, trunk_edges = trunk
    first = trunk_edges[0][0]
    component = _component(graph, first)
    if not (sources | targets | taps) <= component:
        raise ValueError("Pad-connected centerlines leave the declared trunk and tap on separate paths")
    if sum(len(graph[node]) for node in component) != 2 * (len(component) - 1):
        raise ValueError("The centerlines contain a loop, so the declared trunk or tap entry is ambiguous")
    _check_track_contacts(graph, geometry, tracks, component, pcb)
    for pad in pads:
        nodes = _pad_nodes(pad, graph, pcb)
        if nodes & component and len(nodes) > 1 and _component(graph, min(nodes), nodes) != nodes:
            raise ValueError("A pad joins multiple centerlines without a measured junction")
    trunk_nodes = {node for begin, finish, *_ in trunk_edges for node in (begin, finish)}
    contacts = taps & trunk_nodes
    if len(contacts) > 1:
        raise ValueError("The tap touches several positions on the selected trunk")
    if contacts:
        join, = contacts
        length, edges = 0.0, []
    else:
        branch = _shortest(graph, taps, trunk_nodes)
        if branch is None:
            raise ValueError("No continuous centerline was measured from the tap to the trunk")
        length, edges = branch
        join = edges[-1][1]
    return {
        "branch_length_mm": length, "trunk_length_mm": trunk_length,
        "join_mm": [join[0] / _MM, join[1] / _MM], "join_layer": board.GetLayerName(join[2]),
        "track_uuids": sorted({uuid for _, _, kind, uuid in edges if kind == "track"}),
        "via_uuids": sorted({uuid for _, _, kind, uuid in edges if kind == "via"}),
        "plated_pad_uuids": sorted({uuid for _, _, kind, uuid in edges if kind == "plated_pad"}),
    }


def measure(board, policy, pcb):
    validate(policy)
    report = {"status": "complete", "branches": {},
              "measurement": "Planar trace centerline from tap pad to first join on the named trunk"}
    if "max_vias" in policy:
        maximum = policy["max_vias"]
        total = sum(isinstance(item, pcb.PCB_VIA) for item in board.GetTracks())
        report["vias"] = {"status": "complete" if total <= maximum else "incomplete",
                          "total": total, "max_vias": maximum}
    if "branches" in policy:
        footprints, nets = defaultdict(list), defaultdict(list)
        for fp in board.GetFootprints():
            footprints[fp.GetReference()].append(fp)
        for track in board.GetTracks():
            nets[track.GetNetname()].append(track)
        for item in policy["branches"]:
            result = {**item}
            try:
                result.update(_track_branch(board, item, footprints, nets[item["net"]], pcb))
            except ValueError as exc:
                result.update(status="unmeasured", findings=[str(exc)])
            else:
                limit = item["max_branch_length_mm"]
                exceeds = result["branch_length_mm"] > limit
                result.update(status="incomplete" if exceeds else "complete",
                              vias=len(result["via_uuids"]),
                              findings=[f"Branch exceeds {limit:g} mm measured length"] if exceeds else [])
            report["branches"][item["name"]] = result
    statuses = [item["status"] for item in report["branches"].values()]
    statuses.append(report.get("vias", {}).get("status", "complete"))
    if any(status != "complete" for status in statuses):
        report["status"] = "incomplete"
    return report
