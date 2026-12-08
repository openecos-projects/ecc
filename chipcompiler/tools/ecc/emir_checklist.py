"""Non-blocking quality observations from current EMIR output."""

from pathlib import Path

from chipcompiler.analysis.qor.emir import read_emir_report
from chipcompiler.data import (
    ChecklistItem,
    CheckOwner,
    CheckPolicy,
    CheckState,
    StateEnum,
    StepEnum,
    Workspace,
)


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
    em = facts.em_violations
    observed_em = em is not None and bool(facts.em_evaluated)
    result = []
    for key, title, available, warning, summary, path in (
        (
            "ir_drop",
            "IR drop",
            ir is not None,
            ir is not None and ir > 0.05,
            f"Worst voltage deviation {ir:.2%}" if ir is not None else "IR measurement unavailable",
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
