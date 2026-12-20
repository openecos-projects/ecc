"""STA report directories and timing-path measurements."""

from dataclasses import dataclass
from pathlib import Path

from chipcompiler.data.artifacts.names import (
    STA_QOR_SUMMARY_FILENAME,
    STA_TIMING_PATHS_FILENAME,
    temperature_token,
)
from chipcompiler.data.types import StepEnum
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.data.workspace.sdc_inputs import clock_frequency
from chipcompiler.utility import json_read
from chipcompiler.utility.json import finite_number


@dataclass(frozen=True)
class StaTimingPaths:
    corner: str
    path: Path
    path_limit: int
    paths: tuple[dict, ...]


def _sdc_target_frequency_mhz(feature: object) -> float | None:
    constraints = feature.get("constraints") if isinstance(feature, dict) else None
    sdc = constraints.get("sdc") if isinstance(constraints, dict) else None
    if not isinstance(sdc, dict) or sdc.get("availability") != "available":
        return None
    try:
        return clock_frequency(sdc.get("target_frequency_mhz"))
    except ValueError:
        return None


def target_frequency_record(feature: object, source_path: str) -> dict | None:
    """The configured STA target as a report-only metric with its feature evidence."""
    value = _sdc_target_frequency_mhz(feature)
    if value is None:
        return None
    return {
        "id": "sta_target_frequency_mhz",
        "display_name": "STA Target Frequency",
        "value": value,
        "unit": "MHz",
        "category": "timing",
        "direction": "trend_only",
        "scope": "all_configured_corners",
        "corner": None,
        "project_role": "final",
        "step_role": "primary",
        "analysis_group": "sta_frequency_margin",
        "rating": {"gate": False, "score": False, "trend": True},
        "confidence": "high",
        "source": {
            "kind": "feature",
            "path": source_path,
            "selector": "/constraints/sdc/target_frequency_mhz",
        },
    }


def target_period_ns(feature: object) -> float | None:
    """The configured STA target period (ns) from available SDC evidence.

    The retarget suggestion must rest on the constraints the STA actually ran
    with; a workspace parameter default is not evidence of that.
    """
    frequency = _sdc_target_frequency_mhz(feature)
    return 1000.0 / frequency if frequency else None


def _artifact_root(root) -> Path | None:
    if root is None or root == "":
        return None
    try:
        return Path(root)
    except TypeError:
        return None


def _safe_dir_name(name: str) -> str:
    value = "".join(
        character if character.isalnum() or character in ("-", "_", ".") else "_"
        for character in name.strip()
    )
    if value and set(value) == {"."}:
        # "." and ".." would resolve to the artifact root or its parent.
        value = value.replace(".", "_")
    return value or "unknown"


def sta_artifact_directory(
    root,
    corner_name: str,
    temperature,
    rcx_corner_name: str,
) -> Path | None:
    artifact_root = _artifact_root(root)
    if artifact_root is None:
        return None
    report_corner_dir = f"{corner_name}_{temperature_token(temperature)}"
    return artifact_root / _safe_dir_name(report_corner_dir) / _safe_dir_name(rcx_corner_name)


def configured_sta_artifact_directories(workspace: Workspace, root) -> list[tuple[str, Path]]:
    workspace_config = getattr(workspace, "config", {})
    workspace_config = workspace_config if isinstance(workspace_config, dict) else {}
    sta_data = json_read(workspace_config.get(StepEnum.STA.value, ""))
    if not isinstance(sta_data, dict):
        return []

    artifact_root = _artifact_root(root)
    if artifact_root is None:
        return []

    liberty_by_corner = {
        liberty.get("corner"): liberty
        for liberty in sta_data.get("liberty", [])
        if isinstance(liberty, dict) and isinstance(liberty.get("corner"), str)
    }
    report_directories = []
    seen_paths = set()
    for signoff_group in sta_data.get("signoff", []):
        if not isinstance(signoff_group, dict):
            continue
        for corner_name, rcx_corner_names in signoff_group.items():
            liberty = liberty_by_corner.get(corner_name)
            if liberty is None:
                continue

            if isinstance(rcx_corner_names, str):
                rcx_corner_names = [rcx_corner_names]
            if not isinstance(rcx_corner_names, list):
                continue

            for rcx_corner_name in rcx_corner_names:
                if not isinstance(rcx_corner_name, str):
                    continue
                artifact_dir = sta_artifact_directory(
                    artifact_root,
                    corner_name,
                    liberty.get("temperature"),
                    rcx_corner_name,
                )
                if artifact_dir is None or artifact_dir in seen_paths:
                    continue
                seen_paths.add(artifact_dir)
                report_directories.append(
                    (
                        artifact_dir.relative_to(artifact_root).as_posix(),
                        artifact_dir,
                    )
                )

    return report_directories


def _artifact_paths(workspace: Workspace, root, filename: str) -> list[tuple[str, Path]]:
    directories = configured_sta_artifact_directories(workspace, root)
    return [(corner, artifact_dir / filename) for corner, artifact_dir in directories]


