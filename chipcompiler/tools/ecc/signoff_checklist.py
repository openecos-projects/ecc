"""Current-output signoff checklist construction.

QoR owns chip-quality gate calculations. This module only references those
gate results and owns the separate flow, artifact, and provenance checks needed
to assemble a signoff package.
"""

import re
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from chipcompiler.analysis.qor.gate_catalog import QOR_STEP_GATE_IDS, step_gate_policy
from chipcompiler.analysis.qor.summary_contract import summary_gates
from chipcompiler.data import (
    ADVISORY_FLOW_STEPS,
    POST_HARDEN_STEPS,
    Checklist,
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    EccOutput,
    SkippableStepEnum,
    StateEnum,
    StepEnum,
    Workspace,
    WorkspaceStep,
    inserted_step_kind,
    workspace_checklist_path,
)
from chipcompiler.data.checklist import CHECKLIST_FILENAME
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import FLOW_STEP_POLICIES, FlowStepCategory
from chipcompiler.tools.ecc.antenna import (
    antenna_coverage,
    antenna_diagnostics,
    read_antenna_check,
)
from chipcompiler.tools.ecc.builder import QOR_SUMMARY_FILENAME
from chipcompiler.tools.ecc.checklist_render import render_checklist
from chipcompiler.tools.ecc.emir_checklist import emir_checklist_items
from chipcompiler.tools.ecc.gds_merge import (
    harden_gds_merge_item,
    reconcile_harden_gds_merge_items,
)
from chipcompiler.tools.ecc.lec_gates import (
    inserted_lec_results as _inserted_lec_results,
)
from chipcompiler.tools.ecc.lec_gates import (
    latest_pnr_output as _latest_pnr_output,
)
from chipcompiler.tools.ecc.lec_gates import (
    requires_post_route_lec as _requires_post_route_lec,
)
from chipcompiler.tools.ecc.power_artifacts import power_step_path
from chipcompiler.tools.ecc.sta_qor import (
    STA_QOR_SUMMARY_FILENAME,
    STA_REPORT_FILENAMES,
    STA_TIMING_PATHS_FILENAME,
    configured_sta_artifact_directories,
    read_sta_qor_summary,
    read_sta_timing_paths,
)
from chipcompiler.utility import json_read
from chipcompiler.utility.filelist import resolve_initial_rtl

if TYPE_CHECKING:
    from chipcompiler.engine.signoff.final_gds import FinalGdsVerdict
    from chipcompiler.engine.signoff.freshness import SignoffFreshnessVerdict
    from chipcompiler.engine.signoff.lineage import SignoffLineageContext
    from chipcompiler.engine.signoff.qor_truth import SignoffQorTruth

_REQUIRED_FLOW_STEPS = (
    StepEnum.ROUTING.value,
    StepEnum.DRC.value,
    StepEnum.LVS.value,
    StepEnum.FILLER.value,
    SkippableStepEnum.POST_ROUTE_LEC.value,
    StepEnum.RCX.value,
    StepEnum.STA.value,
    StepEnum.HARDEN.value,
)

_CONFIG_FILENAMES = {
    "db": "db_ecc.json",
    StepEnum.RCX.value: "rcx_ecc.json",
    StepEnum.STA.value: "sta_ecc.json",
}


def _path_text(workspace: Workspace, path: Path | str | None) -> str:
    if not path:
        return ""
    value = Path(path)
    try:
        return value.relative_to(workspace.directory).as_posix()
    except ValueError:
        return str(value)


def _step_directory(step: WorkspaceStep) -> Path:
    directory = getattr(step, "directory", None)
    if directory:
        return Path(directory)
    checklist_path = step.checklist.path
    if checklist_path:
        return Path(checklist_path).parent
    return Path(".")


def _step_report_path(step: WorkspaceStep) -> Path:
    report_path = getattr(getattr(step, "report", None), "step", None)
    if report_path:
        return Path(report_path)
    report_dir = getattr(getattr(step, "report", None), "dir", None)
    return Path(report_dir or _step_directory(step) / "report") / f"{step.name}.rpt"


def _file_state(path: Path | str | None) -> tuple[str, str]:
    if not path:
        return "unavailable", "No current output path is configured."
    value = Path(path)
    if not value.is_file():
        return "failed", "Required file is missing."
    if value.stat().st_size <= 0:
        return "failed", "Required file is empty."
    return "pass", "Current output is present and non-empty."


def _item(
    *,
    item_id: str,
    step: str,
    category: str,
    owner: str,
    policy: str,
    state: str,
    title: str,
    summary: str,
    source: dict | None = None,
    evidence: list[dict] | None = None,
) -> dict:
    return ChecklistItem(
        id=item_id,
        step=step,
        category=category,
        owner=CheckOwner(owner),
        policy=CheckPolicy(policy),
        state=CheckState(state),
        title=title,
        summary=summary,
        source=source or {},
        evidence=evidence or [],
    ).to_record()


