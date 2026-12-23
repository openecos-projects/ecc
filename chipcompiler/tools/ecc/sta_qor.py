import re
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from chipcompiler.data import StepEnum, Workspace
from chipcompiler.data.workspace.sdc_inputs import clock_frequency
from chipcompiler.data.workspace.sta_liberty import select_liberty_group, validate_liberty_groups
from chipcompiler.utility import JsonObject, JsonReadError, json_read, json_read_strict
from chipcompiler.utility.json import finite_number

# ecc-tools splits each corner's setup report by path type
# (in2out/in2reg/reg2out/reg2reg); hold (timing_min_*) reports stay optional.
STA_REPORT_FILENAMES = (
    "qor_summary.rpt",
    "timing_max_in2out.rpt",
    "timing_max_in2reg.rpt",
    "timing_max_reg2out.rpt",
    "timing_max_reg2reg.rpt",
)
STA_QOR_SUMMARY_FILENAME = "qor_summary.json"
STA_TIMING_PATHS_FILENAME = "timing_paths.json"
# iPW writes power.rpt from the separate power_analysis step, so it is not an
# STA report artifact.
STA_POWER_REPORT_FILENAME = "power.rpt"
STA_POWER_SUMMARY_FILENAME = "power_summary.json"
POST_SYNTHESIS_STA_CORNER = "post_synthesis"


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


@dataclass(frozen=True)
class StaTimingPaths:
    corner: str
    path: Path
    path_limit: int
    paths: tuple[dict, ...]


def target_frequency_record(feature: object, source_path: str) -> dict | None:
    """The configured STA target as a report-only metric with its feature evidence."""
    sdc = JsonObject(feature).get_obj("constraints").get("sdc")
    if not isinstance(sdc, dict) or sdc.get("availability") != "available":
        return None
    try:
        value = clock_frequency(sdc.get("target_frequency_mhz"))
    except ValueError:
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


def temperature_token(temperature) -> str:
    try:
        numeric = float(temperature)
        if numeric.is_integer():
            temperature = int(numeric)
    except (TypeError, ValueError):
        pass
    return str(temperature).replace("-", "m").replace(".", "p")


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


STA_CONFIG_PATH = "config/sta_ecc.json"


@dataclass(frozen=True, slots=True)
class StaSignoffMatrix:
    rows: list[dict]
    error: str | None = None

    def directories(self, root: Path) -> list[tuple[str, Path]]:
        paths = {}
        for row in self.rows:
            directory = sta_artifact_directory(
                root, row["lib_corner"], row["temperature"], row["rcx_corner"]
            )
            assert directory is not None
            paths[directory.relative_to(root).as_posix()] = directory
        return list(paths.items())


def read_signoff_sta_matrix(path: Path) -> StaSignoffMatrix:
    """Read the exported matrix without confusing damaged evidence with legacy no-corner STA."""
    try:
        data = json_read_strict(path)
    except FileNotFoundError:
        if not path.exists() and not path.is_symlink():
            return StaSignoffMatrix([])
        return StaSignoffMatrix([], f"{STA_CONFIG_PATH}: not a regular file")
    except (JsonReadError, OSError, ValueError):
        return StaSignoffMatrix([], f"{STA_CONFIG_PATH}: unreadable or invalid JSON")
    if not isinstance(data, dict):
        return StaSignoffMatrix([], f"{STA_CONFIG_PATH}: expected a JSON object")
    libraries, groups = data.get("liberty", []), data.get("signoff", [])
    invalid = StaSignoffMatrix([], f"{STA_CONFIG_PATH}: invalid liberty or signoff corner matrix")
    if (
        not isinstance(libraries, list)
        or not isinstance(groups, list)
        or (libraries and not groups)
    ):
        return invalid
    for library in libraries:
        if not isinstance(library, dict):
            return invalid
        name = library.get("corner")
        files = library.get("path")
        if (
            not isinstance(name, str)
            or not name.strip()
            or finite_number(library.get("temperature")) is None
            or not isinstance(files, list)
            or not files
            or not all(isinstance(file, str) and file.strip() for file in files)
        ):
            return invalid
    try:
        validate_liberty_groups(libraries)
    except ValueError:
        return invalid
    rows = []
    for group in groups:
        if not isinstance(group, dict) or not group:
            return invalid
        for name, corners in group.items():
            if isinstance(corners, str):
                corners = [corners]
            if not isinstance(corners, list) or not corners:
                return invalid
            for corner in corners:
                if not isinstance(corner, str) or not corner.strip():
                    return invalid
                try:
                    library = select_liberty_group(libraries, name, corner)
                except ValueError:
                    return invalid
                if library is None:
                    return invalid
                rows.append(
                    {
                        "lib_corner": name,
                        "temperature": library["temperature"],
                        "rcx_corner": corner,
                    }
                )
    return StaSignoffMatrix(rows)


