"""Parsers and alias-based metric lookup for the design-summary report."""

import dataclasses
import math
import re
from pathlib import Path

from chipcompiler.data.artifacts.names import (
    POST_SYNTHESIS_STA_CORNER,
    QOR_SUMMARY_FILENAME,
    STA_POWER_REPORT_FILENAME,
    STA_QOR_REPORT_FILENAME,
)
from chipcompiler.data.artifacts.power import power_report_source_path
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.engine.signoff.report_data import (
    PARAMETERS_STAGE,
    EvidenceProvenanceRecord,
    ParsedPowerMetrics,
    ParsedQorSummaryMetrics,
)
from chipcompiler.utility.json import json_read

# ---------------------------------------------------------------------------
# Small parsers (direct ports)
# ---------------------------------------------------------------------------


def parse_runtime_seconds(runtime) -> float | None:
    if isinstance(runtime, bool):
        return None
    if isinstance(runtime, (int, float)):
        return float(runtime)
    if not isinstance(runtime, str) or not runtime.strip():
        return None
    parts = runtime.split(":")
    try:
        numbers = [float(part.strip()) for part in parts]
    except ValueError:
        return None
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    if len(numbers) == 1:
        return numbers[0]
    return None


def format_duration(seconds: float | None) -> str | None:
    if seconds is None or seconds != seconds or seconds < 0:
        return None
    total = int(round(seconds))
    hrs, mins, secs = total // 3600, (total % 3600) // 60, total % 60
    if hrs > 0:
        return f"{hrs}h {mins}m {secs}s"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


_POWER_PREFIX_TO_MW = {
    "p": 1e-9,
    "n": 1e-6,
    "u": 1e-3,
    "µ": 1e-3,
    "m": 1.0,
    "": 1e3,
    "k": 1e6,
    "M": 1e9,
    "g": 1e12,
}


def _convert_unit_to_mw(val: float, unit_str: str) -> float:
    unit = unit_str.strip()
    if unit[-1:].lower() != "w":
        return val
    prefix = unit[:-1]
    # m (milli) and M (mega) differ only by case; every other prefix is case-folded.
    factor = _POWER_PREFIX_TO_MW.get(prefix if prefix in ("m", "M") else prefix.lower())
    return val * factor if factor is not None else val


_NUM = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_UNIT = r"[pPuUnNmMkKgGµ]?[wW]"


def parse_power_rpt(text: str | None) -> ParsedPowerMetrics:
    parsed = ParsedPowerMetrics()
    if not text:
        return parsed

    voltage = re.search(rf"Global Operating Voltage\s*=\s*({_NUM})", text, re.IGNORECASE)
    if voltage:
        parsed.voltage_v = float(voltage.group(1))

    patterns = (
        ("internal", rf"Cell Internal Power\s*=\s*({_NUM})\s*({_UNIT})"),
        ("switching", rf"Net Switching Power\s*=\s*({_NUM})\s*({_UNIT})"),
        ("dynamic", rf"Total Dynamic Power\s*=\s*({_NUM})\s*({_UNIT})"),
        ("leakage", rf"Cell Leakage Power\s*=\s*({_NUM})\s*({_UNIT})"),
        (
            "total",
            rf"Total\s+{_NUM}\s*{_UNIT}\s+{_NUM}\s*{_UNIT}\s+{_NUM}\s*{_UNIT}\s+"
            rf"({_NUM})\s*({_UNIT})",
        ),
    )
    for field, pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            setattr(
                parsed,
                f"{field}_power_mw" if field != "total" else "total_power_mw",
                _convert_unit_to_mw(float(match.group(1)), match.group(2)),
            )
    if parsed.total_power_mw is None and (
        parsed.dynamic_power_mw is not None or parsed.leakage_power_mw is not None
    ):
        parsed.total_power_mw = round(
            (parsed.dynamic_power_mw or 0) + (parsed.leakage_power_mw or 0), 4
        )
    return parsed


def parse_qor_summary_rpt(text: str | None) -> ParsedQorSummaryMetrics:
    first_clk = None
    saw_summary = False
    for line in (text or "").splitlines():
        if line.lstrip().startswith("Summary"):
            saw_summary = True
        parts = line.split()
        if len(parts) < 8 or (parts[0] != "Summary" and not parts[0].startswith("clk")):
            continue
        try:
            wns, tns, nvp = map(float, parts[1:4])
            freq = None if parts[4] == "~" else float(parts[4].lower().removesuffix("mhz"))
            hold_wns, hold_tns, hold_nvp = map(float, parts[5:8])
        except ValueError:
            continue
        if not all(map(math.isfinite, (wns, tns, nvp, hold_wns, hold_tns, hold_nvp))):
            continue
        if freq is not None and (not math.isfinite(freq) or freq <= 0):
            continue
        parsed = ParsedQorSummaryMetrics(wns, tns, nvp, freq, hold_wns, hold_tns, hold_nvp)
        if parts[0] == "Summary":
            return parsed
        if first_clk is None:
            first_clk = parsed
    if not saw_summary and first_clk is not None:
        return first_clk
    return ParsedQorSummaryMetrics()


