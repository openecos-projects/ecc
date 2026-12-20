"""The rule-deck check every KLayout checker step runs (GDS DRC, antenna, density).

One implementation and one step summary schema: the deck reads the input GDS
and writes a ``.lyrdb`` report, which is parsed into a per-rule summary report
and the step JSON the post-harden checklist gates on.
"""

from collections.abc import Mapping
from pathlib import Path

from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.tools.klayout_tool.lyrdb import LyrdbReport, parse_lyrdb
from chipcompiler.tools.klayout_tool.step_io import (
    discard,
    input_gds,
    run_batch,
    step_files,
    top_cell,
    write_step_json,
)


def format_lyrdb_summary(
    *, title: str, cell: str, gds: Path, deck: Path, lyrdb: Path, report: LyrdbReport
) -> str:
    """A rule-by-rule breakdown of *report*, most violations first."""
    lines = [
        f"=== {title} ===",
        f"Top cell:         {cell}",
        f"Input GDS:        {gds}",
        f"Deck:             {deck}",
        f"Report (.lyrdb):  {lyrdb}",
        f"Status:           {'CLEAN' if report.total_violations == 0 else 'VIOLATIONS'}",
        f"Total violations: {report.total_violations}",
        "",
    ]
    rules = sorted(report.by_category.items(), key=lambda item: (-item[1], item[0]))
    if not rules:
        lines.append("No violations reported.")
    else:
        width = max(len("Rule"), *(len(rule) for rule, _ in rules))
        lines += ["Violations by rule:", f"  {'Rule':<{width}}  Count", f"  {'-' * width}  -----"]
        lines += [f"  {rule:<{width}}  {count}" for rule, count in rules]
    return "\n".join(lines) + "\n"


def run_rule_check(
    workspace: Workspace,
    step: EccStep,
    *,
    title: str,
    deck: Path,
    rd_vars: Mapping[str, str],
    timeout_s: int,
    extra: Mapping[str, object] | None = None,
) -> LyrdbReport:
    """Run *deck* over the step's input GDS and publish its report and step JSON.

    Earlier outputs are removed first, so a failed run leaves none behind.
    *extra* adds step-specific fields to the step JSON.
    """
    files = step_files(step)
    cell = top_cell(workspace)
    gds = input_gds(step)
    lyrdb = files.report_dir / f"{workspace.design.name}_{step.name}.lyrdb"
    summary = files.report_dir / f"{step.name}_summary.rpt"
    discard(lyrdb, summary, files.feature_json)

    run_batch(
        deck,
        {"input": str(gds), "topcell": cell, "report": str(lyrdb), **rd_vars},
        files.log,
        timeout_s,
    )
    report = parse_lyrdb(lyrdb, expected_top=cell)
    summary.write_text(
        format_lyrdb_summary(
            title=title, cell=cell, gds=gds, deck=deck, lyrdb=lyrdb, report=report
        ),
        encoding="utf-8",
    )
    write_step_json(
        workspace,
        step,
        files,
        {
            "input_gds": str(gds),
            "deck": str(deck),
            "report_lyrdb": files.relative(lyrdb),
            "report_summary": files.relative(summary),
            "total_violations": report.total_violations,
            "violations_by_rule": dict(
                sorted(report.by_category.items(), key=lambda item: (-item[1], item[0]))
            ),
            "clean": report.total_violations == 0,
            **(extra or {}),
        },
    )
    return report
