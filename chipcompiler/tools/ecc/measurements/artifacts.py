from pathlib import Path

from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility import json_read, json_write


def _existing_files_in(directory, pattern: str) -> list[Path]:
    try:
        path = Path(directory)
    except TypeError:
        return []

    if not path.is_dir():
        return []
    return sorted(item for item in path.glob(pattern) if item.is_file())


def _path_exists(path) -> bool:
    if path is None or path == "":
        return False
    return Path(path).is_file()


def _artifact_exists(primary_path, output_dir, pattern: str) -> int:
    if _path_exists(primary_path):
        return 1
    return 1 if _existing_files_in(output_dir, pattern) else 0


def _rcx_spef_corner_name(workspace: Workspace, spef_path: Path) -> str:
    design_name = workspace.design.top_module or workspace.design.name
    from chipcompiler.data.artifacts.spef import spef_logical_stem

    name = spef_logical_stem(spef_path)
    prefix = f"{design_name}_" if design_name else ""
    return name[len(prefix) :] if prefix and name.startswith(prefix) else name


def _rcx_signoff_metrics(
    workspace: Workspace,
    actual_spef_paths: list[Path],
    expected_spef_paths: list[Path],
    missing_spef_paths: list[Path],
    corner_summaries: list[dict],
    parse_failures: list[dict],
) -> dict:
    expected_corners = [
        _rcx_spef_corner_name(workspace, spef_path) for spef_path in expected_spef_paths
    ]
    missing_corners = [
        _rcx_spef_corner_name(workspace, spef_path) for spef_path in missing_spef_paths
    ]
    summaries_by_corner = {
        summary["corner"]: summary
        for summary in corner_summaries
        if isinstance(summary.get("corner"), str)
    }
    failures_by_corner = {
        failure["corner"]: failure
        for failure in parse_failures
        if isinstance(failure.get("corner"), str)
    }
    all_corners = sorted(
        {
            *expected_corners,
            *(_rcx_spef_corner_name(workspace, path) for path in actual_spef_paths),
        }
    )
    rc_corners = []
    for corner in all_corners:
        summary = summaries_by_corner.get(corner)
        if corner in failures_by_corner:
            availability = "unparseable"
            reason = failures_by_corner[corner].get("reason")
        elif summary is not None:
            availability = "available"
            reason = None
        else:
            availability = "missing"
            reason = "missing_spef"
        rc_corners.append(
            {
                "rc_corner": corner,
                "label": corner,
                "availability": availability,
                "reason": reason,
                **(
                    {
                        "total_capacitance_ff": summary["total_capacitance_ff"],
                        "coupling_capacitance_ff": summary["coupling_capacitance_ff"],
                        "total_resistance_ohm": summary["total_resistance_ohm"],
                    }
                    if summary is not None
                    else {}
                ),
            }
        )

    configured_or_produced = bool(expected_spef_paths or actual_spef_paths)
    if not configured_or_produced:
        coverage_status = "unavailable"
    elif missing_corners or parse_failures:
        coverage_status = "incomplete"
    else:
        coverage_status = "pass"
    envelope_status = (
        "pass" if corner_summaries else "incomplete" if configured_or_produced else "unavailable"
    )
    return {
        "schema_version": 1,
        "coverage": {
            "status": coverage_status,
            "expected_count": (
                len(expected_spef_paths) if expected_spef_paths else len(actual_spef_paths)
            ),
            "available_count": len(corner_summaries),
            "missing_count": len(missing_corners),
            "unparseable_count": len(parse_failures),
            "missing_corners": missing_corners,
            "unparseable_corners": sorted(failures_by_corner),
        },
        "rc_corners": rc_corners,
        "parasitic_envelope": {
            "status": envelope_status,
            "worst_total_capacitance_ff": max(
                (summary["total_capacitance_ff"] for summary in corner_summaries),
                default=None,
            ),
            "worst_coupling_capacitance_ff": max(
                (summary["coupling_capacitance_ff"] for summary in corner_summaries),
                default=None,
            ),
            "worst_total_resistance_ohm": max(
                (summary["total_resistance_ohm"] for summary in corner_summaries),
                default=None,
            ),
        },
    }


