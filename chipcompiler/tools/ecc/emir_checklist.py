"""Non-blocking quality observations from current EMIR output."""

from pathlib import Path

from chipcompiler.analysis.qor.emir import read_emir_report
from chipcompiler.analysis.signoff.gates import checklist_item, path_text, step_directory
from chipcompiler.data.checklist import ChecklistItem, CheckOwner, CheckPolicy, CheckState
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.utility import json_read


def emir_checklist_items(workspace: Workspace, directory: Path) -> list[dict]:
    rows = workspace.flow.steps() if workspace.flow else []
    if not any(
        row.get("name") == StepEnum.EMIR.value and row.get("state") == StateEnum.Success.value
        for row in rows
    ):
        return []
    root = Path(workspace.directory)
    facts = read_emir_report(root, directory / "report")
    ir = facts.max_ir_drop_pct
    vdd_drop = facts.vdd_worst_drop_pct
    vss_bounce = facts.vss_worst_bounce_pct
    if ir is not None:
        vdd_str = f"{vdd_drop:.2%}" if vdd_drop is not None else "N/A"
        vss_str = f"{vss_bounce:.2%}" if vss_bounce is not None else "N/A"
        ir_summary = (
            f"Worst voltage deviation {ir:.2%} (VDD drop: {vdd_str}, VSS bounce: {vss_str})"
        )
    else:
        ir_summary = "Voltage deviation measurement unavailable"
    em = facts.em_violations
    observed_em = em is not None and bool(facts.em_evaluated)
    result = []
    for key, title, available, warning, summary, path in (
        (
            "ir_drop",
            "Worst voltage deviation",
            ir is not None,
            ir is not None and ir > 0.05,
            ir_summary,
            facts.ir_source_path,
        ),
        (
            "em_clean",
            "Electromigration",
            observed_em,
            bool(em),
            f"{em} violations in {facts.em_evaluated} evaluations"
            if observed_em
            else "No evaluated EM measurement",
            facts.em_source_path,
        ),
    ):
        state = (
            CheckState.UNAVAILABLE
            if not available
            else CheckState.WARNING
            if warning
            else CheckState.PASS
        )
        result.append(
            ChecklistItem(
                id=f"qor.emir.{key}",
                step=StepEnum.EMIR.value,
                category="quality",
                owner=CheckOwner.QOR,
                policy=CheckPolicy.WARN,
                state=state,
                title=title,
                summary=summary,
                evidence=[{"kind": "file", "path": path}] if path else [],
            ).to_record()
        )
    return result


def emir_supply_items(workspace: Workspace, step: WorkspaceStep) -> list[dict]:
    """Whether the EMIR run used foundry technology data and full supply mapping.

    EMIR is advisory; its numbers are signoff-grade only with a real
    technology file and verified full PG supply mapping from a completed run.
    Placeholder technology data, exploratory unmapped-PG mode, and failed or
    unverified runs are surfaced here instead of passing silently.
    """
    from chipcompiler.tools.ecc.emir_artifacts import read_supply_coverage, technology_is_synthetic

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
    coverage_path = Path(report_dir or (step_directory(step) / "report")) / "supply_coverage.rpt"
    supply_source: dict[str, str] = {"kind": "config", "path": path_text(workspace, config_path)}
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
                supply_source = {"kind": "file", "path": path_text(workspace, coverage_path)}
                supply_evidence = [{"kind": "file", "path": path_text(workspace, coverage_path)}]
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
            supply_source = {"kind": "file", "path": path_text(workspace, coverage_path)}
            supply_evidence = [{"kind": "file", "path": path_text(workspace, coverage_path)}]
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
        checklist_item(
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
            source={"kind": "config", "path": path_text(workspace, config_path)},
        ),
        checklist_item(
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
