"""Measure specified pad-to-pad copper paths on a saved KiCad board."""

import heapq
import math
from collections import defaultdict

from .path_shape import measure_path_shape, path_shape_ambiguous, path_shape_options, unmeasured_path_shape


_PATH_KEYS = {"name", "net", "start", "end", "layers", "max_length_mm", "max_vias", "reference_plane", "shape"}
_PAIR_KEYS = {"name", "positive", "negative", "max_skew_mm"}
_REFERENCE_KEYS = {"net", "layer", "sample_mm"}
_MM = 1_000_000


def _named(items, required, allowed, label):
    if not isinstance(items, list):
        raise ValueError(f"Critical {label} must be a list")
    names = set()
    for item in items:
        if not isinstance(item, dict) or not required <= item.keys() <= allowed:
            raise ValueError(f"Invalid critical {label} fields")
        name = item["name"]
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError(f"Missing or duplicate critical {label} name: {name!r}")
        names.add(name)
    return items


def _number(value, label, low=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < low:
        raise ValueError(f"{label} must be a finite number at least {low}")
    return value


def _require_name(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def _pad(reference, footprints, net):
    if (not isinstance(reference, list) or len(reference) != 2
            or any(not isinstance(value, str) or not value for value in reference)):
        raise ValueError("A critical endpoint must be [reference, pad_number]")
    ref, number = reference
    found = [pad for fp in footprints.get(ref, ()) for pad in fp.Pads() if pad.GetNumber() == number]
    if len(found) != 1:
        raise ValueError(f"Critical endpoint {ref}.{number} needs exactly one native pad, found {len(found)}")
    pad = found[0]
    if pad.GetNetname() != net:
        raise ValueError(f"Critical endpoint {ref}.{number} is on {pad.GetNetname()!r}, expected {net!r}")
    return pad


def _between(point, start, end):
    x, y = point
    x1, y1 = start
    x2, y2 = end
    return (min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)
            and (x - x1) * (y2 - y1) == (y - y1) * (x2 - x1))


def _link(graph, first, last, length, kind, uid):
    graph[first].append((last, length, kind, uid))
    graph[last].append((first, length, kind, uid))


def _track_graph(tracks, pcb, copper):
    graph = defaultdict(list)
    junctions = defaultdict(set)
    for item in tracks:
        if item.GetClass() in {"PCB_TRACK", "PCB_ARC"}:
            junctions[item.GetLayer()].update((tuple(item.GetStart()), tuple(item.GetEnd())))
        elif isinstance(item, pcb.PCB_VIA):
            for layer in copper:
                if item.IsOnLayer(layer):
                    junctions[layer].add(tuple(item.GetPosition()))
        else:
            raise ValueError(f"Critical path inspection does not support native {item.GetClass()} geometry")
    for item in tracks:
        uid = item.m_Uuid.AsString()
        if isinstance(item, pcb.PCB_VIA):
            point = tuple(item.GetPosition())
            connected = [layer for layer in copper if item.IsOnLayer(layer)]
            for index, first in enumerate(connected):
                for last in connected[index + 1:]:
                    _link(graph, (*point, first), (*point, last), 0.0, "via", uid)
        else:
            layer = item.GetLayer()
            start, end = tuple(item.GetStart()), tuple(item.GetEnd())
            if item.GetClass() == "PCB_ARC":
                _link(graph, (*start, layer), (*end, layer), item.GetLength() / _MM, "arc", uid)
                continue
            points = sorted(point for point in junctions[layer] if _between(point, start, end))
            for first, last in zip(points, points[1:]):
                _link(graph, (*first, layer), (*last, layer), math.dist(first, last) / _MM, "track", uid)
    return graph


def _pad_nodes(pad, graph, pcb):
    return {node for node in graph if pad.IsOnLayer(node[2]) and pad.HitTest(pcb.VECTOR2I(*node[:2]))}


def _shortest(graph, source, target):
    if source & target:
        # Two pads touching the same endpoint have no measurable track path.
        return None
    queue = [(0.0, 0, node) for node in source]
    heapq.heapify(queue)
    previous = {node: (None, None, None) for node in source}
    score = {node: (0.0, 0) for node in source}
    while queue:
        distance, vias, node = heapq.heappop(queue)
        if node in target:
            edges = []
            while previous[node][0] is not None:
                first, kind, uid = previous[node]
                edges.append((first, node, kind, uid))
                node = first
            return distance, list(reversed(edges))
        if (distance, vias) != score[node]:
            continue
        for last, length, kind, uid in graph[node]:
            proposed = (distance + length, vias + (kind == "via"))
            if proposed < score.get(last, (math.inf, math.inf)):
                previous[last] = (node, kind, uid)
                score[last] = proposed
                heapq.heappush(queue, (*proposed, last))
    return None


def _arc_samples(arc, step):
    cx, cy = arc.GetCenter()
    angles = [math.atan2(y - cy, x - cx) for x, y in (arc.GetStart(), arc.GetMid(), arc.GetEnd())]
    begin, middle, end = angles
    sweep = (end - begin) % math.tau
    if (middle - begin) % math.tau > sweep:
        sweep -= math.tau
    count = max(1, math.ceil(arc.GetLength() / step))
    radius = arc.GetRadius()
    for index in range(count + 1):
        t = begin + sweep * index / count
        yield round(cx + radius * math.cos(t)), round(cy + radius * math.sin(t))


def _edge_samples(first, last, kind, uid, tracks, step):
    if kind == "arc":
        yield from _arc_samples(tracks[uid], step)
    elif kind == "track":
        count = max(1, math.ceil(math.dist(first[:2], last[:2]) / step))
        for index in range(count + 1):
            yield tuple(round(a + (b - a) * index / count) for a, b in zip(first[:2], last[:2]))


def _plane_projection(board, edges, tracks, spec, signal_net, pcb):
    if not isinstance(spec, dict) or not {"net", "layer"} <= spec.keys() <= _REFERENCE_KEYS:
        raise ValueError("Critical reference_plane needs a net, copper layer, and optional sample_mm")
    name = _require_name(spec["net"], "Reference-plane net")
    if name == signal_net:
        raise ValueError("Critical reference plane must use a separate return net")
    layer = board.GetLayerID(_require_name(spec["layer"], "Reference-plane layer"))
    step = _number(spec.get("sample_mm", 0.1), "Reference-plane sample_mm", 0.01) * _MM
    copper = list(board.GetEnabledLayers().CuStack())
    if layer not in copper:
        raise ValueError(f"Reference-plane layer is not enabled copper: {spec['layer']}")
    polygons = [zone.GetFilledPolysList(layer) for zone in board.Zones()
                if zone.GetNetname() == name and zone.HasFilledPolysForLayer(layer) and not zone.GetIsRuleArea()]
    sample_count = misses = 0
    examples = []
    adjacent = all(abs(copper.index(first[2]) - copper.index(layer)) == 1
                   for first, _, kind, _ in edges if kind != "via")
    transitions = any(kind == "via" for _, _, kind, _ in edges)
    for first, last, kind, uid in edges:
        for point in _edge_samples(first, last, kind, uid, tracks, step):
            sample_count += 1
            if not any(poly.Contains(pcb.VECTOR2I(*point)) for poly in polygons):
                misses += 1
                if len(examples) < 8:
                    examples.append([value / _MM for value in point])
    passed = adjacent and not transitions and sample_count > 0 and not misses
    return {"passed": passed, "net": name, "layer": spec["layer"], "sample_mm": step / _MM,
            "adjacent_to_signal": adjacent, "via_transitions": transitions, "samples": sample_count,
            "uncovered_samples": misses, "examples_mm": examples}


def _measure(board, spec, footprints, by_net, pcb):
    name = spec["name"]
    net = _require_name(spec["net"], "Critical path net")
    start, end = [_pad(spec[which], footprints, net) for which in ("start", "end")]
    if start.m_Uuid.AsString() == end.m_Uuid.AsString():
        raise ValueError(f"Critical path {name} has identical endpoints")
    copper = list(board.GetEnabledLayers().CuStack())
    limit = _number(spec["max_length_mm"], "max_length_mm") if "max_length_mm" in spec else None
    max_vias = spec.get("max_vias")
    if "max_vias" in spec and (type(max_vias) is not int or max_vias < 0):
        raise ValueError("max_vias must be a nonnegative integer")
    layers = spec.get("layers", [board.GetLayerName(layer) for layer in copper])
    if (not isinstance(layers, list) or not layers or any(not isinstance(layer, str) for layer in layers)
            or any(board.GetLayerID(layer) not in copper for layer in layers)):
        raise ValueError("layers must name enabled copper layers")
    measured = {"name": name, "net": net, "start": spec["start"], "end": spec["end"],
                "pad_distance_mm": math.dist(tuple(start.GetPosition()), tuple(end.GetPosition())) / _MM}
    tracks = by_net[net]
    shape = path_shape_options(spec["shape"], footprints) if "shape" in spec else None
    reason = "No continuous track-and-via centerline was measured between these pads"
    try:
        graph = _track_graph(tracks, pcb, copper)
        sources, targets = [_pad_nodes(pad, graph, pcb) for pad in (start, end)]
        found = _shortest(graph, sources, targets)
    except ValueError as exc:
        reason = str(exc)
        found = None
    if found is None:
        if shape is not None:
            measured["shape"] = unmeasured_path_shape(shape, reason)
        return {**measured, "status": "unmeasured", "findings": [reason]}
    length, edges = found
    checked_layers = {board.GetLayerName(node[2]) for first, last, _, _ in edges for node in (first, last)}
    via_ids = {uid for _, _, kind, uid in edges if kind == "via"}
    identifiers = {uid for _, _, kind, uid in edges if kind != "via"}
    by_id = {item.m_Uuid.AsString(): item for item in tracks if item.m_Uuid.AsString() in identifiers}
    widths = {item.GetWidth() / _MM for item in by_id.values()}
    findings = []
    if limit is not None and length > limit:
        findings.append(f"Path exceeds {limit:g} mm measured length")
    if max_vias is not None and len(via_ids) > max_vias:
        findings.append(f"Path exceeds {max_vias} vias")
    if checked_layers - set(layers):
        findings.append("Path uses copper layers outside the declared set")
    if "reference_plane" in spec:
        projection = _plane_projection(board, edges, by_id, spec["reference_plane"], net, pcb)
        if not projection["passed"]:
            findings.append("The measured path did not stay over the specified adjacent filled return plane")
        measured["reference_plane"] = projection
    if shape is not None:
        if path_shape_ambiguous(graph, sources, targets, length, edges, tracks):
            measured["shape"] = unmeasured_path_shape(
                shape, "Multiple saved centerlines tie on length and via steps between these pads")
        else:
            measured["shape"] = measure_path_shape(board, shape, edges, by_id)
    return {**measured, "status": "incomplete" if findings else "complete", "findings": findings,
            "planar_length_mm": length, "layers": sorted(checked_layers), "vias": len(via_ids),
            "track_widths_mm": sorted(widths), "track_uuids": sorted(identifiers)}


def measure(board, checks, pcb):
    if not isinstance(checks, dict) or "paths" not in checks or checks.keys() - {"paths", "pairs", "protection"}:
        raise ValueError("Critical checks require paths and may also include pairs and protection")
    paths = _named(checks["paths"], {"name", "net", "start", "end"}, _PATH_KEYS, "paths")
    if not paths:
        raise ValueError("Specify at least one critical path")
    pairs = _named(checks.get("pairs", []), _PAIR_KEYS, _PAIR_KEYS, "pairs")
    footprints, nets = defaultdict(list), defaultdict(list)
    for fp in board.GetFootprints():
        footprints[fp.GetReference()].append(fp)
    for track in board.GetTracks():
        nets[track.GetNetname()].append(track)
    measured = {item["name"]: _measure(board, item, footprints, nets, pcb) for item in paths}
    comparison = []
    for pair in pairs:
        pos = _require_name(pair["positive"], "Positive path")
        neg = _require_name(pair["negative"], "Negative path")
        if pos not in measured or neg not in measured or measured[pos]["net"] == measured[neg]["net"]:
            raise ValueError(f"Pair {pair['name']} must reference two paths with different nets")
        limit = _number(pair["max_skew_mm"], "max_skew_mm")
        lengths = [measured[ref].get("planar_length_mm") for ref in (pos, neg)]
        skew = abs(lengths[0] - lengths[1]) if None not in lengths else None
        status = "unmeasured" if skew is None else "complete" if skew <= limit else "incomplete"
        comparison.append({**pair, "skew_mm": skew, "status": status})
    from .protection import measure_protection

    protection = measure_protection(board, checks.get("protection", []), measured, footprints, nets, pcb)
    return {
        "status": ("complete" if all(item["status"] == "complete"
                                     for item in [*measured.values(), *comparison, *protection]) else "incomplete"),
        "paths": measured, "pairs": comparison,
        "protection": protection,
        "measurement": "Planar copper centerline between pad-connected trace points",
        "impedance": "unmeasured",
    }
