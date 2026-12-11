"""Produce a KiCad-checked routing candidate through a bounded DSN/SES job."""

import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .profile_workflow import profile_cache_matches, profile_passes
from .project import check_project, copy_project, project_hashes, sha256, write_json
from .verification import verify

_DEFAULT_JAR = Path("/Applications/freerouting.app/Contents/app/freerouting-executable.jar")
_WORKER = Path(__file__).with_name("_router_board.py")
_NATIVE_ROUTER = Path(__file__).with_name("NativeRouter.java")
_STRATEGIES = {"default", "reverse-directions"}
_PROGRESS = re.compile(r"^(pass-)?checkpoint pass=(\d+) incomplete=(\d+)$")
_DANGLING = {"via_dangling", "track_dangling"}
_CLEARANCE_RETRY_GUARD_UM = 5
_QUALITY_REVISION = "KiCad connections are closed, but declared routing quality limits need revision"


def _run(command, cwd, log, timeout):
    if timeout <= 0:
        return None
    with log.open("wb") as stream:
        process = subprocess.Popen(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()


def _artifact_worker(action, board, artifact, report, cwd, timeout, *, output=None, drc=None,
                     clearance_guard_um=0):
    command = [sys.executable, str(_WORKER), action, str(board), str(artifact), str(report)]
    if output is not None:
        command.extend(["--out", str(output)])
    if drc is not None:
        command.extend(["--drc", str(drc)])
    if clearance_guard_um:
        command.extend(["--clearance-guard-um", str(clearance_guard_um)])
    log = cwd / f"{action}.log"
    result = _run(command, cwd, log, timeout)
    if result is None:
        raise TimeoutError(f"KiCad {action} hit its deadline. See {log}")
    if result != 0 or not report.is_file():
        last_lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-4:]
        raise RuntimeError(f"KiCad {action} failed. See {log}. " + "\n".join(last_lines))
    return json.loads(report.read_text(encoding="utf-8"))


def _quality_matches(cached, routing_quality):
    if cached is None or routing_quality is None:
        return cached is None and routing_quality is None
    try:
        checks = Path(cached["checks"])
        report = Path(cached["report"])
        if sha256(checks) != cached["checks_sha256"] or sha256(report) != cached["report_sha256"]:
            return False
        return (json.dumps(json.loads(checks.read_text(encoding="utf-8")), sort_keys=True)
                == json.dumps(routing_quality, sort_keys=True))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _checked_baseline(board, baseline, kicad_cli, out, timeout, *, routing_quality=None):
    if baseline is not None:
        if (baseline["hashes"]["project_files"] != project_hashes(board)
                or baseline["hashes"]["drc"] != sha256(Path(baseline["drc"]))):
            raise ValueError("The supplied baseline verification does not match the input project")
        if (_quality_matches(baseline.get("routing_quality"), routing_quality)
                and profile_cache_matches(board, baseline.get("fab_profile"))):
            return baseline
    return verify(board, kicad_cli=kicad_cli, output_dir=out / "baseline", timeout=timeout,
                  routing_quality=routing_quality)


def _score(result):
    return (result["parity"], result["violations"], result["unconnected"],
            result.get("routing_quality", {}).get("status") == "incomplete")


def clearance_retry_guard(backend):
    for candidate in backend["checked_candidates"]:
        verification = candidate.get("verification")
        if verification is not None and "clearance" in verification["findings"]["violations"]["by_type"]:
            return _CLEARANCE_RETRY_GUARD_UM
    return 0


def _checkpoints(job, log):
    progress = {}
    if log.is_file():
        with log.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                match = _PROGRESS.fullmatch(line.strip())
                if match:
                    name = "pass.ses" if match[1] else "route.ses"
                    progress[name] = {"pass": int(match[2]), "router_unconnected": int(match[3])}
    ordered = []
    for name in ("pass.ses", "route.ses"):
        path = job / name
        if not path.is_file() or not path.stat().st_size:
            continue
        if ordered and sha256(path) == sha256(ordered[0][0]):
            continue
        ordered.append((path, progress.get(name, {})))
    return ordered


def _check_import(source, ses, session, kicad_cli, remaining, protected_files, *, routing_quality=None):
    seen = []
    candidate = copy_project(source, session)
    evidence_path = session / "import.json"
    imported = _artifact_worker("import", source, ses, evidence_path, session, remaining(),
                                output=candidate)
    checked = verify(candidate, kicad_cli=kicad_cli, output_dir=session, timeout=remaining(),
                     routing_quality=routing_quality)
    check_project(candidate, protected_files)
    seen.append({**imported, "verification": checked})
    for pass_no in range(1, 4):
        types = set(checked["findings"]["violations"]["by_type"])
        if remaining() < 1 or not types or not types <= _DANGLING or checked["parity"]:
            break
        work = session.parent / f"{session.name}-stub-cleanup-{pass_no}"
        pruned = copy_project(candidate, work)
        next_path = work / "prune.json"
        try:
            removed = _artifact_worker("prune", candidate, evidence_path, next_path, work,
                                       remaining(), output=pruned, drc=checked["drc"])
            rechecked = verify(pruned, kicad_cli=kicad_cli, output_dir=work, timeout=remaining(),
                               routing_quality=routing_quality)
        except (RuntimeError, TimeoutError) as error:
            seen.append({"error": str(error), "stage": "stub_cleanup"})
            break
        check_project(pruned, protected_files)
        improved = (profile_passes(rechecked) and not rechecked["parity"] and rechecked["violations"] < checked["violations"]
                    and rechecked["unconnected"] <= checked["unconnected"])
        seen.append({**removed, "verification": rechecked, "accepted_cleanup": improved})
        if not improved:
            break
        candidate, evidence_path, checked, imported = pruned, next_path, rechecked, removed
    return checked, imported, seen