# ---------------------------------------------------------------------------
# Alias-based metric lookup (port of findMetricInRecord + queryMetric)
# ---------------------------------------------------------------------------


def _is_record(val) -> bool:
    return isinstance(val, dict)


def _norm_key(key: str) -> str:
    return re.sub(r"[\s_-]", "", key.lower())


def _owner_corner_from(owners: list[dict], corner_keys: tuple[str, ...]) -> str | None:
    for owner in reversed(owners):
        for key in corner_keys:
            val = owner.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def is_postsyn_corner(name: object) -> bool:
    """Match both canonical lowercase ('post_synthesis') and display ('POST_SYNTHESIS') keys."""
    return isinstance(name, str) and name.casefold() == POST_SYNTHESIS_STA_CORNER.casefold()


def _is_excluded_owner(
    owners: list[dict],
    value: object,
    corner_keys: tuple[str, ...],
    excluded_corners: frozenset[str] = frozenset(),
    *,
    exclude_postsyn: bool = True,
) -> bool:
    if not exclude_postsyn and not excluded_corners:
        return False
    chain = [*owners, value] if _is_record(value) else owners
    owner = _owner_corner_from(chain, corner_keys)
    return (exclude_postsyn and is_postsyn_corner(owner)) or (
        owner is not None and owner in excluded_corners
    )


def _get_nested_value(
    obj: dict,
    path_str: str,
    *,
    exclude_postsyn: bool = False,
    corner_keys: tuple[str, ...] = ("corner",),
    excluded_corners: frozenset[str] = frozenset(),
):
    current = obj
    visited: list[dict] = []
    for part in path_str.split("."):
        if not _is_record(current):
            return None
        visited.append(current)
        if part in current and current[part] is not None:
            current = current[part]
            continue
        norm_part = _norm_key(part)
        for key in current:
            if _norm_key(key) == norm_part:
                current = current[key]
                break
        else:
            return None
    if _is_excluded_owner(
        visited, current, corner_keys, excluded_corners, exclude_postsyn=exclude_postsyn
    ):
        return None
    return current


def _find_metric_in_record(
    metrics_record,
    aliases,
    stage_name,
    *,
    exclude_postsyn: bool = False,
    corner_keys: tuple[str, ...] = ("corner",),
    skip_subkeys: frozenset[str] = frozenset(),
    excluded_corners: frozenset[str] = frozenset(),
):
    records = (
        [r for r in metrics_record if _is_record(r)]
        if isinstance(metrics_record, list)
        else ([metrics_record] if _is_record(metrics_record) else [])
    )
    if not records:
        return None

    def _excluded(owners: list[dict], value: object) -> bool:
        return _is_excluded_owner(
            owners, value, corner_keys, excluded_corners, exclude_postsyn=exclude_postsyn
        )

    for rec in records:
        metrics = rec.get("metrics")
        if isinstance(metrics, list):  # schema 3 array format
            for item in metrics:
                if not _is_record(item) or _excluded([rec, item], item.get("value")):
                    continue
                item_id = _norm_key(item.get("id", "") or "")
                display_name = _norm_key(item.get("display_name", "") or "")
                for alias in aliases:
                    norm_alias = _norm_key(alias)
                    if (item_id == norm_alias or display_name == norm_alias) and item.get(
                        "value"
                    ) is not None:
                        return item, item.get("id") or alias, stage_name

    for alias in aliases:  # direct root keys
        for rec in records:
            raw = rec.get(alias)
            if raw is None or _excluded([rec], raw):
                continue
            return raw, alias, stage_name

    for alias in aliases:  # dotted paths
        if "." in alias:
            for rec in records:
                nested = _get_nested_value(
                    rec,
                    alias,
                    exclude_postsyn=exclude_postsyn,
                    corner_keys=corner_keys,
                    excluded_corners=excluded_corners,
                )
                if nested is not None:
                    return nested, alias, stage_name

    for rec in records:
        for key, val in rec.items():  # one-level nested objects
            if _norm_key(key) in skip_subkeys or not _is_record(val):
                continue
            if (exclude_postsyn and is_postsyn_corner(key)) or key in excluded_corners:
                continue
            for alias in aliases:
                raw = val.get(alias)
                if raw is None or _excluded([rec, val], raw):
                    continue
                return raw, f"{key}.{alias}", stage_name

    for alias in aliases:  # normalized root keys
        norm_alias = _norm_key(alias)
        for rec in records:
            for key, val in rec.items():
                if _norm_key(key) != norm_alias or val is None or _excluded([rec], val):
                    continue
                return val, key, stage_name

    return None


