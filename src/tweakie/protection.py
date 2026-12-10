"""Check declared connector-to-protection routes on native copper."""

from .critical import _named, _number, _pad, _pad_nodes, _require_name, _shortest, _track_graph


_PROTECTION = {"name", "port", "channels", "returns"}
_CHANNEL = {"name", "inputs", "after", "bridges"}
_RETURN = {"pad", "net", "plane", "max_length_mm", "min_width_mm"}


def _named_path(paths, name):
    if not isinstance(name, str) or name not in paths:
        raise ValueError(f"Unknown protection path: {name!r}")
    return paths[name]


def _part(fp):
    for field in fp.GetFields():
        if field.GetName().lower() == "mpn" and field.GetText().strip():
            return field.GetText()
    return fp.GetValue()


def _check_bridge(before, after, spec, footprints):
    valid = isinstance(spec, dict) and spec.keys() == {"reference", "part"}
    if not valid:
        raise ValueError("A protection bridge needs reference and exact part")
    ref = _require_name(spec["reference"], "Protection bridge reference")
    expected = _require_name(spec["part"], "Protection bridge part")
    items = footprints.get(ref, ())
    part = _part(items[0]) if len(items) == 1 else None
    distinct_pads = before["end"][0] == after["start"][0] == ref and before["end"] != after["start"]
    sections = before["net"] != after["net"]
    findings = []
    if part != expected:
        findings.append("Saved footprint part differs from the declared bridge")
    if not distinct_pads:
        findings.append("Paths do not meet at distinct pads of the declared bridge")
    if not sections:
        findings.append("Both sides use the same PCB net, so copper can bypass this bridge")
    return {"reference": ref, "part": part, "expected_part": expected,
            "input_pad": before["end"], "output_pad": after["start"], "findings": findings}


def _ground_drop(board, spec, footprints, nets, pcb):
    if not isinstance(spec, dict) or spec.keys() != _RETURN:
        raise ValueError("Protection return needs pad, net, plane, max_length_mm and min_width_mm")
    net = _require_name(spec["net"], "Protection return net")
    pad = _pad(spec["pad"], footprints, net)
    layer_name = _require_name(spec["plane"], "Protection return plane")
    layer = board.GetLayerID(layer_name)
    copper = list(board.GetEnabledLayers().CuStack())
    pad_layers = [candidate for candidate in copper if pad.IsOnLayer(candidate)]
    if layer not in copper or len(pad_layers) != 1 or layer == pad_layers[0]:
        raise ValueError("Protection return needs a surface pad and a separate enabled copper layer")
    maximum = _number(spec["max_length_mm"], "Protection return maximum length", .001)
    minimum_width = _number(spec["min_width_mm"], "Protection return minimum width", .001)
    polygons = [zone.GetFilledPolysList(layer) for zone in board.Zones()
                if zone.GetNetname() == net and zone.HasFilledPolysForLayer(layer) and not zone.GetIsRuleArea()]
    pad_layer = pad_layers[0]
    vias = {(*track.GetPosition(), pad_layer): track for track in nets[net]
            if isinstance(track, pcb.PCB_VIA) and track.IsOnLayer(layer) and track.IsOnLayer(pad_layer)}
    tracks = {track.m_Uuid.AsString(): track for track in nets[net]
              if track.GetClass() in {"PCB_TRACK", "PCB_ARC"} and track.GetLayer() == pad_layer}
    filled = {node for node, via in vias.items() if any(poly.Contains(via.GetPosition()) for poly in polygons)}
    in_pad = {node for node in vias if pad.HitTest(pcb.VECTOR2I(*node[:2]))}

    def trace(traces, targets):
        graph = _track_graph([*traces, *vias.values()], pcb, [pad_layer])
        return _shortest(graph, _pad_nodes(pad, graph, pcb), targets - in_pad)

    found = trace((track for track in tracks.values() if track.GetWidth() / 1e6 >= minimum_width), filled)
    if found is None:
        found = trace(tracks.values(), set(vias))
    best = None
    findings = []
    if found is None:
        if in_pad:
            endpoint = min(in_pad, key=lambda node: (node not in filled, node))
            best = {"via_uuid": vias[endpoint].m_Uuid.AsString(), "via_mm": [value / 1e6 for value in endpoint[:2]],
                    "filled_plane": endpoint in filled, "via_in_pad": True}
            findings.append("A return via is inside the pad, so no separate return-trace width was measured")
        else:
            findings.append("No pad-connected track path reached a via on the declared return plane")
    else:
        length, edges = found
        endpoint = edges[-1][1]
        ids = sorted({uid for _, _, _, uid in edges})
        width = min(tracks[uid].GetWidth() / 1e6 for uid in ids)
        via = vias[endpoint]
        best = {"via_uuid": via.m_Uuid.AsString(), "track_uuids": ids,
                "via_mm": [value / 1e6 for value in endpoint[:2]], "min_track_width_mm": width,
                "length_mm": length, "filled_plane": endpoint in filled}
        if endpoint not in filled:
            findings.append("No saved fill of the declared net covers the return via")
        if length > maximum or width < minimum_width:
            findings.append("Return trace misses the declared length or width limit")
    return {**spec, "witness": best, "findings": findings}