def _prefixed_evidence(
    step_directory: str, evidence: list, step_directories: list[str]
) -> list[dict]:
    result = []
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        path = item.get("path")
        is_workspace_step_path = isinstance(path, str) and any(
            path == directory or path.startswith(directory + "/") for directory in step_directories
        )
        if (
            isinstance(path, str)
            and path
            and not is_workspace_step_path
            and not path.startswith(step_directory + "/")
        ):
            item["path"] = f"{step_directory}/{path}"
        result.append(item)
    return result


def _gate_summary(gate: dict) -> str:
    facts = []
    for metric in gate.get("metrics", []):
        if not isinstance(metric, dict):
            continue
        metric_id = metric.get("id")
        if not isinstance(metric_id, str):
            continue
        facts.append(
            f"{metric_id}={metric.get('actual')} "
            f"(required {metric.get('operator')} {metric.get('expected')})"
        )
    return "; ".join(facts) or "QoR gate has no current metric evidence."


def _expected_quality_gate_ids(
    workspace: Workspace, step_name: str, catalog_gate_ids=None
) -> tuple[str, ...]:
    gate_ids = catalog_gate_ids or QOR_STEP_GATE_IDS.get(step_name, ())
    if step_name != StepEnum.HARDEN.value:
        return gate_ids

    parameters = getattr(getattr(workspace, "parameters", None), "data", {})
    mpc = parameters.get("mpc") if isinstance(parameters, dict) else None
    core_template = mpc.get("core_template") if isinstance(mpc, dict) else None
    return gate_ids if isinstance(core_template, dict) else ()


def _quality_gate_items_from_summary(
    workspace: Workspace,
    step_name: str,
    step_directory: Path,
    summary_path: Path,
    gate_ids=None,
) -> list[dict]:
    expected_gate_ids = _expected_quality_gate_ids(workspace, step_name, gate_ids)
    if not expected_gate_ids:
        return []
    step_directory_text = _path_text(workspace, step_directory)
    summary = json_read(summary_path)
    gates = {
        gate.get("id"): gate for gate in summary_gates(summary) if isinstance(gate.get("id"), str)
    }
    result = []
    for gate_id in expected_gate_ids:
        gate = gates.get(gate_id)
        if gate is None:
            result.append(
                _item(
                    item_id=f"quality.{gate_id.removeprefix('qor.')}",
                    step=step_name,
                    category="quality_gate",
                    owner="qor",
                    policy=step_gate_policy(gate_id, "unavailable"),
                    state="unavailable",
                    title=gate_id,
                    summary="Current QoR gate is unavailable; rerun analysis for this step.",
                    source={
                        "kind": "qor_gate",
                        "path": _path_text(workspace, summary_path),
                        "gate_id": gate_id,
                    },
                )
            )
            continue
        state = gate.get("state")
        state = state if state in {"pass", "failed", "unavailable"} else "unavailable"
        result.append(
            _item(
                item_id=f"quality.{gate_id.removeprefix('qor.')}",
                step=step_name,
                category="quality_gate",
                owner="qor",
                policy=step_gate_policy(gate_id, state, blocking=bool(gate.get("blocking", True))),
                state=state,
                title=str(gate.get("title") or gate_id),
                summary=_gate_summary(gate),
                source={
                    "kind": "qor_gate",
                    "path": _path_text(workspace, summary_path),
                    "gate_id": gate_id,
                },
                evidence=_prefixed_evidence(
                    step_directory_text,
                    gate.get("evidence", []),
                    StepDirectories.of(workspace).scan_names(),
                ),
            )
        )
    return result


def _quality_gate_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    step_directory = _step_directory(step)
    summary_path = step.analysis.qor_summary
    return _quality_gate_items_from_summary(
        workspace,
        step.name,
        step_directory,
        Path(summary_path) if summary_path else step_directory / "analysis" / QOR_SUMMARY_FILENAME,
    )


def _antenna_coverage_item(workspace: Workspace, step: WorkspaceStep) -> dict:
    """Zero-coverage or dropped-geometry antenna checks warn, never pass silently."""
    step_json = getattr(step.feature, "step", None)
    block = read_antenna_check(step_json)
    verified, message = antenna_coverage(block)
    has_diags = bool(antenna_diagnostics(block))
    return _item(
        item_id="quality.antenna.coverage",
        step=step.name,
        category="quality",
        owner="checklist",
        policy="warn",
        state="pass" if verified and not has_diags else "warning",
        title="Antenna check coverage",
        summary=message,
        source={"kind": "feature", "path": _path_text(workspace, step_json)},
        evidence=[{"kind": "feature", "path": _path_text(workspace, step_json)}],
    )


def _manual_macro_placement_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    from chipcompiler.data.workspace.macro_location import (
        manual_macro_location_ready,
        manual_placement_required,
    )

    if not manual_placement_required(workspace):
        return []
    ready = manual_macro_location_ready(workspace)
    macro_location = workspace.config.get("macro_location", "config/macro_location.tcl")
    return [
        _item(
            item_id="manual.macro.placement.required",
            step=step.name,
            category="gate",
            owner="checklist",
            policy="block",
            state="pass" if ready else "failed",
            title="Manual macro placement",
            summary=(
                "Manual macro placements are configured and ready."
                if ready
                else (
                    "macro.manual_placement is enabled, but macro.placements and "
                    f"{macro_location} are not ready. Place macros in Chip Viewer or run "
                    "`ecc macro`, then rerun macro_placement."
                )
            ),
        )
    ]


