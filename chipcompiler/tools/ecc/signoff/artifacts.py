"""Check the current physical design, analysis and repair artifacts of a step."""

from collections.abc import Iterable
from pathlib import Path

from chipcompiler.analysis.qor.sta import (
    configured_sta_artifact_directories,
    read_sta_qor_summary,
    read_sta_timing_paths,
)
from chipcompiler.analysis.signoff.gates import (
    checklist_item,
    file_state,
    path_text,
    step_directory,
)
from chipcompiler.data.artifacts.lef import delivery_kind, unroutable_signal_pins
from chipcompiler.data.artifacts.names import (
    STA_QOR_SUMMARY_FILENAME,
    STA_REPORT_FILENAMES,
    STA_TIMING_PATHS_FILENAME,
)
from chipcompiler.data.artifacts.power import power_step_path
from chipcompiler.data.types import (
    FLOW_STEP_POLICIES,
    FlowStepCategory,
    SkippableStepEnum,
    StepEnum,
    inserted_step_kind,
)
from chipcompiler.data.workspace.layout import EccOutput
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.tools.ecc.emir_checklist import emir_supply_items
from chipcompiler.tools.ecc.execution.antenna import (
    antenna_coverage,
    antenna_diagnostics,
    read_antenna_check,
    read_antenna_repair,
)
from chipcompiler.tools.ecc.gds_merge import (
    gds_completeness_item,
    harden_gds_merge_item,
)
from chipcompiler.tools.ecc.lec_gates import (
    latest_pnr_output as _latest_pnr_output,
)
from chipcompiler.tools.ecc.lec_gates import lec_artifact_items as _lec_artifact_items
from chipcompiler.utility import json_read
from chipcompiler.utility.json import JsonObject


def _step_report_path(step: WorkspaceStep) -> Path:
    report_path = getattr(getattr(step, "report", None), "step", None)
    if report_path:
        return Path(report_path)
    report_dir = getattr(getattr(step, "report", None), "dir", None)
    return Path(report_dir or step_directory(step) / "report") / f"{step.name}.rpt"