def sta_qor_summary_paths(workspace: Workspace, feature_root) -> list[tuple[str, Path]]:
    return _artifact_paths(workspace, feature_root, STA_QOR_SUMMARY_FILENAME)


def sta_timing_paths_paths(workspace: Workspace, feature_root) -> list[tuple[str, Path]]:
    return _artifact_paths(workspace, feature_root, STA_TIMING_PATHS_FILENAME)


def _is_valid_timing_path_number(value) -> bool:
    return value is None or finite_number(value) is not None


def read_sta_timing_paths(corner: str, path: Path) -> StaTimingPaths | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    data = json_read(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    if data.get("corner") != corner:
        return None
    path_limit = data.get("path_limit")
    if isinstance(path_limit, bool) or not isinstance(path_limit, int) or path_limit < 0:
        return None
    paths = data.get("paths")
    if not isinstance(paths, list):
        return None

    required_strings = (
        "path_id",
        "path_group",
        "start_point",
        "end_point",
        "launch_clock",
        "capture_clock",
        "check_type",
    )
    seen_ids = set()
    valid_paths = []
    for timing_path in paths:
        if not isinstance(timing_path, dict):
            return None
        if timing_path.get("analysis_type") not in ("setup", "hold"):
            return None
        if any(
            not isinstance(timing_path.get(field), str) or not timing_path[field]
            for field in required_strings
        ):
            return None
        path_id = timing_path["path_id"]
        if path_id in seen_ids:
            return None
        seen_ids.add(path_id)
        if not all(
            _is_valid_timing_path_number(timing_path.get(field))
            for field in (
                "slack_ns",
                "arrival_ns",
                "required_ns",
                "cppr_ns",
                "launch_clock_network_delay_ns",
                "capture_clock_network_delay_ns",
            )
        ):
            return None
        if finite_number(timing_path.get("slack_ns")) is None:
            return None
        stages = timing_path.get("stages")
        if not isinstance(stages, list):
            return None
        for stage in stages:
            if not isinstance(stage, dict):
                return None
            if any(
                not isinstance(stage.get(field), str)
                for field in ("kind", "pin", "instance", "cell", "transition")
            ):
                return None
            if not all(
                _is_valid_timing_path_number(stage.get(field))
                for field in ("incremental_delay_ns", "arrival_ns")
            ):
                return None
        valid_paths.append(timing_path)

    return StaTimingPaths(
        corner=corner,
        path=path,
        path_limit=path_limit,
        paths=tuple(valid_paths),
    )


@dataclass(frozen=True)
class StaQorSummary:
    corner: str
    path: Path
    setup_wns: float
    setup_tns: float
    setup_nvp: int
    frequency_mhz: float | None
    hold_wns: float | None
    hold_tns: float | None
    hold_nvp: int | None
    # Design-rule violation counts (max_transition / max_capacitance /
    # max_fanout) from ``design_statistics``; None when the corner does not
    # report them, which must never be read as "no violations".
    max_transition_violations: int | None = None
    max_capacitance_violations: int | None = None
    max_fanout_violations: int | None = None


def _nonnegative_int(value) -> int | None:
    number = finite_number(value)
    if number is None or number < 0:
        return None
    # JSON writers may emit counts as 3.0; only integral values are counts.
    if isinstance(number, float) and not number.is_integer():
        return None
    return int(number)


def read_sta_qor_summary(
    corner: str, path: Path, *, require_hold: bool = True
) -> StaQorSummary | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    data = json_read(path)
    if not isinstance(data, dict) or not isinstance(data.get("path_groups"), list):
        return None

    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    setup = summary.get("setup")
    hold = summary.get("hold")
    if not isinstance(setup, dict):
        return None

    setup_wns = finite_number(setup.get("wns"))
    setup_tns = finite_number(setup.get("tns"))
    setup_nvp = _nonnegative_int(setup.get("nvp"))
    frequency_mhz = finite_number(setup.get("frequency_mhz"))
    hold_wns = finite_number(hold.get("wns")) if isinstance(hold, dict) else None
    hold_tns = finite_number(hold.get("tns")) if isinstance(hold, dict) else None
    hold_nvp = _nonnegative_int(hold.get("nvp")) if isinstance(hold, dict) else None
    design_statistics = data.get("design_statistics")
    if not isinstance(design_statistics, dict):
        design_statistics = {}
    if (
        setup_wns is None
        or setup_tns is None
        or setup_nvp is None
        or (require_hold and (frequency_mhz is None or frequency_mhz <= 0))
        or (require_hold and (hold_wns is None or hold_tns is None or hold_nvp is None))
    ):
        return None

    return StaQorSummary(
        corner=corner,
        path=path,
        setup_wns=setup_wns,
        setup_tns=setup_tns,
        setup_nvp=setup_nvp,
        frequency_mhz=frequency_mhz,
        hold_wns=hold_wns,
        hold_tns=hold_tns,
        hold_nvp=hold_nvp,
        max_transition_violations=_nonnegative_int(design_statistics.get("tran")),
        max_capacitance_violations=_nonnegative_int(design_statistics.get("cap")),
        max_fanout_violations=_nonnegative_int(design_statistics.get("fanout")),
    )