def _builds_design(step_name: str) -> bool:
    """Whether *step_name* is a flow step that builds the design for the next step.

    Design-building steps (category PNR) declare the design data they need;
    utility steps outside the flow chain declare none. LEC compares netlists
    and hands no design on.
    """
    kind = inserted_step_kind(step_name) or step_name
    policy = FLOW_STEP_POLICIES.get(kind)
    return (
        kind != StepEnum.LEC.value
        and policy is not None
        and policy.category is FlowStepCategory.PNR
        and bool(policy.requires)
    )


def _design_output_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    """The declared DEF and netlist that a design-building step hands to the next step."""
    outputs = (
        ("def", "Output DEF", step.output.def_),
        ("verilog", "Output netlist", step.output.verilog),
    )
    return _artifact_items(workspace, step, [output for output in outputs if output[2]])


def _emir_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    """Whether the EMIR run used foundry technology data and full supply mapping.

    EMIR is advisory; its numbers are signoff-grade only with a real
    technology file and verified full PG supply mapping from a completed run.
    Placeholder technology data, exploratory unmapped-PG mode, and failed or
    unverified runs are surfaced here instead of passing silently.
    """
    from chipcompiler.tools.ecc.emir import technology_is_synthetic
    from chipcompiler.tools.ecc.emir_artifacts import read_supply_coverage

    config_path = workspace.config.get(StepEnum.EMIR.value)
    config = json_read(config_path) if config_path else {}
    technology = config.get("technology_file_path")
    synthetic = technology_is_synthetic(technology)
    exploratory = bool(config.get("allow_unmapped_pg_pins"))

    rows = workspace.flow.steps() if workspace.flow else []
    emir_succeeded = any(
        row.get("name") == step.name and row.get("state") == StateEnum.Success.value for row in rows
    )
    report_dir = getattr(getattr(step, "report", None), "dir", None)
    coverage_path = Path(report_dir or (_step_directory(step) / "report")) / "supply_coverage.rpt"
    supply_source: dict[str, str] = {"kind": "config", "path": _path_text(workspace, config_path)}
    supply_evidence: list[dict] = []

    if not config:
        technology_state = supply_state = "unavailable"
        supply_summary = "EMIR configuration is unavailable; supply coverage is unknown."
    else:
        technology_state = "warning" if synthetic else ("pass" if technology else "unavailable")
        if exploratory:
            supply_state = "warning"
            supply_summary = (
                "Exploratory mode allows unmapped PG pins; see supply_coverage.rpt for "
                "omitted currents."
            )
            if emir_succeeded and coverage_path.is_file():
                supply_source = {"kind": "file", "path": _path_text(workspace, coverage_path)}
                supply_evidence = [{"kind": "file", "path": _path_text(workspace, coverage_path)}]
        elif not emir_succeeded:
            supply_state = "unavailable"
            supply_summary = "EMIR has not completed successfully; supply coverage is unverified."
        elif not coverage_path.is_file():
            supply_state = "unavailable"
            supply_summary = (
                "EMIR completed without supply_coverage.rpt; supply coverage is unverified."
            )
        else:
            coverage = read_supply_coverage(coverage_path, allow_unmapped=False)
            supply_source = {"kind": "file", "path": _path_text(workspace, coverage_path)}
            supply_evidence = [{"kind": "file", "path": _path_text(workspace, coverage_path)}]
            missing_rails = coverage["supplies_without_both_contacts"]
            unmapped_power = coverage["unmapped_power_current_a"]
            unmapped_ground = coverage["unmapped_ground_current_a"]
            incomplete_power = coverage["incomplete_supply_power_w"]
            if coverage["allow_unmapped_pg_pins"]:
                supply_state = "warning"
                supply_summary = (
                    "Exploratory mode allows unmapped PG pins; see supply_coverage.rpt for "
                    "omitted currents."
                )
            elif (
                missing_rails is None
                or unmapped_power is None
                or unmapped_ground is None
                or incomplete_power is None
            ):
                supply_state = "unavailable"
                supply_summary = "supply_coverage.rpt is incomplete; supply coverage is unverified."
            elif (
                missing_rails > 0
                or unmapped_power > 0.0
                or unmapped_ground > 0.0
                or incomplete_power > 0.0
            ):
                supply_state = "warning"
                supply_summary = (
                    f"{missing_rails} supply rail(s) lack both contacts; see "
                    "supply_coverage.rpt for omitted currents."
                )
            else:
                supply_state = "pass"
                supply_summary = (
                    "EMIR completed with every explicit PG supply mapped to power and "
                    "return contacts."
                )

    return [
        _item(
            item_id="quality.emir.technology",
            step=step.name,
            category="quality",
            owner="checklist",
            policy="warn",
            state=technology_state,
            title="EMIR technology data",
            summary=(
                "EMIR uses the packaged placeholder technology file; its IR/EM numbers "
                "are not foundry signoff data."
                if synthetic
                else (
                    "EMIR uses a configured technology file with foundry data."
                    if technology_state == "pass"
                    else "No EMIR technology file is configured; the analysis data "
                    "source is unknown."
                )
            ),
            source={"kind": "config", "path": _path_text(workspace, config_path)},
        ),
        _item(
            item_id="quality.emir.supply_coverage",
            step=step.name,
            category="quality",
            owner="checklist",
            policy="warn",
            state=supply_state,
            title="EMIR supply coverage",
            summary=supply_summary,
            source=supply_source,
            evidence=supply_evidence,
        ),
    ]