def _antenna_coverage_item(workspace: Workspace, step: WorkspaceStep) -> dict:
    """Zero-coverage or dropped-geometry antenna checks warn, never pass silently."""
    step_json = getattr(step.feature, "step", None)
    block = read_antenna_check(step_json)
    verified, message = antenna_coverage(block)
    has_diags = bool(antenna_diagnostics(block))
    return checklist_item(
        item_id="quality.antenna.coverage",
        step=step.name,
        category="quality",
        owner="checklist",
        policy="warn",
        state="pass" if verified and not has_diags else "warning",
        title="Antenna check coverage",
        summary=message,
        source={"kind": "feature", "path": path_text(workspace, step_json)},
        evidence=[{"kind": "feature", "path": path_text(workspace, step_json)}],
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
        checklist_item(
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


def _timing_repair_items(workspace: Workspace) -> list[dict]:
    """The setup/hold repair this step owns and whether the hold pass is armed.

    Timing-closure repair belongs to the timing optimization step
    (``gate_catalog.GATE_REPAIR_OWNERS``): the Sizer's setup pass runs always
    and its FF hold repair pass runs only when the STA contract declares
    MIN/FF Liberty. An unarmed hold pass is surfaced here, never skipped
    silently.
    """
    from chipcompiler.tools.ecc_sizer.corners import min_corner_libs

    sta_config = workspace.config.get(StepEnum.STA.value)
    hold_armed = bool(min_corner_libs(workspace))
    step_name = SkippableStepEnum.TIMING_OPT.value
    return [
        checklist_item(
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
        checklist_item(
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
            source={"kind": "config", "path": path_text(workspace, sta_config)},
        ),
    ]


def _antenna_repair_item(workspace: Workspace, step: WorkspaceStep) -> dict:
    """Whether the filler step's antenna repair ran and recorded its result.

    Repair runs before the signoff checkers so they verify the repaired
    layout; a run without a recorded result leaves whatever violations the
    antenna check then reports.
    """
    from chipcompiler.tools.ecc.artifact_resolvers import resolve_antenna_repair_step

    data_dir = step.data.workdir_for(step.name)
    root = step.directory or (data_dir.parents[1] if data_dir else None)
    repair_json = resolve_antenna_repair_step(root) if root else None
    if data_dir and repair_json and not repair_json.is_file():
        repair_json = data_dir / "antenna_repairer" / "antenna_repair.step.json"
    result = read_antenna_repair(repair_json)
    if result is None:
        summary = "Antenna repair has no valid result. Review the final antenna check."
    elif not result["coverage_complete"]:
        summary = (
            "Antenna repair coverage is incomplete or unknown. Review the final antenna check."
        )
    elif (
        not result["violations_before"]
        and not result["diodes_inserted"]
        and not result["violations_after"]
    ):
        summary = "No antenna violations before filler insertion. No diodes needed."
    else:
        summary = (
            f"Antenna violations before and after repair: {result['violations_before']} and "
            f"{result['violations_after']}. Diodes inserted: {result['diodes_inserted']}."
        )
    return checklist_item(
        item_id="quality.antenna.repair",
        step=step.name,
        category="quality",
        owner="checklist",
        policy="warn",
        state="pass"
        if result and result["coverage_complete"] and not result["violations_after"]
        else "warning",
        title="Antenna repair",
        summary=summary,
        source={"kind": "output", "path": path_text(workspace, repair_json)},
    )


def _modeling_items(workspace: Workspace, step: WorkspaceStep, feature: Path | None) -> list[dict]:
    if not feature or not feature.is_file():
        return []
    data = JsonObject(json_read(feature))
    messages = {}
    if step.name == StepEnum.STA.value:
        warnings = data.get_obj("sta").get_obj("modeling_warnings")
        if count := warnings.get_number("incomplete_spef_net_count"):
            messages["incomplete_spef"] = f"Incomplete SPEF connectivity on {count} distinct nets."
        if count := warnings.get_number("zero_delay_fallback_count"):
            messages["zero_delay_fallback"] = (
                f"{count} zero-delay RC fallbacks across corners. Check output pads."
            )
    else:
        warnings = data.get_obj("modeling_warnings")
        if count := warnings.get_number("count"):
            examples = " | ".join(map(str, warnings.get_list("examples")))
            messages["power_model"] = f"{count} power modeling warnings. {examples}"
    return [
        checklist_item(
            item_id=f"quality.{step.name}.{code}",
            step=step.name,
            category="quality",
            owner="checklist",
            policy="warn",
            state="warning",
            title="Modeling limitations",
            summary=summary,
            source={"kind": "feature", "path": path_text(workspace, feature)},
        )
        for code, summary in messages.items()
    ]


def _step_artifact_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    if step.name == StepEnum.MACRO_PLACEMENT.value:
        return [
            *_manual_macro_placement_items(workspace, step),
            *_design_output_items(workspace, step),
        ]
    if step.name == StepEnum.HARDEN.value:
        output = step.output if isinstance(step.output, EccOutput) else EccOutput()
        gds = output.gds
        kind = delivery_kind(workspace.config.get("floorplan"))
        lef_title = (
            "Harden LEF (pad ring reference only)" if kind == "chip_top_padring" else "Harden LEF"
        )
        artifacts = (
            ("gds", "Harden GDS", gds),
            ("lef", lef_title, output.lef),
            ("lib", "Harden LIB", output.lib),
        )
        models = Path(output.dir or step_directory(step) / "output") / "timing_models"
        if models.is_dir():
            artifacts = (
                *artifacts,
                ("timing_models", "Harden timing models", models / "manifest.json"),
            )
        items = _artifact_items(workspace, step, artifacts)
        missing = []
        if kind == "chip_top_padring":
            detail = "Route IO through pads. Reference LEF may omit signal PORT geometry."
        else:
            detail = "Hierarchical routing requires signal PIN PORT geometry."
            if output.lef and Path(output.lef).is_file():
                missing = unroutable_signal_pins(Path(output.lef))
                if missing:
                    detail = "Missing valid signal PORT rectangles for " + ", ".join(missing)
        items.append(
            checklist_item(
                item_id="quality.harden.delivery_kind",
                step=step.name,
                category="quality",
                owner="checklist",
                policy="block" if kind == "hierarchical_macro" else "warn",
                state="failed" if missing else "pass",
                title="Harden delivery kind",
                summary=f"delivery_kind={kind}. {detail}",
            )
        )
        if gds and Path(gds).is_file():
            complete = gds_completeness_item(step.name, Path(gds), path_text(workspace, gds))
            if complete:
                items.append(complete)
            merge_item = harden_gds_merge_item(Path(gds), path_text(workspace, gds))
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
        from ..rcx_artifacts import checked_rcx_outputs, published_rcx_summary_path

        declared = [Path(path) for path in (getattr(step.output, "spef", None) or []) if path]
        try:
            files = checked_rcx_outputs(
                step.output.dir, declared, summary=published_rcx_summary_path(workspace, step)
            )
            state = "pass" if files else "failed"
        except (ValueError, OSError):
            files = declared
            state = "failed"
        return [
            checklist_item(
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
                    else "Current RCX SPEF outputs are missing, inconsistent or unreadable."
                ),
                source={"kind": "output", "path": path_text(workspace, step.output.dir)},
                evidence=[{"kind": "output", "path": path_text(workspace, path)} for path in files],
            )
        ]
    elif step.name == StepEnum.POWER_ANALYSIS.value:
        feature_dir = getattr(step.feature, "dir", None) or step_directory(step) / "feature"
        artifact = power_step_path(feature_dir)
        state, summary = file_state(artifact)
        report = _step_report_path(step)
        report_state, report_summary = file_state(report)
        return [
            *_modeling_items(workspace, step, artifact),
            checklist_item(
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
                source={"kind": "feature", "path": path_text(workspace, artifact)},
                evidence=[{"kind": "feature", "path": path_text(workspace, artifact)}],
            ),
            checklist_item(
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
                source={"kind": "report", "path": path_text(workspace, report)},
                evidence=[{"kind": "report", "path": path_text(workspace, report)}],
            ),
        ]
    elif step.name == StepEnum.ANTENNA_CHECK.value:
        report = _step_report_path(step)
        state, summary = file_state(report)
        return [
            checklist_item(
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
                source={"kind": "report", "path": path_text(workspace, report)},
                evidence=[{"kind": "report", "path": path_text(workspace, report)}],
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
                    "pass" if all(file_state(path)[0] == "pass" for _, path in paths) else "failed"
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
                    if file_state(path)[0] != "pass"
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
            *_modeling_items(workspace, step, step.feature.step),
            checklist_item(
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
                source={"kind": "report", "path": path_text(workspace, report_dir)},
                evidence=[
                    {"kind": "report", "path": path_text(workspace, path)} for _, path in reports
                ],
            ),
            checklist_item(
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
                source={"kind": "feature", "path": path_text(workspace, feature_dir)},
                evidence=[
                    {"kind": "feature", "path": path_text(workspace, path)} for _, path in summaries
                ],
            ),
            checklist_item(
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
                source={"kind": "feature", "path": path_text(workspace, feature_dir)},
                evidence=[
                    {"kind": "feature", "path": path_text(workspace, path)}
                    for _, path in timing_paths
                ],
            ),
        ]
    elif step.name == StepEnum.EMIR.value:
        return emir_supply_items(workspace, step)
    elif step.name == SkippableStepEnum.TIMING_OPT.value:
        return [*_design_output_items(workspace, step), *_timing_repair_items(workspace)]
    elif step.name == StepEnum.FILLER.value:
        items = [*_design_output_items(workspace, step), _antenna_repair_item(workspace, step)]
        gds = getattr(step.output, "gds", None)
        if gds:
            complete = gds_completeness_item(step.name, Path(gds), path_text(workspace, gds))
            if complete:
                items.append(complete)
        return items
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
        state, summary = file_state(path)
        items.append(
            checklist_item(
                item_id=f"artifact.{step.name.lower()}.{key}",
                step=step.name,
                category="artifact",
                owner="checklist",
                policy="block",
                state=state,
                title=title,
                summary=summary,
                source={"kind": "output", "path": path_text(workspace, path)},
                evidence=[{"kind": "output", "path": path_text(workspace, path)}] if path else [],
            )
        )
    return items
