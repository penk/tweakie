"""Selectively remove native routed copper from a staged PCB."""

from pathlib import Path
from tempfile import TemporaryDirectory

from .profile_workflow import profile_passes
from .project import check_project, copy_project, project_hashes, write_json
from .verification import verify


def remove_copper(board, *, nets=(), uuids=(), require_match=True):
    """Preflight the exact selection before removing any tracks, arcs or vias."""
    names, requested = set(nets), set(uuids)
    if not names and not requested and require_match:
        raise ValueError("Select routed copper explicitly by --net or --uuid")
    unknown_nets = sorted(name for name in names if not name or board.FindNet(name) is None)
    if unknown_nets:
        raise ValueError(f"Unknown copper nets: {', '.join(unknown_nets)}")
    items = list(board.GetTracks())
    inventory = {item.m_Uuid.AsString(): item for item in items}
    if len(inventory) != len(items):
        raise ValueError("Routed copper has duplicate UUIDs")
    missing = requested - inventory.keys()
    if missing:
        raise ValueError(f"Unknown routed copper UUIDs: {', '.join(sorted(missing))}")
    selected = {uid: item for uid, item in inventory.items()
                if uid in requested or item.GetNetname() in names}
    if require_match and not selected:
        raise ValueError("The selection has no routed copper")
    locked = sorted(uid for uid, item in selected.items() if item.IsLocked())
    if locked:
        raise ValueError(f"Selection contains locked routed copper: {', '.join(locked)}")
    removed = {uid: {"net": item.GetNetname(), "kind": item.GetClass(), "layer": item.GetLayerName()}
               for uid, item in sorted(selected.items())}
    for item in selected.values():
        board.RemoveNative(item)
    return removed


def ripup(source, out, *, nets, uuids, brief, kicad_cli, timeout):
    from ._router_board import _protected_digest, _refill, load_board, save_board
    from .placement import inspect

    original = project_hashes(source)
    try:
        with TemporaryDirectory(prefix="ripup-", dir=out) as directory:
            scratch = Path(directory)
            work = copy_project(source, scratch / "candidate")
            check_project(work, original, include_board=True)
            board = load_board(work)
            canonical = scratch / "protected.kicad_pcb"
            save_board(canonical, board)
            removed = remove_copper(board, nets=nets, uuids=uuids)
            protected = _protected_digest(canonical, removed)
            if not board.BuildConnectivity():
                raise RuntimeError("KiCad could not rebuild connectivity after selective copper removal")
            _refill(board)
            save_board(work, board)
            if _protected_digest(work) != protected:
                raise RuntimeError("Selective copper removal changed protected PCB records")
            saved = load_board(work)
            retained = sorted(item.m_Uuid.AsString() for item in saved.GetTracks())
            if removed.keys() & set(retained):
                raise RuntimeError("The removed copper UUIDs are still present after saving")
            mechanical = inspect(saved, brief) if brief is not None else None
            check_project(work, {name: digest for name, digest in original.items() if name != source.name})
            published = copy_project(work, out / "project")
            check_project(published, project_hashes(work), include_board=True)
        summary = {
            "status": "unverified", "board": str(published), "ready_to_route": False,
            "affected_nets": sorted({item["net"] for item in removed.values()}),
            "removed_copper_count": len(removed), "retained_copper_count": len(retained),
            "protected_geometry_sha256": protected, "ripup": str(out / "ripup.json"),
        }
        if mechanical is not None:
            mechanical_path = out / "mechanical.json"
            write_json(mechanical_path, mechanical)
            summary["mechanical"] = str(mechanical_path)
        receipt = {"removed_copper": removed, "retained_copper_uuids": retained}
        write_json(out / "ripup.json", {**summary, **receipt})
        native = verify(published, kicad_cli=kicad_cli, output_dir=out / "check", timeout=timeout)
        legal = profile_passes(native) and not (native["violations"] or native["parity"]) and (
            mechanical is None or (mechanical["passes_geometry"] and mechanical["passes_required_coverage"]))
        summary.update(status="complete" if legal and not native["unconnected"] else "incomplete",
                       ready_to_route=bool(legal and native["unconnected"]), verification=native)
        write_json(out / "ripup.json", {**summary, **receipt})
        return summary
    finally:
        check_project(source, original, include_board=True)