def _timing_repair_items(workspace: Workspace) -> list[dict]:
    """The setup/hold repair this step owns and whether the hold pass is armed.

    Timing-closure repair belongs to the timing optimization step
    (``gate_catalog.GATE_REPAIR_OWNERS``): the Sizer's setup pass runs always
    and its FF hold repair pass runs only when the STA contract declares
    MIN/FF Liberty. An unarmed hold pass is surfaced here, never skipped
    silently.
    """
    from chipcompiler.tools.ecc_sizer.builder import min_corner_libs

    sta_config = workspace.config.get(StepEnum.STA.value)
    hold_armed = bool(min_corner_libs(workspace))
    step_name = SkippableStepEnum.TIMING_OPT.value
    return [
        _item(
            item_id="quality.timing_opt.repair_owner",
            step=step_name,
            category="quality",
            owner="checklist",
            policy="warn",
            state="pass",
            title="Setup/hold repair owner",
            summary=(
                "This step owns setup and hold repair (the Sizer passes run before "
                "routing); a violation that survives routing is repaired by rerunning "
                "from this step with adjusted timing_opt parameters."
            ),
        ),
        _item(
            item_id="quality.timing_opt.hold_repair",
            step=step_name,
            category="quality",
            owner="checklist",
            policy="warn",
            state="pass" if hold_armed else "warning",
            title="FF hold repair armed",
            summary=(
                "FF hold repair runs against the declared MIN/FF Liberty set."
                if hold_armed
                else "FF hold repair does not run: the STA contract declares no MIN/FF Liberty."
            ),
            source={"kind": "config", "path": _path_text(workspace, sta_config)},
        ),
    ]


def _antenna_repair_item(workspace: Workspace, step: WorkspaceStep) -> dict:
    """Whether the filler step's antenna repair ran and recorded its result.

    Repair runs before the signoff checkers so they verify the repaired
    layout; a run without a recorded result leaves whatever violations the
    antenna check then reports.
    """
    from .artifact_resolvers import resolve_antenna_repair_step

    data_dir = step.data.workdir_for(step.name)
    root = step.directory or (data_dir.parents[1] if data_dir else None)
    repair_json = resolve_antenna_repair_step(root) if root else None
    repaired = repair_json is not None and repair_json.is_file()
    return _item(
        item_id="quality.antenna.repair",
        step=step.name,
        category="quality",
        owner="checklist",
        policy="warn",
        state="pass" if repaired else "warning",
        title="Antenna repair",
        summary=(
            "Antenna diodes and stubs were inserted before the signoff checkers ran."
            if repaired
            else "Antenna repair did not record a result; the antenna check reports "
            "the remaining violations."
        ),
        source={"kind": "output", "path": _path_text(workspace, repair_json)},
    )