def _report_number(raw, key, metric, schema_version=None):
    """Normalize measured areas and utilization before recording their provenance."""
    value = _parse_number(raw)
    if value is None:
        return None
    unit = str(raw.get("unit") or "").lower() if _is_record(raw) else ""
    # Historical unversioned metric arrays used display units even for iDB keys.
    legacy = not unit and schema_version is None and _is_record(raw) and "id" in raw
    if metric in (
        "Core Utilization",
        "Die Utilization",
        "Effective Cell Density",
        "Core Physical Occupancy",
        "Die Physical Occupancy",
    ):
        if unit in ("%", "percent", "pct") or (not unit and key.endswith("_pct")):
            return value
        if unit == "ratio" or (
            not legacy
            and (
                metric != "Core Utilization"
                or key in ("Design Layout.core_usage", "core_utilization")
            )
        ):
            return round(value * 100, 2)
        # Older, untyped utilization aliases carried either a fraction or a percentage.
        return round(value * 100, 2) if 0 < value <= 1 else value
    if metric in ("Die Area", "Core Area"):
        if unit in ("mm2", "mm^2", "mm²") or (not unit and key.endswith("_mm2")):
            return value * 1e6
        if (
            unit
            or key.endswith(("_um2", "_um"))
            or (not legacy and key.startswith("Design Layout."))
        ):
            return value
        return value * 1e6 if value < 100 else value
    return value


def _parse_number(val) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if _is_record(val) and "value" in val:
        return _parse_number(val["value"])
    if isinstance(val, str) and val.strip():
        try:
            return float(val.replace(",", "").strip())
        except ValueError:
            return None
    return None


class StepMetricStore:
    """Merged per-stage metric payloads with provenance-tracking queries."""

    def __init__(self) -> None:
        self._stages: dict[str, dict] = {}
        self._sources: dict[str, list[dict]] = {}

    def add(self, stage: str, payload: dict) -> None:
        if not _is_record(payload):
            return
        self._stages.setdefault(stage, {}).update(payload)
        self._sources.setdefault(stage, []).append(payload)

    def stage(self, name: str) -> dict | None:
        return self._stages.get(name)

    def query(
        self,
        category,
        display_name,
        stage_priority,
        aliases,
        unit="",
        provenance=None,
        *,
        exclude_postsyn: bool = False,
        corner_keys: tuple[str, ...] = ("corner",),
        skip_subkeys: frozenset[str] = frozenset(),
        excluded_corners: frozenset[str] = frozenset(),
    ):
        """Return (value, stage, source_key); falls back to parameters."""
        for stage in stage_priority:
            step_data = self._stages.get(stage)
            if not step_data:
                continue
            target = (
                list(reversed(self._sources.get(stage) or [step_data]))
                if exclude_postsyn or excluded_corners
                else step_data
            )
            finding = _find_metric_in_record(
                target,
                aliases,
                stage,
                exclude_postsyn=exclude_postsyn,
                corner_keys=corner_keys,
                skip_subkeys=skip_subkeys,
                excluded_corners=excluded_corners,
            )
            if finding is not None:
                number = _report_number(
                    finding[0], finding[1], display_name, step_data.get("schema_version")
                )
                if number is not None:
                    if provenance is not None:
                        provenance.append(
                            EvidenceProvenanceRecord(
                                category=category,
                                metric=display_name,
                                value=number,
                                unit=unit,
                                status="VERIFIED",
                                stage=finding[2],
                                corner=None,
                                tool=stage,
                                source_metric_id=finding[1],
                                run_id=self.run_id or "run_latest",
                                timestamp=self.timestamp,
                            )
                        )
                    return number, finding[2], finding[1]
        return None, "", ""

    run_id: str | None = None
    timestamp: str = ""


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _first_str(*candidates):
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _query(
    store,
    params,
    provenance,
    category,
    display_name,
    stage_priority,
    aliases,
    unit="",
    *,
    exclude_postsyn: bool = False,
    corner_keys: tuple[str, ...] = ("corner",),
):
    """queryMetric: stage sweep, then parameter fallback (CONFIGURED)."""
    value, stage, source_key = store.query(
        category,
        display_name,
        stage_priority,
        aliases,
        unit,
        provenance,
        exclude_postsyn=exclude_postsyn,
        corner_keys=corner_keys,
    )
    # A configured floorplan target is not a measured utilization.
    if value is not None or (category == "Physical" and unit == "%"):
        return value, stage, source_key
    for alias in aliases:
        if _is_record(params) and params.get(alias) is not None:
            if exclude_postsyn and _is_excluded_owner([params], params[alias], corner_keys):
                continue
            number = _report_number(params[alias], alias, display_name)
            if number is not None:
                if provenance is not None:
                    provenance.append(
                        EvidenceProvenanceRecord(
                            category=category,
                            metric=display_name,
                            value=number,
                            unit=unit,
                            status="CONFIGURED",
                            stage=PARAMETERS_STAGE,
                            corner=None,
                            tool="Configuration",
                            source_metric_id=alias,
                            run_id=store.run_id or "run_latest",
                            timestamp=store.timestamp,
                        )
                    )
                return number, PARAMETERS_STAGE, alias
    return None, "", ""