def _publish_check(checked, out, board):
    for key, name in (("drc", "drc.json"), ("drc_log", "drc.log")):
        shutil.copyfile(checked[key], out / name)
    check_project(board, checked["hashes"]["project_files"], include_board=True)
    report = out / "verification.json"
    evidence = {**checked, "board": str(board), "drc": str(out / "drc.json"),
                "drc_log": str(out / "drc.log"), "report": str(report)}
    if "routing_quality" in checked:
        quality = dict(checked["routing_quality"])
        for key, name in (("checks", "routing-quality-checks.json"), ("report", "routing-quality.json")):
            shutil.copyfile(quality[key], out / name)
            quality[key] = str(out / name)
        evidence["routing_quality"] = quality
    write_json(report, evidence)
    return evidence


def route_board(board_path, output_dir, *, kicad_cli, freerouting_jar=None, java="java",
                timeout=120, max_passes=20, strategy="default", baseline=None, clearance_guard_um=0,
                routing_quality=None):
    """Route ordinary nets and publish the best checked board in a fresh directory.

    The wall-clock timeout covers native execution including verification.
    Existing straight segments and through vias are fixed for open-net repair.
    Optional routing quality limits gate completion after native checks.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Routing timeout must be a positive finite number")
    if type(max_passes) is not int or not 1 <= max_passes <= 99999:
        raise ValueError("Routing pass limit must be an integer between 1 and 99999")
    if strategy not in _STRATEGIES:
        raise ValueError(f"Unknown routing strategy: {strategy!r}")
    if type(clearance_guard_um) is not int or clearance_guard_um < 0:
        raise ValueError("Router clearance guard must be a nonnegative integer in micrometres")
    start = time.monotonic()
    deadline = start + timeout

    def remaining():
        return max(0, deadline - time.monotonic())

    board_path = Path(board_path).resolve(strict=True)
    out = Path(output_dir).resolve()
    published = copy_project(board_path, out)
    protected_files = project_hashes(published, include_board=False)
    initial = _checked_baseline(published, baseline, kicad_cli, out, remaining(),
                                routing_quality=routing_quality)
    check_project(published, protected_files)
    best = initial
    best_candidate = "baseline"
    copper = {}
    attempts = []
    backend_status = "input_already_complete" if initial["status"] == "complete" else None
    export = None
    log = None

    if backend_status is None and (initial["parity"] or initial["violations"] or not profile_passes(initial)
                                   or (routing_quality is not None and not initial["unconnected"])):
        backend_status = "input_needs_revision"
    if backend_status is None:
        jar = Path(freerouting_jar or os.environ.get("FREEROUTING_JAR") or _DEFAULT_JAR).resolve()
        if not jar.is_file():
            raise ValueError(f"Freerouting 2.1 JAR not found at {jar}. Set --freerouting-jar.")
        job = out / "router"
        job.mkdir()
        dsn = job / "board.dsn"
        log = job / "router.log"
        try:
            export = _artifact_worker("export", published, dsn, job / "export.json", job, remaining(),
                                      drc=initial["drc"], clearance_guard_um=clearance_guard_um)
        except TimeoutError:
            backend_status = "export_deadline"
        if export is not None:
            # Reserve time to import, refill, and verify even if the router is
            # killed mid-pass. A verified baseline is held for rollback.
            reserve = min(45, max(3, timeout * 0.35))
            if remaining() <= reserve:
                backend_status = "insufficient_budget_for_router"
            else:
                command = [str(java), "-Xmx1g", "-Djava.awt.headless=true", "-cp", str(jar),
                           str(_NATIVE_ROUTER), dsn.name, "route.ses", str(max_passes), strategy]
                result = _run(command, job, log, remaining() - reserve)
                backend_status = ("router_deadline" if result is None else
                                  "router_finished" if result == 0 else "router_failed")
                for number, (ses, progress) in enumerate(_checkpoints(job, log), 1):
                    if remaining() < 1:
                        break
                    session = job / f"checked-{number:02d}"
                    try:
                        checked, imported, history = _check_import(
                            published, ses, session, kicad_cli, remaining, protected_files,
                            routing_quality=routing_quality)
                    except (RuntimeError, TimeoutError) as error:
                        attempts.append({"session": str(ses), **progress, "error": str(error)})
                        continue
                    attempts.append({"session": str(ses), **progress, **imported, "verification": checked,
                                     "checks": history})
                    if profile_passes(checked) and _score(checked) < _score(best):
                        best = checked
                        best_candidate = ses.name
                        copper = imported
                    if checked["status"] == "complete":
                        break

    if best_candidate != "baseline":
        shutil.copyfile(best["board"], published)
    evidence = _publish_check(best, out, published)
    report = {
        "status": evidence["status"],
        "board": str(published),
        "violations": evidence["violations"],
        "unconnected": evidence["unconnected"],
        "parity": evidence["parity"],
        "tracks": copper.get("tracks", (export or {}).get("seed_segments")),
        "vias": copper.get("vias", (export or {}).get("seed_vias")),
        "selected": best_candidate,
        "baseline_unconnected": initial["unconnected"],
        "router_stop": backend_status,
        "router_log": str(log) if log and log.is_file() else None,
        "strategy": strategy,
        "timeout_seconds": timeout,
        "max_passes": max_passes,
        "elapsed_seconds": round(time.monotonic() - start, 3),
        "transport": export,
        "protected_geometry_sha256": copper.get("protected_geometry_sha256"),
        "checked_candidates": attempts,
        "verification": evidence,
    }
    if (not any(_score(evidence)[:3])
            and evidence.get("routing_quality", {}).get("status") == "incomplete"):
        report["detail"] = _QUALITY_REVISION
    write_json(out / "routing.json", report)
    return report