def _step_artifact_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    if step.name == StepEnum.MACRO_PLACEMENT.value:
        return [
            *_manual_macro_placement_items(workspace, step),
            *_design_output_items(workspace, step),
        ]
    if step.name == StepEnum.HARDEN.value:
        output = step.output if isinstance(step.output, EccOutput) else EccOutput()
        gds = output.gds
        artifacts = (
            ("gds", "Harden GDS", gds),
            ("lef", "Harden LEF", output.lef),
            ("lib", "Harden LIB", output.lib),
        )
        items = _artifact_items(workspace, step, artifacts)
        if gds and Path(gds).is_file():
            merge_item = harden_gds_merge_item(Path(gds), _path_text(workspace, gds))
            if merge_item is not None:
                items.append(merge_item)
        return items
    elif step.name == StepEnum.LVS.value:
        artifacts = (
            ("def", "LVS DEF", getattr(step.output, "def_", None)),
            ("verilog", "LVS Verilog", getattr(step.output, "verilog", None)),
            (
                "gds",
                "LVS source GDS",
                _latest_pnr_output(workspace, ".gds") or getattr(step.output, "gds", None),
            ),
            ("report", "LVS report", getattr(step.report, "step", None)),
            ("json", "LVS JSON", getattr(step.feature, "step", None)),
        )
    elif step.name == StepEnum.RCX.value:
        spefs = getattr(step.output, "spef", []) or []
        files = [Path(path) for path in spefs] if isinstance(spefs, list) else []
        if step.output.dir:
            from .spef_io import published_spefs, spef_logical_stem

            found = published_spefs(Path(step.output.dir))
            files = list({spef_logical_stem(p): p for p in (*files, *found)}.values())
        state = (
            "pass" if files and all(_file_state(path)[0] == "pass" for path in files) else "failed"
        )
        return [
            _item(
                item_id="artifact.rcx.spef_outputs",
                step=step.name,
                category="artifact",
                owner="checklist",
                policy="block",
                state=state,
                title="RCX SPEF outputs",
                summary=(
                    f"{len(files)} current SPEF output files are present."
                    if state == "pass"
                    else "Current RCX SPEF output files are missing or empty."
                ),
                source={"kind": "output", "path": _path_text(workspace, step.output.dir)},
                evidence=[
                    {"kind": "output", "path": _path_text(workspace, path)} for path in files
                ],
            )
        ]
    elif step.name == StepEnum.POWER_ANALYSIS.value:
        feature_dir = getattr(step.feature, "dir", None) or _step_directory(step) / "feature"
        artifact = power_step_path(feature_dir)
        state, summary = _file_state(artifact)
        report = _step_report_path(step)
        report_state, report_summary = _file_state(report)
        return [
            _item(
                item_id=f"artifact.{StepEnum.POWER_ANALYSIS.value}.step",
                step=step.name,
                category="artifact",
                owner="checklist",
                policy="block",
                state=state,
                title="Power analysis step data",
                summary=(
                    "Merged power summary is present and non-empty."
                    if state == "pass"
                    else "Merged power summary is missing or empty."
                ),
                source={"kind": "feature", "path": _path_text(workspace, artifact)},
                evidence=[{"kind": "feature", "path": _path_text(workspace, artifact)}],
            ),
            _item(
                item_id=f"artifact.{StepEnum.POWER_ANALYSIS.value}.report",
                step=step.name,
                category="report",
                owner="checklist",
                policy="block",
                state=report_state,
                title="Power analysis report",
                summary=(
                    "Power analysis report is present and non-empty."
                    if report_state == "pass"
                    else "Power analysis report is missing or empty."
                ),
                source={"kind": "report", "path": _path_text(workspace, report)},
                evidence=[{"kind": "report", "path": _path_text(workspace, report)}],
            ),
        ]
    elif step.name == StepEnum.ANTENNA_CHECK.value:
        report = _step_report_path(step)
        state, summary = _file_state(report)
        return [
            _item(
                item_id=f"artifact.{StepEnum.ANTENNA_CHECK.value}.report",
                step=step.name,
                category="report",
                owner="checklist",
                policy="warn",
                state=state,
                title="Antenna check report",
                summary=(
                    "Antenna check report is present and non-empty."
                    if state == "pass"
                    else "Antenna check report is missing or empty."
                ),
                source={"kind": "report", "path": _path_text(workspace, report)},
                evidence=[{"kind": "report", "path": _path_text(workspace, report)}],
            ),
            _antenna_coverage_item(workspace, step),
        ]
    elif step.name == StepEnum.STA.value:
        report_dir = step.report.dir
        feature_dir = step.feature.dir
        report_corners = configured_sta_artifact_directories(workspace, report_dir)
        feature_corners = configured_sta_artifact_directories(workspace, feature_dir)
        reports = [
            (corner, path / filename)
            for corner, path in report_corners
            for filename in STA_REPORT_FILENAMES
        ]
        summaries = [(corner, path / STA_QOR_SUMMARY_FILENAME) for corner, path in feature_corners]
        timing_paths = [
            (corner, path / STA_TIMING_PATHS_FILENAME) for corner, path in feature_corners
        ]

        def item_state(paths, validator=None):
            if not paths:
                return "unavailable"
            if validator is None:
                return (
                    "pass" if all(_file_state(path)[0] == "pass" for _, path in paths) else "failed"
                )
            return (
                "pass"
                if all(validator(corner, path) is not None for corner, path in paths)
                else "failed"
            )

        def missing_paths(paths, validator=None):
            if validator is None:
                return [
                    f"{corner}/{path.name}"
                    for corner, path in paths
                    if _file_state(path)[0] != "pass"
                ]
            return [
                f"{corner}/{path.name}" for corner, path in paths if validator(corner, path) is None
            ]

        report_state = item_state(reports)
        summary_state = item_state(summaries, read_sta_qor_summary)
        timing_paths_state = item_state(timing_paths, read_sta_timing_paths)
        report_missing = missing_paths(reports)
        summary_missing = missing_paths(summaries, read_sta_qor_summary)
        timing_paths_missing = missing_paths(timing_paths, read_sta_timing_paths)
        return [
            _item(
                item_id="report.sta.timing_reports",
                step=step.name,
                category="report",
                owner="checklist",
                policy="block",
                state=report_state,
                title="STA timing reports",
                summary=(
                    f"{len(reports)} required STA reports are present for "
                    f"{len(report_corners)} configured corners."
                    if report_state == "pass"
                    else (
                        "No STA signoff corners are configured in config/sta_ecc.json."
                        if report_state == "unavailable"
                        else f"Missing or empty STA reports: {', '.join(report_missing)}"
                    )
                ),
                source={"kind": "report", "path": _path_text(workspace, report_dir)},
                evidence=[
                    {"kind": "report", "path": _path_text(workspace, path)} for _, path in reports
                ],
            ),
            _item(
                item_id="artifact.sta.corner_summaries",
                step=step.name,
                category="artifact",
                owner="checklist",
                policy="block",
                state=summary_state,
                title="STA structured corner summaries",
                summary=(
                    f"{len(summaries)} valid STA corner summaries are present."
                    if summary_state == "pass"
                    else (
                        "No STA signoff corners are configured in config/sta_ecc.json."
                        if summary_state == "unavailable"
                        else (
                            f"Missing or invalid STA corner summaries: {', '.join(summary_missing)}"
                        )
                    )
                ),
                source={"kind": "feature", "path": _path_text(workspace, feature_dir)},
                evidence=[
                    {"kind": "feature", "path": _path_text(workspace, path)}
                    for _, path in summaries
                ],
            ),
            _item(
                item_id="artifact.sta.timing_paths",
                step=step.name,
                category="artifact",
                owner="checklist",
                policy="block",
                state=timing_paths_state,
                title="STA structured timing paths",
                summary=(
                    f"{len(timing_paths)} valid STA timing-path artifacts are present."
                    if timing_paths_state == "pass"
                    else (
                        "No STA signoff corners are configured in config/sta_ecc.json."
                        if timing_paths_state == "unavailable"
                        else (
                            "Missing or invalid STA timing paths: "
                            f"{', '.join(timing_paths_missing)}"
                        )
                    )
                ),
                source={"kind": "feature", "path": _path_text(workspace, feature_dir)},
                evidence=[
                    {"kind": "feature", "path": _path_text(workspace, path)}
                    for _, path in timing_paths
                ],
            ),
        ]
    elif step.name == StepEnum.EMIR.value:
        return _emir_items(workspace, step)
    elif step.name == SkippableStepEnum.TIMING_OPT.value:
        return [*_design_output_items(workspace, step), *_timing_repair_items(workspace)]
    elif step.name == StepEnum.FILLER.value:
        return [*_design_output_items(workspace, step), _antenna_repair_item(workspace, step)]
    elif step.name == StepEnum.SYNTHESIS.value:
        artifacts = (("netlist", "Mapped synthesis netlist", step.output.verilog),)
    elif step.name == SkippableStepEnum.POST_ROUTE_LEC.value or inserted_step_kind(step.name):
        step_input = getattr(step, "input", None)
        return _lec_artifact_items(
            workspace,
            step.name,
            getattr(step.output, "json", None),
            getattr(step_input, "golden_verilog", None),
            getattr(step_input, "gate_verilog", None),
        )
    elif _builds_design(step.name):
        return _design_output_items(workspace, step)
    else:
        return []
    return _artifact_items(workspace, step, artifacts)