def _parse_corner_attributes(name: str):
    process = temperature = voltage = rc_corner = None
    for part in re.split(r"[/_]", name):
        trimmed = part.strip()
        if re.fullmatch(r"(?i)MAX|MIN|ML|TYP|WCL|ss|ff|tt|fs|sf", trimmed):
            process = trimmed.upper()
        temp_match = re.match(r"(?i)^(?:m(\d+)|(-?\d+)C?)$", trimmed)
        if temp_match:
            temperature = (
                -float(temp_match.group(1)) if temp_match.group(1) else float(temp_match.group(2))
            )
        volt_match = re.search(r"(?i)(\d+)v(\d+)", trimmed)
        if volt_match:
            voltage = float(f"{volt_match.group(1)}.{volt_match.group(2)}")
        if re.fullmatch(r"(?i)Cworst|RCworst|Cbest|RCbest|TYPICAL|typical|best|worst", trimmed):
            rc_corner = trimmed
    return process, temperature, voltage, rc_corner


# ---------------------------------------------------------------------------
# Workspace collection
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace") if path.is_file() else None
    except OSError:
        return None


def _step_metric_payloads(step_dir: Path) -> list[dict]:
    from chipcompiler.tools.ecc.builder import QOR_METRICS_FILENAME

    payloads = []
    analysis = step_dir / "analysis"

    for name in (QOR_METRICS_FILENAME, QOR_SUMMARY_FILENAME):
        payloads.append(json_read(analysis / name))
    feature = step_dir / "feature"
    for candidate in feature.glob("*.json"):
        payloads.append(json_read(candidate))
    return [payload for payload in payloads if payload]


def _step_has_current_results(flow_states: dict[str, str], step_name: str) -> bool:
    # Inherited steps and workspaces without a ledger have no recorded state.
    return step_name not in flow_states or flow_states[step_name] == StateEnum.Success.value


def _read_sta_corners(workspace, directories: StepDirectories) -> dict[str, dict]:
    from chipcompiler.analysis.qor import sta as sta_qor
    from chipcompiler.tools.ecc.sta_artifacts import read_sta_published_corners

    corners: dict[str, dict] = {}
    feature_root = directories.path(StepEnum.STA) / "feature"
    report_root = directories.path(StepEnum.STA) / "report"
    published = read_sta_published_corners(feature_root)
    corners_to_read = (
        [(f"{corner}/{rc}", feature_root / corner / rc) for corner, rc in published]
        if published is not None
        else sta_qor.configured_sta_artifact_directories(workspace, feature_root)
    )
    for label, feature_dir in corners_to_read:
        payload = json_read(feature_dir / QOR_SUMMARY_FILENAME)
        report_dir = report_root / label
        rpt = parse_qor_summary_rpt(_read_text(report_dir / STA_QOR_REPORT_FILENAME))
        if rpt.wns is not None:
            payload.setdefault("setup_wns", rpt.wns)
            payload.setdefault("setup_tns", rpt.tns)
            payload.setdefault("violating_endpoints_setup", rpt.nvp)
            payload.setdefault("frequency_mhz", rpt.frequency_mhz)
        if rpt.hold_wns is not None:
            payload.setdefault("hold_wns", rpt.hold_wns)
            payload.setdefault("hold_tns", rpt.hold_tns)
            payload.setdefault("violating_endpoints_hold", rpt.hold_nvp)
        if payload:
            corners[label] = payload
    return corners


