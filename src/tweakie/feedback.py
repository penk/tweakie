"""Translate native DRC open-connection witnesses into placement feedback."""

import json
from collections import Counter

from .project import write_json


def routing_feedback(board, verification, mechanical_path, output_path):
    from .placement import pose

    drc_path = verification["drc"]
    with open(drc_path, encoding="utf-8") as stream:
        drc = json.load(stream)
    with open(mechanical_path, encoding="utf-8") as stream:
        placements = json.load(stream)["footprints"]

    identities = {}
    for footprint in board.GetFootprints():
        ref = footprint.GetReference()
        placement = placements.get(ref, {})
        mobility = "unknown"
        if footprint.IsLocked() or placement.get("protected"):
            mobility = "fixed"
        elif placement.get("search_domain"):
            mobility = "movable"
        footprint_pose = pose(footprint)
        for pad in footprint.Pads():
            identities[pad.m_Uuid.AsString()] = {
                "kind": "pad", "reference": ref, "pad": pad.GetNumber(),
                "net": pad.GetNetname(), "footprint_pose": footprint_pose,
                "placement_role": placement.get("role"), "mobility": mobility,
            }
    for feature in list(board.GetTracks()) + list(board.Zones()):
        identities[feature.m_Uuid.AsString()] = {
            "kind": feature.GetClass(), "net": feature.GetNetname(),
        }

    nets = Counter()
    references = Counter()
    witnesses = []
    unresolved = 0
    for finding in drc["unconnected_items"]:
        items = []
        for item in finding.get("items", []):
            uuid = item.get("uuid")
            endpoint = identities.get(uuid, {})
            items.append({
                "uuid": uuid, "description": item.get("description"),
                "position_mm": item.get("pos"), **endpoint,
            })
        named = {item["net"] for item in items if item.get("net")}
        if len(named) == 1:
            net = named.pop()
            nets[net] += 1
        else:
            net = None
            unresolved += 1
        references.update({item["reference"] for item in items if item.get("reference")})
        witnesses.append({"net": net, "items": items})

    summary = {
        "report": str(output_path),
        "drc": drc_path,
        "unconnected": verification["unconnected"],
        "remaining_nets": dict(nets.most_common()),
        "implicated_references": dict(references.most_common()),
        "unresolved_net_count": unresolved,
    }
    write_json(output_path, {**summary, "witnesses": witnesses})
    return {**summary, "examples": witnesses[:5]}
