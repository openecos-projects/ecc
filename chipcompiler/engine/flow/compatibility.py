"""Recognize historical ledgers before any workspace mutation."""

from collections.abc import Iterable, Mapping

from chipcompiler.data.flow.insertion import parse_inserted_step
from chipcompiler.data.types import (
    LEGACY_TOOL_NAMES,
    RETIRED_FLOW_STEPS,
    retired_step_migration_hint,
)


def migration_hint(name: str, tool: str = "") -> str | None:
    inserted = parse_inserted_step(name, allow_legacy=True)
    anchor = inserted[1] if inserted else name
    if anchor in RETIRED_FLOW_STEPS:
        return retired_step_migration_hint(anchor)
    if tool in LEGACY_TOOL_NAMES:
        return (
            f"Tool {tool!r} for {name!r} was retired. Historical workspaces are read-only. "
            "Create a new workspace using the 17-step PlaceOpt flow."
        )
    return None


def historical_flow_hint(records: Iterable[Mapping[str, object]]) -> str | None:
    """Prefer a specific step migration over a generic retired-tool message."""
    tool_hint = None
    for record in records:
        name, tool = str(record.get("name", "")), str(record.get("tool", ""))
        if hint := migration_hint(name):
            return hint
        if tool in LEGACY_TOOL_NAMES and not tool_hint:
            tool_hint = migration_hint(name, tool)
    return tool_hint


def require_active_flow(records: Iterable[Mapping[str, object]]) -> None:
    if hint := historical_flow_hint(records):
        raise ValueError(hint)