def save_rcx_spef_feature_facts(workspace: Workspace, step: EccStep) -> bool:
    """Persist bounded RCX electrical summaries before QoR analysis reads them."""
    from chipcompiler.data.artifacts.spef import (
        find_spef_files,
        load_rcx_summary,
        spef_candidates,
        spef_logical_stem,
        verify_spef_against_summary,
    )
    from chipcompiler.tools.ecc import spef_io
    from chipcompiler.tools.ecc.rcx_artifacts import published_rcx_summary_path

    output_dir = step.output.dir or ""
    summary_path = published_rcx_summary_path(workspace, step)
    entries = None
    invalid_summary = False
    try:
        if summary_path is not None and (summary_path.exists() or summary_path.is_symlink()):
            entries = load_rcx_summary(summary_path)
    except (ValueError, OSError):
        invalid_summary = True

    # Keep invalid files visible for per-corner verification against a native summary.
    discover = spef_candidates if invalid_summary or entries is not None else find_spef_files
    actual_spef_paths = discover(Path(output_dir)) if output_dir else []
    expected_spef_paths = [Path(p) for p in step.output.spef if p]
    present = {spef_logical_stem(path) for path in actual_spef_paths}
    missing_spef_paths = [p for p in expected_spef_paths if spef_logical_stem(p) not in present]
    corner_summaries = []
    parse_failures = []
    for spef_path in actual_spef_paths:
        corner = _rcx_spef_corner_name(workspace, spef_path)
        if invalid_summary:
            parse_failures.append({"corner": corner, "reason": "invalid_rcx_summary"})
            continue
        if entries is None:
            summary = spef_io.read_spef_electrical_summary(spef_path)
        else:
            try:
                summary = verify_spef_against_summary(spef_path, entries).electrical
            except (ValueError, OSError):
                summary = None
        if summary is None:
            parse_failures.append({"corner": corner, "reason": "invalid_spef"})
            continue
        corner_summaries.append({"corner": corner, **summary})

    total_capacitances = [summary["total_capacitance_ff"] for summary in corner_summaries]
    coupling_capacitances = [summary["coupling_capacitance_ff"] for summary in corner_summaries]
    total_resistances = [summary["total_resistance_ohm"] for summary in corner_summaries]
    facts = {
        "spef_file_count": len(actual_spef_paths),
        "expected_corner_count": (
            len(expected_spef_paths) if expected_spef_paths else len(actual_spef_paths)
        ),
        "missing_corner_count": len(missing_spef_paths),
        "output_def_exists": _artifact_exists(step.output.def_ or "", output_dir, "*_rcx.def.gz"),
        "output_gds_exists": _artifact_exists(
            getattr(step.output, "gds", "") or "", output_dir, "*.gds"
        ),
        "electrical_summary": {
            "schema_version": 1,
            "parsed_corner_count": len(corner_summaries),
            "parse_failure_count": len(parse_failures),
            "corners": corner_summaries,
            "parse_failures": parse_failures,
            "worst_total_capacitance_ff": max(total_capacitances, default=None),
            "worst_coupling_capacitance_ff": max(coupling_capacitances, default=None),
            "worst_total_resistance_ohm": max(total_resistances, default=None),
        },
        "signoff_metrics": _rcx_signoff_metrics(
            workspace=workspace,
            actual_spef_paths=actual_spef_paths,
            expected_spef_paths=expected_spef_paths,
            missing_spef_paths=missing_spef_paths,
            corner_summaries=corner_summaries,
            parse_failures=parse_failures,
        ),
    }
    return save_step_feature_facts(step, "rcx", facts)


def save_cts_timing_feature_facts(step: WorkspaceStep, timing_quality: dict) -> bool:
    """Merge iCTS post-optimization FastSTA timing facts into CTS feature data."""
    if not isinstance(timing_quality, dict):
        return False
    feature_path = getattr(step.feature, "step", None)
    if feature_path is None:
        return False
    feature = json_read(feature_path)
    cts = feature.get(StepEnum.CTS.value) if isinstance(feature, dict) else None
    cts = cts if isinstance(cts, dict) else {}
    return save_step_feature_facts(
        step,
        StepEnum.CTS.value,
        {**cts, "timing_quality": timing_quality},
    )


def save_step_feature_facts(step: WorkspaceStep, key: str, facts: dict) -> bool:
    feature_path = getattr(step.feature, "step", None)
    if feature_path is None:
        return False
    from chipcompiler.utility import JsonReadError, json_read_strict

    try:
        existing = json_read_strict(feature_path)
    except (FileNotFoundError, JsonReadError):
        existing = {}
    payload = existing if isinstance(existing, dict) else {}
    payload[key] = facts
    return json_write(file_path=feature_path, data=payload)
