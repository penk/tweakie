"""Local agent entry points for KiCad project population, placement and routing."""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .feedback import routing_feedback
from .profile_workflow import profile_passes
from .project import check_project, copy_project, project_hashes, sha256, write_json
from .verification import verify


_MAC_KICAD = "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"
_EXIT = {"complete": 0, "incomplete": 2, "error": 1}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _positive_int(value):
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _number_between(low, high):
    def parse(value):
        parsed = float(value)
        if not math.isfinite(parsed) or not low <= parsed <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return parsed
    return parse


def _positive_number(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


def _copper_options(command):
    spacing = command.add_mutually_exclusive_group()
    spacing.add_argument("--min-spacing-mm", type=_positive_number,
                         help="Order's physical copper spacing floor in mm (0.0889 mm without a profile).")
    spacing.add_argument("--min-spacing-mil", type=_positive_number,
                         help="Order's physical copper spacing floor in mil (3.5 mil without a profile).")


def _spacing_mm(args):
    if args.min_spacing_mil is not None:
        return args.min_spacing_mil * 0.0254
    return args.min_spacing_mm


def _parse_args(argv):
    parser = Parser(prog="tweakie", description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    schema = commands.add_parser("schema", help="Print a Tweakie JSON Schema.")
    schema.add_argument("--kind", choices=("placement", "eco", "route-frames", "straighten"), default="placement")
    catalog = commands.add_parser("fab-profiles", help="List fabrication profiles or show one by slug.")
    catalog.add_argument("slug", metavar="PROFILE", nargs="?")
    stage = commands.add_parser("fab-stage", help="Stage a native project with additive fabrication rules.")
    stage.add_argument("board", metavar="BOARD", type=Path)
    stage.add_argument("--fab-profile", metavar="PROFILE", required=True)
    stage.add_argument("--out", type=Path, required=True, help="New run directory.")
    stage.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    stage.add_argument("--drc-timeout", type=_positive_int, default=30)
    commands.add_parser("keyboard", help="Generate projects with the optional keyboard adapter.")
    populate = commands.add_parser("populate", help="Build a fresh board from a KiCad schematic.")
    populate.add_argument("board", metavar="SCHEMATIC", type=Path)
    outline = populate.add_mutually_exclusive_group(required=True)
    outline.add_argument("--outline", type=Path, help="Polygon outline JSON.")
    outline.add_argument("--brief", type=Path, help="Placement brief containing an outline object.")
    populate.add_argument("--out", type=Path, required=True, help="New run directory.")
    populate.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    populate.add_argument("--drc-timeout", type=_positive_int, default=30)
    eco = commands.add_parser("eco", help="Apply a schematic edit and preserve unrelated routed copper.")
    eco.add_argument("board", metavar="BASELINE_BOARD", type=Path)
    eco.add_argument("edited_schematic", metavar="EDITED_SCHEMATIC", type=Path,
                     help="Same-named schematic in a separate copy of the input project.")
    eco.add_argument("--brief", type=Path, required=True, help="Placement brief for added and replaced footprints.")
    eco.add_argument("--changes", type=Path, help="Explicit replacements, retained pin rebinds and copper removal JSON.")
    eco.add_argument("--out", type=Path, required=True, help="New directory separate from both inputs.")
    eco.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    eco.add_argument("--drc-timeout", type=_positive_int, default=30)
    ripup = commands.add_parser("ripup", help="Remove explicitly selected routed copper from a staged project.")
    ripup.add_argument("board", metavar="BOARD", type=Path)
    ripup.add_argument("--net", action="append", default=[], help="Select an exact native net name.")
    ripup.add_argument("--uuid", action="append", default=[], help="Select an exact track, arc or via UUID.")
    ripup.add_argument("--brief", type=Path, help="Optional PCB constraints to recheck after removal.")
    ripup.add_argument("--out", type=Path, required=True, help="New run directory.")
    ripup.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    ripup.add_argument("--drc-timeout", type=_positive_int, default=30)
    seed = commands.add_parser("seed-open", help="Try a bounded local repair of selected native opens.")
    seed.add_argument("board", metavar="BOARD", type=Path)
    seed.add_argument("--net", action="append", required=True, help="Exact native net name. Repeat to select more nets.")
    seed.add_argument("--brief", type=Path, help="Original PCB constraints to recheck.")
    seed.add_argument("--out", type=Path, required=True, help="New run directory.")
    seed.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    seed.add_argument("--drc-timeout", type=_positive_int, default=30)
    seed.add_argument("--timeout", type=_positive_int, default=60, help="Local search budget in seconds.")
    seed.add_argument("--step-mm", type=_number_between(.05, .50), default=.25)
    seed.add_argument("--max-span-mm", type=_number_between(.1, 100), default=30)
    seed.add_argument("--edge-clearance-mm", type=_number_between(0, 5), default=0,
                      help="Optional copper-edge clearance floor above the project's native minimum.")
    frames = commands.add_parser("route-frames", help="Route ordered pad links in specified local frames.")
    frames.add_argument("board", metavar="BOARD", type=Path)
    frames.add_argument("--connections", type=Path, required=True, help="Local-frame pad-link plan JSON.")
    frames.add_argument("--brief", type=Path, help="Original PCB constraints to recheck.")
    frames.add_argument("--out", type=Path, required=True, help="New run directory.")
    frames.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    frames.add_argument("--drc-timeout", type=_positive_int, default=30)
    frames.add_argument("--timeout", type=_positive_int, default=60, help="Local search budget in seconds.")
    frames.add_argument("--max-span-mm", type=_number_between(.1, 100), default=30)
    frames.add_argument("--edge-clearance-mm", type=_number_between(0, 5), default=0,
                        help="Optional copper-edge clearance floor above the project's native minimum.")
    straight = commands.add_parser("straighten", help="Straighten explicit generated track stretches on a copy.")
    straight.add_argument("board", metavar="BOARD", type=Path)
    straight.add_argument("--plan", required=True, type=Path, help="Track UUIDs, provenance, and frame limits JSON.")
    straight.add_argument("--brief", type=Path, help="Original PCB constraints to recheck.")
    straight.add_argument("--out", required=True, type=Path, help="New run directory.")
    straight.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    straight.add_argument("--drc-timeout", type=_positive_int, default=30)
    straight.add_argument("--timeout", type=_positive_int, default=60, help="Candidate search and check budget in seconds.")
    straight.add_argument("--edge-clearance-mm", type=_number_between(0, 5), default=0,
                          help="Optional copper-edge clearance floor above the project's native minimum.")
    fabrication = commands.add_parser("fabricate", help="Run the installed Fabrication Toolkit on a verified project.")
    fabrication.add_argument("board", metavar="BOARD", type=Path)
    fabrication.add_argument("--out", type=Path, required=True, help="New run directory.")
    fabrication.add_argument("--brief", type=Path, help="Optional placement and mechanical constraints.")
    parts = fabrication.add_mutually_exclusive_group()
    parts.add_argument("--parts", type=Path, help="Explicit part selection manifest JSON.")
    parts.add_argument("--assembly-bom", type=Path, help="Toolkit BOM CSV listing only the references to assemble.")
    fabrication.add_argument("--assembly-side", choices=("top", "bottom"),
                             help="Native board side required for every reference in --assembly-bom.")
    fabrication.add_argument("--plugin-dir", type=Path, help="Installed Fabrication Toolkit package directory.")
    fabrication.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    fabrication.add_argument("--drc-timeout", type=_positive_int, default=30)
    fabrication.add_argument("--timeout", type=_positive_int, default=60, help="Toolkit export timeout in seconds.")
    fabrication.add_argument("--fab-profile", metavar="PROFILE", help="Order process slug from fab-profiles.")
    _copper_options(fabrication)
    copper = commands.add_parser("check-copper", help="Check the physical copper spacing in a Gerber ZIP.")
    copper.add_argument("archive", metavar="ARCHIVE.zip", type=Path)
    copper.add_argument("--out", type=Path, required=True, help="JSON report file.")
    copper.add_argument("--copper-layers", type=_positive_int, metavar="COUNT",
                        help="Expected stack size for artwork without Gerber X2 or a job manifest.")
    copper.add_argument("--fab-profile", metavar="PROFILE", help="Order process slug from fab-profiles.")
    _copper_options(copper)
    critical = commands.add_parser("critical", help="Measure specified copper paths, reference planes and protection.")
    critical.add_argument("board", metavar="BOARD", type=Path)
    critical.add_argument("--checks", type=Path, required=True, help="Named path and optional pair constraints JSON.")
    critical.add_argument("--out", type=Path, required=True, help="New run directory.")
    critical.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"))
    critical.add_argument("--drc-timeout", type=_positive_int, default=30)
    for operation, description in (
        ("inspect", "Inspect placement, footprint geometry or routed copper."),
        ("place", "Place footprints from an agent-supplied brief."),
        ("route", "Route a placed board and check each candidate."),
        ("solve", "Place, route, and verify in one run."),
        ("verify", "Run strict KiCad verification on a saved board."),
    ):
        command = commands.add_parser(operation, help=description, description=description)
        command.add_argument("board", type=Path)
        command.add_argument("--out", type=Path, required=operation != "inspect",
                             help="New run directory.")
        command.add_argument("--brief", type=Path, required=operation in {"place", "solve"},
                             help="Placement constraints and optional mechanical checks.")
        if operation != "inspect":
            command.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"),
                                 help="KiCad CLI matching the Python bindings.")
            command.add_argument("--drc-timeout", type=_positive_int, default=30)
            if operation == "verify":
                command.add_argument("--fab-profile", metavar="PROFILE", help="Order process slug from fab-profiles.")
        else:
            scope = command.add_mutually_exclusive_group()
            scope.add_argument("--footprint", help="Inspect one footprint's embedded geometry and library.")
            scope.add_argument("--copper-net", help="List track geometry and UUIDs on an exact native net.")
            command.add_argument("--kicad-cli", default=os.environ.get("KICAD_CLI"),
                                 help="KiCad CLI used to locate the installed footprint libraries.")
        if operation in {"route", "solve"}:
            command.add_argument("--freerouting-jar", type=Path)
            command.add_argument("--java", default="java")
            command.add_argument("--timeout", type=_positive_int, default=60,
                                 help="Router deadline per attempt in seconds.")
            command.add_argument("--max-passes", type=_positive_int, default=20)
            command.add_argument("--attempts", type=int, choices=range(1, 5), default=1,
                                 help="Maximum routing attempts per placed board.")
        if operation == "solve":
            command.add_argument("--outline", type=Path, help="Polygon outline JSON for a fresh schematic.")
            command.add_argument("--retry-brief", type=Path, action="append", default=[],
                                 help="Agent-supplied replacement brief for an incomplete run.")
    args = parser.parse_args(argv)
    if args.operation == "fabricate" and bool(args.assembly_bom) != bool(args.assembly_side):
        fabrication.error("--assembly-bom and --assembly-side must be used together")
    return args


def _kicad_cli(requested):
    executable = shutil.which(requested) if requested else shutil.which("kicad-cli")
    if executable:
        return Path(executable).resolve()
    if not requested and Path(_MAC_KICAD).is_file():
        return Path(_MAC_KICAD)
    raise ValueError(f"KiCad CLI not found: {requested or 'kicad-cli'}")


def _kicad_version(executable, timeout):
    import pcbnew

    version = pcbnew.GetBuildVersion()
    try:
        result = subprocess.run([str(executable), "version"], capture_output=True, text=True,
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"KiCad version check timed out after {timeout} seconds") from exc
    if result.returncode or result.stdout.strip() != version:
        raise RuntimeError(f"KiCad CLI and Python versions differ ({result.stdout.strip()!r} and {version!r})")
    return version


def _load_board(path):
    import pcbnew

    board = pcbnew.LoadBoard(str(path))
    if board is None or not list(board.GetFootprints()):
        raise ValueError(f"KiCad could not load a populated board: {path}")
    if not any(pad.GetNetCode() > 0 for fp in board.GetFootprints() for pad in fp.Pads()):
        raise ValueError(f"No net-assigned pads in board: {path}")
    return board


def _footprints(board):
    from .placement import pose

    pins = {}
    poses = {}
    locks = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if ref in pins:
            raise ValueError(f"Duplicate footprint reference: {ref}")
        pins[ref] = (
            fp.GetFPIDAsString(), fp.GetPath().AsString(), fp.GetAttributes(),
            sorted((pad.GetNumber(), pad.GetNetname()) for pad in fp.Pads()),
        )
        poses[ref] = pose(fp)
        if fp.IsLocked():
            locks[ref] = poses[ref]
    return pins, poses, locks


def _read_brief(path, destination=None, *, label="Placement brief"):
    if path is None:
        return None
    data = path.read_bytes()
    brief = json.loads(data)
    if not isinstance(brief, dict):
        raise ValueError(f"{label} must be a JSON object: {path}")
    if destination:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return brief


def _mechanical(board, brief, out):
    from .placement import inspect

    report = inspect(_load_board(board), brief)
    write_json(out, report)
    return {
        "status": report["status"],
        "brief_supplied": brief is not None,
        "passes_geometry": report["passes_geometry"],
        "passes_required_coverage": report["passes_required_coverage"],
        "coverage": report["coverage"],
        "report": str(out),
    }


def _passes_mechanical(report):
    return not report["brief_supplied"] or (report["passes_geometry"] and report["passes_required_coverage"])


def _place(args, board, brief, out, original):
    import pcbnew

    from .placement import PlacementError, place

    candidate = copy_project(board, out / "project")
    check_project(candidate, original, include_board=True)
    loaded = _load_board(candidate)
    if list(loaded.GetTracks()):
        raise ValueError("Placement requires an input board with no tracks or vias")
    pins, _, locks = _footprints(loaded)
    placement_path = out / "placement.json"
    try:
        report = place(loaded, brief)
    except PlacementError as exc:
        write_json(placement_path, exc.report)
        return {
            "status": "error" if exc.report["status"] == "INVALID_PLACEMENT_INPUT" else "incomplete",
            "detail": str(exc),
            "placement": str(placement_path),
        }
    write_json(placement_path, report)
    if not loaded.BuildConnectivity():
        raise RuntimeError("KiCad could not build placement connectivity")
    zones = loaded.Zones()
    if len(zones) and not pcbnew.ZONE_FILLER(loaded).Fill(zones):
        raise RuntimeError("KiCad could not refill the placed board")
    if not pcbnew.SaveBoard(str(candidate), loaded, True):
        raise RuntimeError(f"KiCad could not save {candidate}")
    saved = _load_board(candidate)
    actual_pins, actual_poses, actual_locks = _footprints(saved)
    recorded_poses = {ref: details["pose"] for ref, details in report["footprints"].items()}
    if actual_pins != pins or actual_locks != locks or actual_poses != recorded_poses or list(saved.GetTracks()):
        raise RuntimeError("Saved placement changed pad bindings, locked poses, reported poses, or routing")
    check_project(candidate, {name: digest for name, digest in original.items() if name != board.name})
    verification = verify(candidate, kicad_cli=args.kicad_cli, output_dir=out / "check",
                          timeout=args.drc_timeout)
    mechanical = _mechanical(candidate, brief, out / "mechanical.json")
    passed = (not (verification["violations"] or verification["parity"]) and _passes_mechanical(mechanical)
              and profile_passes(verification))
    return {
        "status": "complete" if passed else "incomplete",
        "board": str(candidate),
        "placement": str(placement_path),
        "mechanical": mechanical,
        "verification": verification,
    }


def _route(args, board, brief, out, baseline=None):
    critical_checks = brief.get("critical") if brief is not None else None
    quality = brief.get("routing_quality") if brief is not None else None
    quality_args = {"routing_quality": quality} if quality is not None else {}
    if baseline is None or critical_checks is not None or quality_args:
        baseline = verify(board, kicad_cli=args.kicad_cli, output_dir=out / "baseline",
                          timeout=args.drc_timeout, critical_checks=critical_checks, **quality_args)
    mechanical = _mechanical(board, brief, out / "mechanical-baseline.json")
    passed = _passes_mechanical(mechanical)
    best = {
        "status": "complete" if baseline["status"] == "complete" and passed else "incomplete",
        "board": str(board),
        "verification": baseline,
        "mechanical": mechanical,
    }
    attempts = []
    if not profile_passes(baseline):
        best["detail"] = "Input native fabrication profile findings need revision before routing"
    elif baseline["parity"] or baseline["violations"] or not passed:
        best["detail"] = "Input placement or schematic parity needs revision before routing"
    elif baseline["unconnected"]:
        from .routing import clearance_retry_guard, route_board

        protected = project_hashes(board, include_board=False)
        clearance_guard_um = 0
        seed, seed_check = board, baseline
        for index in range(args.attempts):
            strategy = ("default", "reverse-directions")[index % 2]
            attempt = out / f"route-{index + 1:02d}"
            backend = route_board(seed, attempt, kicad_cli=args.kicad_cli,
                                  freerouting_jar=args.freerouting_jar, java=args.java,
                                  timeout=args.timeout, max_passes=args.max_passes, strategy=strategy,
                                  baseline=seed_check, clearance_guard_um=clearance_guard_um, **quality_args)
            clearance_guard_um = max(clearance_guard_um, clearance_retry_guard(backend))
            candidate = attempt / board.name
            check_project(candidate, protected)
            verification = verify(candidate, kicad_cli=args.kicad_cli, output_dir=attempt / "check",
                                  timeout=args.drc_timeout, critical_checks=critical_checks, **quality_args)
            mechanical = _mechanical(candidate, brief, attempt / "mechanical.json")
            passed = _passes_mechanical(mechanical)
            record = {
                "status": "complete" if verification["status"] == "complete" and passed else "incomplete",
                "strategy": strategy,
                "input_board": str(seed),
                "board": str(candidate),
                "verification": verification,
                "mechanical": mechanical,
                "routing": str(attempt / "routing.json"),
                "backend": backend,
            }
            attempts.append(record)
            if record["status"] == "complete":
                best = record
                break
            checked = best["verification"]
            if (passed and profile_passes(verification) and not (verification["parity"] or verification["violations"])
                    and verification["unconnected"] < checked["unconnected"]):
                best = record
                if not verification["unconnected"] and not quality_args:
                    break
            best_board = Path(best["board"])
            if seed == best_board or not best["verification"]["unconnected"]:
                # Retry from the original input when a fixed partial route stalls.
                seed, seed_check = board, baseline
            else:
                seed, seed_check = best_board, best["verification"]
    if best["status"] == "incomplete" and best["verification"]["unconnected"]:
        best = {
            **best,
            "routing_feedback": routing_feedback(
                _load_board(Path(best["board"])), best["verification"], best["mechanical"]["report"],
                out / "routing-feedback.json",
            ),
        }
    elif best["verification"].get("routing_quality", {}).get("status") == "incomplete":
        best.setdefault("detail", "KiCad connections are closed and declared routing quality limits need revision")
    elif best["verification"].get("critical", {}).get("status") == "incomplete":
        best.setdefault("detail", "KiCad connections are closed, but declared critical copper checks need revision")
    return {**best, "baseline": baseline, "attempts": attempts}


def _solve(args, input_board, out, original, *, outline=None):
    rounds = []
    best = None
    for index, brief_path in enumerate([args.brief, *args.retry_brief], start=1):
        revision = out / f"revision-{index:02d}"
        brief = _read_brief(brief_path, revision / "brief.json")
        if outline is not None and "outline" in brief and brief.pop("outline") != outline:
            raise ValueError(f"{brief_path}: a placement revision cannot change the populated board outline")
        place = _place(args, input_board, brief, revision, original)
        current = {"brief": str(revision / "brief.json"), "placement": place}
        rounds.append(current)
        if place["status"] == "error":
            return {**place, "revisions": rounds}
        if place["status"] != "complete":
            if best is None:
                best = place
            continue
        route = _route(args, Path(place["board"]), brief, revision, baseline=place["verification"])
        current["routing"] = route
        if route["status"] == "complete":
            return {**route, "revisions": rounds}
        if best is None or "attempts" not in best or (
            route["verification"]["unconnected"] < best["verification"]["unconnected"]
        ):
            best = route
    return {**best, "revisions": rounds}


def _run(args, report):
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run tweakie with a virtual environment using KiCad's matching Python")
    input_board = args.board.resolve(strict=True)
    fresh = input_board.suffix == ".kicad_sch"
    if fresh and args.operation not in {"populate", "solve"}:
        raise ValueError("Use populate or solve to start from a schematic")
    if not fresh and (args.operation == "populate" or getattr(args, "outline", None) is not None):
        raise ValueError("Fresh population and outline input require a schematic")
    original = project_hashes(input_board)
    source_key = "source_schematic" if fresh else "source_board"
    report.update(operation=args.operation, input_hashes=original, **{source_key: str(input_board)})
    if args.out:
        out = args.out.resolve()
        if args.operation in {"eco", "ripup", "seed-open", "route-frames", "straighten", "fabricate", "critical",
                              "fab-stage"}:
            from .eco import check_output_location

            sources = [input_board, args.edited_schematic] if args.operation == "eco" else [input_board]
            check_output_location(out, *sources)
        out.mkdir(parents=True, exist_ok=False)
        report.update(run_directory=str(out), run_report=str(out / "run.json"))
    else:
        out = None

    if args.operation != "inspect":
        args.kicad_cli = _kicad_cli(args.kicad_cli)
        report["kicad_version"] = _kicad_version(args.kicad_cli, args.drc_timeout)
    if args.operation == "fab-stage":
        from .profile_workflow import stage_project

        result = stage_project(input_board, args.fab_profile, out=out, kicad_cli=args.kicad_cli,
                               timeout=args.drc_timeout)
    elif args.operation == "eco":
        from .eco import apply_eco

        report["edited_schematic"] = str(args.edited_schematic.resolve(strict=True))
        brief = _read_brief(args.brief, out / "brief.json")
        changes = _read_brief(args.changes, out / "changes.json", label="ECO changes")
        result = apply_eco(input_board, args.edited_schematic, brief, out,
                           kicad_cli=args.kicad_cli, timeout=args.drc_timeout, changes=changes)
    elif args.operation == "ripup":
        from .copper import ripup

        brief = _read_brief(args.brief, out / "brief.json")
        result = ripup(input_board, out, nets=args.net, uuids=args.uuid, brief=brief,
                       kicad_cli=args.kicad_cli, timeout=args.drc_timeout)
    elif args.operation == "seed-open":
        from .seed_open import seed_open

        brief = _read_brief(args.brief, out / "brief.json")
        result = seed_open(input_board, out, nets=args.net, brief=brief, kicad_cli=args.kicad_cli,
                           timeout=args.timeout, drc_timeout=args.drc_timeout, step=args.step_mm,
                           max_span=args.max_span_mm, edge_clearance=args.edge_clearance_mm)
    elif args.operation == "route-frames":
        from .route_frames import route_frames

        plan = _read_brief(args.connections, out / "connections.json", label="Local-frame links")
        brief = _read_brief(args.brief, out / "brief.json")
        result = route_frames(input_board, out, plan=plan, brief=brief, kicad_cli=args.kicad_cli,
                              timeout=args.timeout, drc_timeout=args.drc_timeout,
                              max_span=args.max_span_mm, edge_clearance=args.edge_clearance_mm)
    elif args.operation == "straighten":
        from .straighten import straighten

        plan = _read_brief(args.plan, out / "plan.json", label="Straightening plan")
        brief = _read_brief(args.brief, out / "brief.json")
        result = straighten(input_board, out, plan=plan, brief=brief, kicad_cli=args.kicad_cli,
                            timeout=args.timeout, drc_timeout=args.drc_timeout,
                            edge_clearance=args.edge_clearance_mm)
    elif args.operation == "fabricate":
        from .assembly import read_assembly_bom
        from .fabrication import fabricate

        brief = _read_brief(args.brief, out / "brief.json")
        parts_path = out / "parts.json"
        parts = _read_brief(args.parts, parts_path, label="Part selection manifest")
        if parts is not None:
            report["parts_manifest"] = {"path": str(parts_path), "sha256": sha256(parts_path)}
        scope = None
        if args.assembly_bom is not None:
            requested = out / "assembly-request.csv"
            shutil.copyfile(args.assembly_bom, requested)
            report["assembly_request"] = {"path": str(requested), "sha256": sha256(requested),
                                          "side": args.assembly_side}
            scope = read_assembly_bom(requested, args.assembly_side)
        result = fabricate(input_board, brief, parts, out, kicad_cli=args.kicad_cli,
                           plugin_dir=args.plugin_dir, timeout=args.timeout, drc_timeout=args.drc_timeout,
                           assembly_scope=scope, min_spacing_mm=_spacing_mm(args), fab_profile=args.fab_profile)
    elif args.operation == "critical":
        checks = _read_brief(args.checks, label="Critical checks")
        board = copy_project(input_board, out / "project")
        check_project(board, original, include_board=True)
        verification = verify(board, kicad_cli=args.kicad_cli, output_dir=out / "check",
                              timeout=args.drc_timeout, critical_checks=checks)
        result = {"status": verification["status"], "board": str(board), "verification": verification,
                  "critical": verification["critical"]}
    elif fresh:
        from .population import populate

        brief = _read_brief(args.brief)
        if args.outline is not None and brief is not None and "outline" in brief:
            raise ValueError("Supply the outline in the brief or as an outline file")
        outline = _read_brief(args.outline) if args.outline is not None else brief.get("outline")
        if outline is None:
            raise ValueError("A fresh schematic requires an outline object or --outline")
        stage = out if args.operation == "populate" else out / "population"
        result = populate(input_board, outline, stage, kicad_cli=args.kicad_cli, timeout=args.drc_timeout)
        if args.operation == "solve" and result["status"] == "complete":
            board = Path(result["board"])
            report["population"] = result
            result = _solve(args, board, out, project_hashes(board), outline=outline)
    elif args.operation == "solve":
        result = _solve(args, input_board, out, original)
    else:
        brief = _read_brief(args.brief, out / "brief.json" if out else None)
        if args.operation == "inspect":
            if args.copper_net is not None:
                from .straighten import inspect_tracks

                result = {"status": "complete", "board_sha256": original[input_board.name],
                          "net": args.copper_net, "copper": inspect_tracks(_load_board(input_board), args.copper_net)}
            elif args.footprint:
                import pcbnew

                from .footprint_inspection import inspect_footprint

                try:
                    cli = _kicad_cli(args.kicad_cli)
                except ValueError:
                    cli = None
                inspection = inspect_footprint(_load_board(input_board), input_board.parent,
                                               args.footprint, cli, pcbnew)
                result = {"status": inspection["status"], "footprint": inspection}
                if out:
                    inventory = out / "footprint.json"
                    write_json(inventory, inspection)
                    result["footprint_report"] = str(inventory)
            else:
                from .placement import inspect

                inspection = inspect(_load_board(input_board), brief)
                result = {
                    "status": "incomplete" if (
                        not inspection["passes_geometry"] or not inspection["passes_required_coverage"]
                    ) else "complete",
                    "inspection": inspection,
                }
        elif args.operation == "place":
            result = _place(args, input_board, brief, out, original)
        else:
            board = copy_project(input_board, out / "project")
            check_project(board, original, include_board=True)
            if args.operation == "route":
                result = _route(args, board, brief, out)
            else:
                _load_board(board)
                verification = verify(board, kicad_cli=args.kicad_cli, output_dir=out / "check",
                                      timeout=args.drc_timeout,
                                      critical_checks=brief.get("critical") if brief is not None else None,
                                      routing_quality=brief.get("routing_quality") if brief is not None else None,
                                      fab_profile=args.fab_profile)
                mechanical = _mechanical(board, brief, out / "mechanical.json") if brief is not None else None
                result = {
                    "status": (
                        verification["status"] if mechanical is None or _passes_mechanical(mechanical)
                        else "incomplete"
                    ),
                    "board": str(board),
                    "verification": verification,
                    "mechanical": mechanical,
                }
    check_project(input_board, original, include_board=True)
    report.update(result)


def _fields(report, *names):
    return {name: report[name] for name in names if name in report}


def _compact_check(check):
    return _fields(check, "status", "board", "violations", "unconnected", "parity",
                   "drc", "drc_log", "report", "critical", "routing_quality", "fab_profile")


def _compact_attempt(attempt):
    result = _fields(attempt, "status", "detail", "strategy", "input_board", "board", "routing")
    if "verification" in attempt:
        result["verification"] = _compact_check(attempt["verification"])
    if "backend" in attempt:
        result.update(_fields(attempt["backend"], "router_stop", "tracks", "vias", "router_log"))
    return result


def _compact_report(report):
    result = {key: value for key, value in report.items()
              if key not in {"baseline", "backend", "attempts", "revisions", "verification", "source_verification"}}
    if "verification" in report:
        result["verification"] = _compact_check(report["verification"])
    if "source_verification" in report:
        result["source_verification"] = _compact_check(report["source_verification"])
    if isinstance(report.get("population"), dict):
        result["population"] = _fields(
            report["population"], "status", "board", "population", "components",
            "nets", "schematic_endpoints", "assigned_physical_pads",
        )
    if "attempts" in report:
        result["attempts"] = [_compact_attempt(attempt) for attempt in report["attempts"]]
    if "revisions" in report:
        result["revisions"] = []
        for revision in report["revisions"]:
            placement = _fields(revision["placement"], "status", "detail", "placement", "board")
            summary = {"brief": revision["brief"], "placement": placement}
            if "routing" in revision:
                summary["routing"] = _compact_attempt(revision["routing"])
            result["revisions"].append(summary)
    if "inspection" in result and "run_report" in report:
        inspection = result["inspection"]
        result["inspection"] = {
            **_fields(inspection, "status", "passes_geometry", "passes_required_coverage", "coverage"),
            "examples": inspection["findings"][:5],
        }
    return result


def main():
    report = {}
    saved_stdout = os.dup(1)
    sys.stdout.flush()
    try:
        argv = sys.argv[1:]
        if argv and argv[0] == "keyboard":
            from .keyboard import main as keyboard

            return keyboard(argv[1:])
        args = _parse_args(argv)
        if args.operation == "fab-profiles":
            from .fab_profiles import get_profile, list_profiles

            if args.slug is None:
                catalog = {"profiles": [profile.as_dict() for profile in list_profiles()]}
            else:
                catalog = {"profile": get_profile(args.slug).as_dict()}
            print(json.dumps({"status": "complete", **catalog}, allow_nan=False))
            return 0
        if args.operation == "schema":
            name = {"placement": "brief.schema.json", "eco": "eco.schema.json",
                    "route-frames": "route-frames.schema.json", "straighten": "straighten.schema.json"}[args.kind]
            schema = Path(__file__).with_name(name).read_text(encoding="utf-8")
            json.loads(schema)
            print(schema.rstrip())
            return 0
        if args.operation == "check-copper":
            from .gerber_spacing import check_copper_archive
            from .profile_workflow import copper_options

            archive, output = args.archive.resolve(), args.out.resolve()
            if output == archive:
                raise ValueError("Copper report cannot overwrite the Gerber archive")
            profile = None
            if args.fab_profile is not None:
                from .fab_profiles import get_profile

                profile = get_profile(args.fab_profile)
            audit = check_copper_archive(archive, **copper_options(profile, _spacing_mm(args), args.copper_layers))
            if profile is not None:
                audit["fab_profile"] = profile.as_dict()
            write_json(output, audit)
            result = {"status": audit["status"], "report": str(output), "archive_sha256": audit["archive_sha256"],
                      "issues": audit["issues"]}
            if profile is not None:
                result["fab_profile"] = profile.slug
                result["same_net_track_spacing"] = _fields(audit["same_net_track_spacing"], "status", "minimum_spacing_mm")
            print(json.dumps(result))
            return 0 if audit["status"] == "pass" else 2
        # Native Python bindings may write directly to fd 1.
        os.dup2(2, 1)
        _run(args, report)
    except (ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        report.update(status="error", detail=str(exc))
        if hasattr(exc, "report"):
            report["findings"] = exc.report
    finally:
        sys.stdout.flush()
        os.dup2(saved_stdout, 1)
        os.close(saved_stdout)
    if "run_report" in report:
        try:
            write_json(Path(report["run_report"]), report)
        except (OSError, ValueError) as exc:
            report.update(status="error", detail=f"Could not write run report: {exc}")
    print(json.dumps(_compact_report(report), allow_nan=False))
    return _EXIT[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
