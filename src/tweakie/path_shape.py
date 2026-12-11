"""Describe the shape of an opted-in named copper centerline."""

import heapq
import math


_MM = 1_000_000
_SHAPE_KEYS = {"angle_tolerance_deg", "short_counterturn_leg_mm", "frames"}
_LENGTH_ROUNDOFF_MM = 1e-9


def _nonnegative(value, label):
    try:
        valid = type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{label} must be a nonnegative finite number")
    return value


def path_shape_options(spec, footprints):
    """Resolve report-only shape options and native footprint angles."""
    if not isinstance(spec, dict) or spec.keys() - _SHAPE_KEYS:
        raise ValueError("Critical path shape must be an object with optional angle tolerance, short leg and frames")
    tolerance = _nonnegative(spec.get("angle_tolerance_deg", 2), "shape.angle_tolerance_deg")
    short_leg = _nonnegative(spec.get("short_counterturn_leg_mm", 1), "shape.short_counterturn_leg_mm")
    if tolerance >= 22.5:
        raise ValueError("shape.angle_tolerance_deg must be less than 22.5")
    frames = spec.get("frames", [])
    if not isinstance(frames, list) or "frames" in spec and not frames:
        raise ValueError("shape.frames must contain at least one frame when present")
    resolved = []
    for frame in frames:
        if isinstance(frame, dict) and frame.keys() == {"reference"} and isinstance(frame["reference"], str):
            reference = frame["reference"]
            parts = footprints.get(reference, ())
            if len(parts) != 1:
                raise ValueError(f"shape frame {reference!r} must identify exactly one native footprint")
            resolved.append({"reference": reference, "angle_deg": parts[0].GetOrientationDegrees() % 360})
        elif isinstance(frame, dict) and frame.keys() == {"angle_deg"}:
            angle = frame["angle_deg"]
            if type(angle) not in (int, float) or not -360 <= angle <= 360:
                raise ValueError("shape frame angle_deg must be a number from -360 to 360")
            resolved.append({"angle_deg": angle % 360})
        else:
            raise ValueError("A shape frame requires one footprint reference or angle_deg")
    return {"angle_tolerance_deg": tolerance, "short_counterturn_leg_mm": short_leg, "frames": resolved}


def _equal_length(first, last):
    return math.isclose(first, last, rel_tol=0, abs_tol=_LENGTH_ROUNDOFF_MM)


def path_shape_ambiguous(graph, sources, targets, length, edges, tracks):
    """Check for geometrically distinct walks tied on length and via steps."""
    via_steps = sum(kind == "via" for _, _, kind, _ in edges)
    remaining = [(0., 0, node) for node in sources]
    heapq.heapify(remaining)
    best = {node: (0., 0) for node in sources}
    ways = dict.fromkeys(sources, 1)
    target_ways = 0
    arc_midpoints = {item.m_Uuid.AsString(): tuple(item.GetMid())
                     for item in tracks if item.GetClass() == "PCB_ARC"}
    while remaining:
        distance, vias, node = heapq.heappop(remaining)
        if best[node] != (distance, vias):
            continue
        if distance > length + _LENGTH_ROUNDOFF_MM:
            break
        if node in targets and vias == via_steps and _equal_length(distance, length):
            target_ways += ways[node]
            if target_ways > 1:
                return True
            continue
        seen = set()
        for last, step, kind, uid in graph[node]:
            # Overlapping duplicate serialized tracks and coincident vias
            # describe the same walk in this centerline graph.
            identity = (last, kind, arc_midpoints.get(uid))
            if identity in seen:
                continue
            seen.add(identity)
            new_length, new_vias = distance + step, vias + (kind == "via")
            old_length, old_vias = best.get(last, (math.inf, math.inf))
            if _equal_length(new_length, old_length) and new_vias == old_vias:
                ways[last] = min(2, ways[last] + ways[node])
            elif (new_vias < old_vias if _equal_length(new_length, old_length) else new_length < old_length):
                best[last] = new_length, new_vias
                ways[last] = ways[node]
                heapq.heappush(remaining, (new_length, new_vias, last))
    return False