def measure_protection(board, requirements, paths, footprints, nets, pcb):
    result = []
    for spec in _named(requirements, _PROTECTION, _PROTECTION | {"auxiliary_paths"}, "protection blocks"):
        port = _require_name(spec["port"], "Protection port reference")
        channels = _named(spec["channels"], _CHANNEL, _CHANNEL, "protection channels")
        if not channels or not isinstance(spec["returns"], list) or not spec["returns"]:
            raise ValueError("A protection block needs channels and return pad requirements")
        returns = [_ground_drop(board, item, footprints, nets, pcb) for item in spec["returns"]]
        return_refs = {item["pad"][0] for item in returns}
        checked_channels, orientation_names, port_pads = [], None, set()
        for channel in channels:
            inputs = channel["inputs"]
            after = channel["after"]
            bridges = channel["bridges"]
            if (not isinstance(inputs, dict) or not inputs or not isinstance(after, list) or not after
                    or not isinstance(bridges, list) or len(bridges) != len(after)):
                raise ValueError("A protection channel needs input paths by orientation and one bridge per downstream path")
            orientation_names = set(inputs) if orientation_names is None else orientation_names
            if orientation_names != set(inputs):
                raise ValueError("All protection channels must cover the same declared orientations")
            downstream = [_named_path(paths, name) for name in after]
            checked_inputs = {}
            for orientation, name in inputs.items():
                _require_name(orientation, "Protection port orientation")
                first = _named_path(paths, name)
                entry = tuple(first["start"])
                if entry[0] != port or entry in port_pads:
                    raise ValueError(f"Protection {orientation} requires a distinct entry pad on {port}: {entry}")
                port_pads.add(entry)
                chain = [first, *downstream]
                joined = [_check_bridge(left, right, bridge, footprints)
                          for left, right, bridge in zip(chain, chain[1:], bridges)]
                if joined[0]["reference"] not in return_refs:
                    raise ValueError(f"Protection clamp {joined[0]['reference']} has no declared return pad")
                missing = [part["name"] for part in chain if part["status"] != "complete"]
                findings = [finding for bridge in joined for finding in bridge["findings"]]
                checked_inputs[orientation] = {
                    "entry_pad": first["start"], "paths": [part["name"] for part in chain],
                    "bridges": joined, "failed_paths": missing, "findings": findings,
                    "status": "incomplete" if findings or missing else "complete",
                }
            checked_channels.append({"name": channel["name"], "orientations": checked_inputs})
        names = spec.get("auxiliary_paths", [])
        if not isinstance(names, list):
            raise ValueError("Protection auxiliary_paths must be a list of path names")
        auxiliary = [_named_path(paths, name) for name in names]
        if any(path["start"][0] != port or path["end"][0] not in return_refs for path in auxiliary):
            raise ValueError("Protection auxiliary paths must terminate on a device with a declared return")
        passed = (all(item["status"] == "complete" for channel in checked_channels
                      for item in channel["orientations"].values())
                  and all(not item["findings"] for item in returns)
                  and all(path["status"] == "complete" for path in auxiliary))
        result.append({"name": spec["name"], "port": port, "channels": checked_channels, "returns": returns,
                       "auxiliary_paths": {path["name"]: path["status"] for path in auxiliary},
                       "status": "complete" if passed else "incomplete", "system_esd": "unmeasured"})
    return result
