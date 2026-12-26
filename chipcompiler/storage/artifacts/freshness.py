"""Find stale results across local and inherited workspace steps."""

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.data.signoff.evidence import flow_steps as _flow_steps
from chipcompiler.data.signoff.models import SignoffLineageContext, WorkspaceFreshness
from chipcompiler.data.step import STEP_DIRECTORIES, recorded_step_directory

from .stale import stale_steps

_FlowRows = Sequence[Mapping[str, Any]]


def _directory_names(steps: _FlowRows) -> dict[str, str]:
    names = {}
    for step in steps:
        name = step["name"]
        if "directory" not in step:  # Legacy ledgers used unindexed base names.
            step = {"directory": STEP_DIRECTORIES.get(name)}
        try:
            names[recorded_step_directory(step)] = name
        except ValueError:
            continue
    return names


def evaluate_workspace_freshness(
    workspace_dir: Path,
    flow_steps: _FlowRows,
    *,
    target_steps: Collection[str] | None = None,
    lineage: SignoffLineageContext | None = None,
) -> WorkspaceFreshness:
    workspace_dir = workspace_dir.resolve()
    groups: dict[Path, dict[str, str]] = {}
    if lineage:
        for name, step in lineage.resolved_steps.items():
            # Locally retained upstream directories in a bounded fork had their
            # own predecessors pruned; their handoff is verified by lineage.
            if step.workspace_dir == workspace_dir:
                continue
            groups.setdefault(step.workspace_dir, {})[step.step_dir.name] = name
    groups[workspace_dir] = _directory_names(flow_steps)
    stale, earliest = [], None
    for root, used in groups.items():
        names = used if root == workspace_dir else _directory_names(_flow_steps(root))
        findings = stale_steps(root, list(names))
        targets = set(used.values())
        if target_steps is not None:
            targets.intersection_update(target_steps)
        selected = [s for s in findings if s.step in targets]
        needed = {s.step_directory for s in selected}
        if not needed:
            continue
        stale.extend(s.step for s in selected)
        changed = set()
        for step in reversed(findings):
            if step.step_directory in needed:
                needed.update(step.stale_upstream)
                changed.update(link.step_directory for link in step.changed_inputs)
        earliest = earliest or next((names[d] for d in names if d in changed), None)
    return WorkspaceFreshness(tuple(stale), earliest or next(iter(stale), None))