def unmeasured_path_shape(options, reason):
    result = {"status": "unmeasured", "findings": [reason], **options}
    if options["frames"]:
        result["frame_alignment"] = {"status": "unmeasured", "applicable_mm": None,
                                     "aligned_mm": None, "aligned_percent": None}
    return result


def _signed_turn(before, after):
    return (after - before + 180) % 360 - 180


def measure_path_shape(board, options, edges, by_id):
    """Measure straight legs and turns on an ordered, native centerline."""
    tolerance = options["angle_tolerance_deg"]
    straight_mm = aligned_mm = arc_mm = 0.
    arc_count = via_transitions = 0
    spans = [[]]
    for first, last, kind, uid in edges:
        if kind == "via":
            via_transitions += 1
            spans.append([])
            continue
        if kind == "arc":
            arc_count += 1
            arc_mm += by_id[uid].GetLength() / _MM
            spans.append([])
            continue
        dx, dy = last[0] - first[0], last[1] - first[1]
        length = math.hypot(dx, dy) / _MM
        if not length:
            continue
        angle = math.degrees(math.atan2(-dy, dx))
        straight_mm += length
        if any(abs((angle - frame["angle_deg"] + 22.5) % 45 - 22.5) <= tolerance
               for frame in options["frames"]):
            aligned_mm += length
        legs = spans[-1]
        if legs and abs(_signed_turn(legs[-1]["angle_deg"], angle)) <= tolerance:
            legs[-1]["length_mm"] += length
        else:
            legs.append({"angle_deg": angle, "length_mm": length,
                         "at_mm": [first[0] / _MM, first[1] / _MM],
                         "layer": board.GetLayerName(first[2])})

    bends = []
    counterturns = []
    for legs in spans:
        turns = []
        for before, after in zip(legs, legs[1:]):
            angle = _signed_turn(before["angle_deg"], after["angle_deg"])
            direction = "reversal" if abs(angle) >= 180 - tolerance else "left" if angle > 0 else "right"
            turns.append({"at_mm": after["at_mm"], "layer": after["layer"], "turn_deg": angle,
                          "direction": direction, "incoming_leg_mm": before["length_mm"],
                          "outgoing_leg_mm": after["length_mm"]})
        bends.extend(turns)
        for before, after in zip(turns, turns[1:]):
            if {before["direction"], after["direction"]} == {"left", "right"}:
                counterturns.append({"first_at_mm": before["at_mm"], "second_at_mm": after["at_mm"],
                                     "layer": before["layer"], "intervening_leg_mm": before["outgoing_leg_mm"]})
    shorts = [item for item in counterturns
              if item["intervening_leg_mm"] < options["short_counterturn_leg_mm"]]
    leg_lengths = [leg["length_mm"] for span in spans for leg in span]
    result = {**options, "status": "measured" if straight_mm else "unmeasured",
              "findings": [] if straight_mm else ["The path contains no measurable straight centerline"],
              "straight_mm": straight_mm, "arc_mm": arc_mm, "arc_count": arc_count,
              "via_transitions": via_transitions,
              "straight_leg_count": len(leg_lengths), "shortest_leg_mm": min(leg_lengths, default=None),
              "start_pad_leg_mm": spans[0][0]["length_mm"] if spans[0] else None,
              "end_pad_leg_mm": spans[-1][-1]["length_mm"] if spans[-1] else None,
              "bend_count": len(bends) if straight_mm else None, "bends": bends,
              "counterturn_count": len(counterturns) if straight_mm else None,
              "short_counterturn_count": len(shorts) if straight_mm else None, "short_counterturns": shorts}
    if options["frames"]:
        result["frame_alignment"] = {
            "status": "measured" if straight_mm else "unmeasured", "applicable_mm": straight_mm,
            "aligned_mm": aligned_mm, "aligned_percent": 100 * aligned_mm / straight_mm if straight_mm else None,
        }
    return result
