"""Read embedded footprint geometry and resolve its native library reference."""

from difflib import get_close_matches

from .mechanical import point_mm, rings
from .population import _footprint_tables, _lib_path
from .project import sha256


def _embedded_geometry(footprint, pcb):
    normalized = pcb.FOOTPRINT(footprint)
    if normalized.IsFlipped():
        normalized.Flip(normalized.GetPosition(), getattr(pcb, "FLIP_DIRECTION_TOP_BOTTOM", False))
    normalized.SetOrientationDegrees(0)
    normalized.SetPosition(pcb.VECTOR2I())
    nets = [pad.GetNetname() for pad in normalized.Pads()]
    parent = pcb.BOARD()
    parent.Add(normalized)
    normalized.BuildCourtyardCaches()
    courtyards = {}
    for layer in (pcb.F_CrtYd, pcb.B_CrtYd):
        body = normalized.GetCourtyard(layer)
        if body.OutlineCount():
            courtyards[pcb.LayerName(layer)] = [
                [point_mm(ring.CPoint(i)) for i in range(ring.PointCount())] for ring in rings(body)
            ]
    pads = [{
        "number": pad.GetNumber(), "net": net,
        "position_mm": point_mm(pad.GetPosition()), "size_mm": point_mm(pad.GetSize()),
        "drill_mm": point_mm(pad.GetDrillSize()), "offset_mm": point_mm(pad.GetOffset()),
        "orientation_deg": pad.GetOrientationDegrees(), "shape": pad.GetShape(),
        "attribute": pad.GetAttribute(),
    } for pad, net in zip(normalized.Pads(), nets)]
    pads.sort(key=lambda item: (item["number"], item["position_mm"], item["net"]))
    return {"courtyards_mm": courtyards, "pads": pads}


def inspect_footprint(board, directory, reference, kicad_cli, pcb):
    matches = [footprint for footprint in board.GetFootprints() if footprint.GetReference() == reference]
    if len(matches) != 1:
        raise ValueError(f"Expected one native footprint for {reference}, found {len(matches)}")
    footprint = matches[0]
    embedded = _embedded_geometry(footprint, pcb)
    library_id = footprint.GetFPIDAsString()
    lib = {"id": library_id, "status": "unresolved", "nearby_ids": []}
    if kicad_cli is None:
        lib["detail"] = "Supply the matching kicad-cli path to resolve the library tables."
    else:
        tables, variables, searched = _footprint_tables(directory, kicad_cli, pcb)
        lib["tables_searched"] = [str(path) for path in searched]
        alias, _, name = library_id.partition(":")
        if alias not in tables:
            lib["detail"] = f"Library alias {alias!r} is absent from the searched tables."
        elif not name or "/" in name or "\\" in name:
            lib["detail"] = "The embedded footprint lacks a local native library item name."
        else:
            row, table = tables[alias]
            try:
                folder = _lib_path(alias, row, table, variables)
                lib["library_directory"] = str(folder)
                expected = folder / f"{name}.kicad_mod"
                lib["expected_file"] = str(expected)
                lib["nearby_ids"] = [f"{alias}:{stem}" for stem in get_close_matches(
                    name, sorted(path.stem for path in folder.glob("*.kicad_mod")), n=5)]
                candidate = pcb.FootprintLoad(str(folder), name) if expected.is_file() else None
                if candidate is None:
                    lib["detail"] = f"The assigned footprint could not be loaded from {expected}."
                else:
                    lib.update(status="resolved", sha256=sha256(expected), geometry=_embedded_geometry(candidate, pcb))
            except (OSError, RuntimeError, ValueError) as error:
                lib["detail"] = str(error)
    return {
        "reference": reference, "library": lib, "embedded": embedded,
        "pose": [*point_mm(footprint.GetPosition()), footprint.GetOrientationDegrees(), footprint.GetLayerName()],
        "status": "complete" if lib["status"] == "resolved" and embedded["courtyards_mm"] else "incomplete",
    }
