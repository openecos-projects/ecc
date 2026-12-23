"""Read-only, generation-scoped parameter evidence and impact previews."""

from collections.abc import Sequence
from dataclasses import replace

from ..reader import Workspace
from .catalog import Catalog
from .preview import preview
from .recorded import ParameterSnapshot, parameter_snapshot, read_run, resolved_parameters

__all__ = [
    "ParameterSnapshot",
    "analyze_parameters",
    "inspect_parameters",
    "parameter_snapshot",
    "resolved_parameters",
]


def inspect_parameters(
    ws: Workspace, overrides: Sequence[str] = (), *, details: bool = True
) -> tuple[ParameterSnapshot, dict]:
    """Read each completed generation once for analytics and optional preview."""
    run = read_run(ws)
    snapshot = run.snapshot()
    if not details:
        return snapshot, {}
    catalog = Catalog(ws, run)
    report, prefixes, checker = preview(catalog, overrides, snapshot)
    return replace(snapshot, preview_by_step=prefixes, checker=checker), {
        "records": catalog.rows(),
        "complete": snapshot.complete,
        "reasons": snapshot.reasons,
        "preview": report,
    }


def analyze_parameters(ws: Workspace, overrides: Sequence[str] = ()) -> dict:
    return inspect_parameters(ws, overrides)[1]