def _artifact_items(
    workspace: Workspace,
    step: WorkspaceStep,
    artifacts: Iterable[tuple[str, str, Path | str | None]],
) -> list[dict]:
    """One blocking item per declared output file: present and non-empty."""
    items = []
    for key, title, path in artifacts:
        state, summary = _file_state(path)
        items.append(
            _item(
                item_id=f"artifact.{step.name.lower()}.{key}",
                step=step.name,
                category="artifact",
                owner="checklist",
                policy="block",
                state=state,
                title=title,
                summary=summary,
                source={"kind": "output", "path": _path_text(workspace, path)},
                evidence=[{"kind": "output", "path": _path_text(workspace, path)}] if path else [],
            )
        )
    return items


def _lec_artifact_items(
    workspace: Workspace,
    step_name: str,
    result_json: Path | str | None,
    golden_verilog: Path | str | None,
    gate_verilog: Path | str | None,
) -> list[dict]:
    from chipcompiler.tools.lec_result import lec_result_status

    status = lec_result_status(
        result_json,
        golden_verilog=golden_verilog,
        gate_verilog=gate_verilog,
        base_dir=workspace.directory,
    )
    return _lec_result_items(step_name, status, _path_text(workspace, result_json))


def _lec_result_items(step_name: str, status: str, result_path: str | None) -> list[dict]:
    if status == "proven":
        state, summary = "pass", "LEC proved equivalence."
    elif status == "stale":
        state = "failed"
        summary = "LEC proof is stale; golden or gate netlist changed."
    elif status in ("missing", "unavailable"):
        state, summary = "failed", "Required LEC evidence is unavailable."
    else:
        state, summary = "failed", "LEC did not prove equivalence."
    return [
        _item(
            item_id=f"artifact.{step_name.lower()}.result",
            step=step_name,
            category="artifact",
            owner="checklist",
            policy="block",
            state=state,
            title="LEC result",
            summary=summary,
            source={"kind": "output", "path": result_path},
            evidence=[{"kind": "output", "path": result_path}] if result_path else [],
        )
    ]


def refresh_step_checklist(workspace: Workspace, step: WorkspaceStep) -> bool:
    """Replace one step checklist with its current signoff-relevant evidence."""
    from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items

    checklist_path = Path(step.checklist.path or _step_directory(step) / CHECKLIST_FILENAME)
    checklist_path.parent.mkdir(parents=True, exist_ok=True)
    checklist = Checklist(checklist_path)
    if step.name in POST_HARDEN_STEPS:
        items = post_harden_step_checklist_items(workspace, step)
    else:
        items = [*_quality_gate_items(workspace, step), *_step_artifact_items(workspace, step)]
        if step.name == StepEnum.EMIR.value:
            items.extend(emir_checklist_items(workspace, _step_directory(step)))
        if step.name in ADVISORY_FLOW_STEPS:
            items.extend(item for item in _flow_items(workspace) if item["step"] == step.name)
    step.checklist.checklist = checklist.replace(items)
    rebuild_home_checklist(workspace)
    return not any(item["blocked"] for item in step.checklist.checklist)