def _sta_corner_reports(
    workspace, directories: StepDirectories, flow_states: dict[str, str]
) -> tuple[dict, dict | None]:
    """Return STA corner timing plus the dedicated iPW power payload."""
    corners = {}
    if _step_has_current_results(flow_states, StepEnum.STA.value):
        corners = _read_sta_corners(workspace, directories)

    power_payload = None
    if _step_has_current_results(flow_states, StepEnum.POWER_ANALYSIS.value):
        power_path = power_report_source_path(directories.path(StepEnum.POWER_ANALYSIS))
        power_rpt = parse_power_rpt(_read_text(power_path))
        if power_rpt.total_power_mw is not None:
            power_payload = dataclasses.asdict(power_rpt)

    if not corners and _step_has_current_results(flow_states, StepEnum.SYNTHESIS.value):
        # syn_sta-style workspace: post-synthesis STA lives in synthesis_yosys.
        synth_report = directories.path(StepEnum.SYNTHESIS) / "report"
        rpt = parse_qor_summary_rpt(_read_text(synth_report / STA_QOR_REPORT_FILENAME))
        power_rpt = parse_power_rpt(_read_text(synth_report / STA_POWER_REPORT_FILENAME))
        if rpt.wns is not None or power_rpt.total_power_mw is not None:
            corners["POST_SYNTHESIS"] = {
                "setup_wns": rpt.wns,
                "setup_tns": rpt.tns,
                "violating_endpoints_setup": rpt.nvp,
                "frequency_mhz": rpt.frequency_mhz,
                "hold_wns": rpt.hold_wns,
                "hold_tns": rpt.hold_tns,
                "violating_endpoints_hold": rpt.hold_nvp,
            }
            if power_rpt.total_power_mw is not None and power_payload is None:
                power_payload = dataclasses.asdict(power_rpt)
    return corners, power_payload


def collect_workspace_inputs(workspace) -> dict:
    """Walk an ECC workspace (Workspace or duck-typed stand-in) and extract."""
    workspace_root = Path(workspace.directory)
    flow_data = workspace.flow.data if getattr(workspace, "flow", None) else {}
    from chipcompiler.data.flow.document import load_flow_document
    from chipcompiler.data.workspace.config import load_workspace_config

    flow = load_flow_document(workspace_root / "home" / "flow.json") or flow_data
    parameters = getattr(getattr(workspace, "parameters", None), "data", None)
    if not isinstance(parameters, dict):
        try:
            parameters = load_workspace_config(workspace_root)
        except (OSError, ValueError):
            parameters = {}

    steps = flow.get("steps", []) if isinstance(flow, dict) else []
    directories = StepDirectories.from_records(workspace_root, steps)
    flow_states = {
        step["name"]: step.get("state", "")
        for step in steps
        if isinstance(step, dict) and "name" in step
    }
    # Report stages are the flow step names (``placement``, ``sta``).
    step_metrics: dict[str, dict] = {}
    step_metric_sources: dict[str, list[dict]] = {}
    for step_name in directories.reader_step_names():
        if not _step_has_current_results(flow_states, step_name):
            continue
        step_dir = directories.path(step_name)
        if not step_dir.is_dir():
            continue
        payloads = _step_metric_payloads(step_dir)
        merged: dict = {}
        for payload in payloads:
            merged.update(payload)
        if merged:
            step_metrics[step_name] = merged
            step_metric_sources[step_name] = payloads

    corners, power_payload = _sta_corner_reports(workspace, directories, flow_states)
    if power_payload:
        step_metrics.setdefault(StepEnum.POWER_ANALYSIS, {}).update(power_payload)
        step_metric_sources.setdefault(StepEnum.POWER_ANALYSIS, []).append(power_payload)

    from chipcompiler.utility.version import version_payload

    return {
        "design_name": (
            getattr(getattr(workspace, "design", None), "name", "")
            or getattr(workspace, "name", None)
            or parameters.get("design")
            or parameters.get("Design")
        ),
        "workspace_name": getattr(workspace, "name", None),
        "workspace_path": str(workspace_root),
        "pdk": parameters.get("pdk") or parameters.get("PDK"),
        "parameters": parameters,
        "flow": flow,
        "step_metrics": step_metrics,
        "step_metric_sources": step_metric_sources,
        "sta_corner_reports": corners,
        "version_info": version_payload(),
    }