def configured_sta_artifact_directories(workspace: Workspace, root) -> list[tuple[str, Path]]:
    workspace_config = getattr(workspace, "config", {})
    workspace_config = workspace_config if isinstance(workspace_config, dict) else {}
    config = workspace_config.get(StepEnum.STA.value)
    artifact_root = _artifact_root(root)
    if not config or artifact_root is None:
        return []
    return read_signoff_sta_matrix(Path(config)).directories(artifact_root)


def _artifact_paths(workspace: Workspace, root, filename: str) -> list[tuple[str, Path]]:
    directories = configured_sta_artifact_directories(workspace, root)
    return [(corner, artifact_dir / filename) for corner, artifact_dir in directories]


def sta_qor_summary_paths(workspace: Workspace, feature_root) -> list[tuple[str, Path]]:
    return _artifact_paths(workspace, feature_root, STA_QOR_SUMMARY_FILENAME)


def sta_timing_paths_paths(workspace: Workspace, feature_root) -> list[tuple[str, Path]]:
    return _artifact_paths(workspace, feature_root, STA_TIMING_PATHS_FILENAME)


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

    return parse_sta_qor_summary(corner, path, json_read(path), require_hold=require_hold)


def parse_sta_qor_summary(
    corner: str, path: Path, data: dict, *, require_hold: bool = True
) -> StaQorSummary | None:
    """Validate a single snapshot, including when classifying incomplete hold evidence."""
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
class StaPowerSummary:
    path: Path
    internal_uw: float
    switching_uw: float
    dynamic_uw: float
    leakage_uw: float


# iSTA picks the unit by magnitude for each summary line (pW/nW/uW/mW/W).
POWER_UNIT_TO_UW = {
    "pW": 1e-6,
    "nW": 1e-3,
    "uW": 1.0,
    "mW": 1e3,
    "W": 1e6,
}

_POWER_SUMMARY_PATTERN = re.compile(
    r"^(Cell Internal Power|Net Switching Power|Total Dynamic Power|Cell Leakage Power)"
    r"\s*=\s*(\S+)\s+(pW|nW|uW|mW|W)\s*$"
)


def _power_value_uw(number_text: str, unit: str) -> float | None:
    try:
        value = float(number_text)
    except ValueError:
        return None
    if not isfinite(value) or value < 0:
        return None
    return value * POWER_UNIT_TO_UW[unit]


def read_sta_power_summary(path: Path) -> StaPowerSummary | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None

    values = {}
    for line in lines:
        match = _POWER_SUMMARY_PATTERN.match(line.strip())
        if match is None:
            continue
        label, number_text, unit = match.groups()
        value_uw = _power_value_uw(number_text, unit)
        if value_uw is None or label in values:
            return None
        values[label] = value_uw

    try:
        return StaPowerSummary(
            path=path,
            internal_uw=values["Cell Internal Power"],
            switching_uw=values["Net Switching Power"],
            dynamic_uw=values["Total Dynamic Power"],
            leakage_uw=values["Cell Leakage Power"],
        )
    except KeyError:
        return None


_STA_POWER_SUMMARY_FIELDS = ("internal_uw", "switching_uw", "dynamic_uw", "leakage_uw")


def sta_power_summary_payload(summary: StaPowerSummary) -> dict:
    return {
        "schema_version": 1,
        "internal_uw": summary.internal_uw,
        "switching_uw": summary.switching_uw,
        "dynamic_uw": summary.dynamic_uw,
        "leakage_uw": summary.leakage_uw,
    }


def _power_summary_from_payload(data: dict, path: Path) -> StaPowerSummary | None:
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None

    values = {}
    for field in _STA_POWER_SUMMARY_FIELDS:
        value = finite_number(data.get(field))
        if value is None or value < 0:
            return None
        values[field] = value

    return StaPowerSummary(path=path, **values)


def read_sta_power_summary_json(path: Path) -> StaPowerSummary | None:
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    return _power_summary_from_payload(json_read(path), path)


def read_power_step_summary_json(path: Path) -> StaPowerSummary | None:
    """Read the canonical merged power_analysis step artifact."""
    if not path.is_file() or path.stat().st_size <= 0:
        return None

    data = json_read(path)
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("step") != StepEnum.POWER_ANALYSIS.value
    ):
        return None

    power_summary = data.get("power_summary")
    if not isinstance(power_summary, dict):
        return None
    return _power_summary_from_payload(power_summary, path)
