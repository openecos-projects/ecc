"""Guarded report handler. Reading a project must never enter its import recovery path."""

import json
from pathlib import Path

from chipcompiler.analysis.quality.files import MIB
from chipcompiler.analysis.quality.project import QualityError
from chipcompiler.analysis.quality.report import Query, quality_report
from chipcompiler.cli.core.types import CommandResult


def _resolve_placement(base: dict, params: dict, pdk: str | None) -> dict:
    from chipcompiler.tools.ecc_dreamplace.config import resolve_placement_parameters

    return resolve_placement_parameters(base, params, pdk)


def _constraints(raw: list[str]) -> tuple[dict, ...]:
    try:
        if len(raw) > 16 or any(len(item.encode()) > 4096 for item in raw):
            raise ValueError
        result = tuple(json.loads(item) for item in raw)
        if not all(isinstance(bound, dict) for bound in result):
            raise ValueError
        return result
    except (ValueError, RecursionError) as exc:
        raise QualityError("Each constraint must be a small JSON object.") from exc


def review(
    *,
    project: str | None,
    workspace: str | None,
    compare: str | None,
    overrides: list[str],
    objectives: list[str],
    constraints: list[str],
    expected_revision: int | None,
    history_limit: int,
    refresh_index: bool,
    clear_index: bool,
) -> CommandResult:
    root = Path(project).absolute() if project else Path.cwd()
    if (
        not project
        and not (root / "project.json").is_file()
        and (root.parent / "project.json").is_file()
    ):
        workspace = workspace or root.name
        root = root.parent
    try:
        query = Query(
            workspace=workspace,
            compare=compare,
            overrides=tuple(overrides),
            objectives=tuple(objectives),
            constraints=_constraints(constraints),
            expected_revision=expected_revision,
            history_limit=history_limit,
        )
        report = quality_report(
            root,
            query,
            placement_resolver=_resolve_placement,
            refresh_index=refresh_index,
            clear_index=clear_index,
        )
        result = [{"report": "quality", "quality": report}]
        if len(json.dumps(result, allow_nan=False, separators=(",", ":"))) + 1 > 4 * MIB:
            raise QualityError(
                "Output budget exceeded. Reduce --history-limit.", "QUALITY_UNAVAILABLE"
            )
        return CommandResult.ok(result)
    except QualityError as exc:
        return CommandResult.err([{"error": exc.code, "message": str(exc)}])