def _flow_items(workspace: Workspace, *, require_lec: bool | None = None) -> list[dict]:
    flow = getattr(workspace, "flow", None)
    states = {
        item.get("name"): item.get("state")
        for item in (flow.steps() if flow is not None else [])
        if isinstance(item.get("name"), str)
    }
    canonical = _canonical_flow_names()
    window = _ledger_step_window(states, canonical)
    items = []
    for step in (*_REQUIRED_FLOW_STEPS, *sorted(ADVISORY_FLOW_STEPS)):
        if step in canonical and window is not None:
            index = canonical.index(step)
            if not window[0] <= index <= window[1]:
                # A bounded flow (for example starting at filler) does not own
                # steps outside its ledger range; those were done upstream.
                continue
        if step in ADVISORY_FLOW_STEPS and step not in states:
            continue
        skipped = states.get(step) == StateEnum.Skipped.value
        if step == SkippableStepEnum.POST_ROUTE_LEC.value and not skipped:
            if require_lec is None:
                require_lec = step in states and _requires_post_route_lec(workspace)
            if not require_lec:
                continue
        state = "pass" if states.get(step) == StateEnum.Success.value else "failed"
        advisory = step in ADVISORY_FLOW_STEPS or skipped
        if skipped:
            summary = (
                "Step was deliberately skipped for this flow run; "
                "its signoff evidence is unavailable."
            )
        elif state == "pass":
            summary = (
                "Advisory analysis completed; review its report and coverage. "
                "Execution success is not a signoff verdict."
                if advisory
                else "Required flow stage completed successfully."
            )
        else:
            summary = (
                f"Advisory analysis state is {states.get(step) or 'missing'}."
                if advisory
                else f"Current flow state is {states.get(step) or 'missing'}."
            )
        items.append(
            _item(
                item_id=f"flow.{step.lower()}.completed",
                step=step,
                category="flow",
                owner="checklist",
                policy="warn" if advisory else "block",
                state="warning" if advisory else state,
                title=f"{step} flow completed",
                summary=summary,
                source={"kind": "flow", "path": "home/flow.json", "step": step},
                evidence=[{"kind": "flow", "path": "home/flow.json", "selector": f"/steps/{step}"}],
            )
        )
    return items


def _canonical_flow_names() -> list[str]:
    try:
        from chipcompiler.rtl2gds import rtl2gds_step_names

        return list(rtl2gds_step_names())
    except Exception:
        return []


def _ledger_step_window(states: dict[str, object], canonical: list[str]) -> tuple[int, int] | None:
    indices = [canonical.index(name) for name in states if name in canonical]
    if not indices:
        return None
    return min(indices), max(indices)


def _workspace_items(workspace: Workspace) -> list[dict]:
    workspace_directory = Path(workspace.directory)
    origin_directory = workspace_directory / "origin"
    design = getattr(workspace, "design", None)
    pdk = getattr(workspace, "pdk", None)
    config = getattr(workspace, "config", {})
    config = config if isinstance(config, dict) else {}
    origin_sdc = getattr(pdk, "sdc", None)
    if not origin_sdc:
        origin_sdc = next(iter(sorted(origin_directory.glob("*.sdc"))), None)
    config_keys = ("db", StepEnum.RCX.value, StepEnum.STA.value)
    inputs = (
        (
            "provenance.initial.rtl",
            "Initial RTL",
            resolve_initial_rtl(
                getattr(design, "input_filelist", None),
                getattr(design, "origin_verilog", None),
                origin_directory,
            ),
        ),
        ("provenance.initial.sdc", "Initial SDC", origin_sdc),
        *(
            (
                f"configuration.{key.lower()}",
                f"Configuration {key}",
                config.get(key, workspace_directory / "config" / _CONFIG_FILENAMES[key]),
            )
            for key in config_keys
        ),
    )
    items = []
    for item_id, title, path in inputs:
        state, summary = _file_state(path)
        category = "configuration" if item_id.startswith("configuration.") else "provenance"
        items.append(
            _item(
                item_id=item_id,
                step="workspace",
                category=category,
                owner="checklist",
                policy="block",
                state=state,
                title=title,
                summary=summary,
                source={"kind": category, "path": _path_text(workspace, path)},
                evidence=[{"kind": category, "path": _path_text(workspace, path)}] if path else [],
            )
        )
    return items


def _package_items(resource_issues) -> list[dict]:
    items = []
    for issue in resource_issues or []:
        if getattr(issue, "kind", "") == "flow":
            continue
        required = bool(getattr(issue, "required", False))
        destination = str(getattr(issue, "destination", "resource"))
        label = str(getattr(issue, "label", "Signoff package resource"))
        location = str(getattr(issue, "location", destination))
        reason = str(getattr(issue, "reason", "Package resource requires attention."))
        item_id = re.sub(r"[^a-z0-9]+", ".", f"package.{destination}".lower()).strip(".")
        items.append(
            _item(
                item_id=item_id,
                step="workspace",
                category=(
                    "report"
                    if getattr(issue, "kind", "") in {"analysis", "freshness"}
                    else "artifact"
                ),
                owner="checklist",
                policy="block" if required else "warn",
                state="failed" if required else "warning",
                title=label,
                summary=reason,
                source={"kind": "package", "path": location, "destination": destination},
                evidence=[{"kind": "package", "path": location, "destination": destination}],
            )
        )
    return items


