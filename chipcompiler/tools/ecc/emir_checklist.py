"""Non-blocking quality observations from current EMIR output."""

from pathlib import Path

from chipcompiler.analysis.qor.emir import read_emir_report
from chipcompiler.data.checklist import ChecklistItem, CheckOwner, CheckPolicy, CheckState
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.models import Workspace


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