def rebuild_home_checklist(
    workspace: Workspace,
    resource_issues=None,
    *,
    persist: bool = True,
    resolve_lineage: bool = True,
    lineage: "SignoffLineageContext | None" = None,
    final_gds: "FinalGdsVerdict | None" = None,
    freshness: "SignoffFreshnessVerdict | None" = None,
    qor_truth: "SignoffQorTruth | None" = None,
) -> dict:
    """Replace the aggregate workspace checklist from current step snapshots."""
    from chipcompiler.engine.signoff.final_gds import final_gds_checklist_items
    from chipcompiler.engine.signoff.freshness import (
        evaluate_signoff_freshness,
        freshness_checklist_items,
    )
    from chipcompiler.engine.signoff.lec_evidence import evaluate_post_route_lec
    from chipcompiler.engine.signoff.lineage import (
        lineage_checklist_items,
        resolve_signoff_lineage,
        signoff_flow_steps,
    )
    from chipcompiler.engine.signoff.qor_truth import evaluate_signoff_qor, live_qor_checklist_items

    workspace_dir = Path(workspace.directory)
    lineage = lineage or resolve_signoff_lineage(workspace, resolve_lineage=resolve_lineage)
    items = []
    loaded_step_checklists = set()
    # The recorded post_route_lec is recomputed fresh below.
    directories = StepDirectories.of(workspace)
    post_route_lec = SkippableStepEnum.POST_ROUTE_LEC.value
    post_route_lec_dir = directories.path(post_route_lec)
    for directory in directories.recorded:
        if directory == post_route_lec_dir.name:
            continue
        data = json_read(workspace_dir / directory / CHECKLIST_FILENAME)
        if data.get("schema_version") == 3 and data.get("kind") == "signoff_checklist":
            loaded_step_checklists.add(directory)
            items.extend(item for item in data.get("checklist", []) if isinstance(item, dict))
    # Every inserted LEC the ledger records is required and judged fresh: a
    # saved verdict may be stale, and its step checklist may be missing.
    inserted = _inserted_lec_results(workspace)
    items = [
        item
        for item in items
        if not (
            item.get("step") in inserted
            and item.get("id") == f"artifact.{str(item['step']).lower()}.result"
        )
    ]
    for step_name, result_json in inserted.items():
        items.extend(_lec_artifact_items(workspace, step_name, result_json, None, None))
    lec = evaluate_post_route_lec(workspace_dir, workspace=workspace)
    if lec.required:
        items.extend(
            _lec_result_items(SkippableStepEnum.POST_ROUTE_LEC.value, lec.status, lec.source)
        )
    lineage_items, lineage_resolved_steps = lineage_checklist_items(
        workspace, lineage, qor_step_gate_ids=QOR_STEP_GATE_IDS
    )
    for step_name, gate_ids in QOR_STEP_GATE_IDS.items():
        if step_name in POST_HARDEN_STEPS or step_name not in directories.by_step:
            continue
        step_directory = directories.path(step_name)
        if step_directory.name in loaded_step_checklists or step_name in lineage_resolved_steps:
            continue
        items.extend(
            _quality_gate_items_from_summary(
                workspace,
                step_name,
                step_directory,
                step_directory / "analysis" / QOR_SUMMARY_FILENAME,
                gate_ids=gate_ids,
            )
        )
    emir = StepEnum.EMIR.value
    if (
        emir in directories.by_step
        and directories.name(emir) not in loaded_step_checklists
        and emir not in lineage_resolved_steps
    ):
        items.extend(emir_checklist_items(workspace, directories.path(emir)))
    items.extend(_flow_items(workspace, require_lec=lec.required))
    items.extend(_workspace_items(workspace))
    items.extend(lineage_items)
    items.extend(_package_items(resource_issues))
    items.extend(final_gds_checklist_items(workspace, directories, lineage, final_gds))
    freshness = freshness or evaluate_signoff_freshness(
        workspace_dir,
        signoff_flow_steps(workspace_dir, workspace),
        lineage=lineage,
        declared_spef=getattr(getattr(workspace, "pdk", None), "spef", None),
    )
    items.extend(freshness_checklist_items(freshness))
    items = reconcile_harden_gds_merge_items(workspace_dir, items)

    # Live requirements override cached step entries with the same ID.
    qor_truth = qor_truth or evaluate_signoff_qor(workspace, lineage=lineage)
    items.extend(live_qor_checklist_items(qor_truth, items))
    deduplicated = {item.get("id"): item for item in items if isinstance(item, dict)}
    checklist_path = workspace_checklist_path(workspace_dir)
    if persist:
        checklist_path.parent.mkdir(parents=True, exist_ok=True)
    return render_checklist(checklist_path, deduplicated.values(), persist=persist)
