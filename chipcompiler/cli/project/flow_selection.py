"""Flow edits and checks against existing workspaces."""

import os
from collections.abc import Sequence
from pathlib import Path

from chipcompiler.project.flow.selection import (
    FlowConfig,
    _explicit_keys,
    _flow_option,
    _plan_or_error,
    _policy_declared,
    _policy_probe,
    attach_klayout_signoff,
    changed_insert_steps,
    cli_step_policy,
    degraded_step_warnings,
    effective_insert_steps,
    effective_klayout_signoff,
    effective_lec_engine,
    effective_no_clock,
    effective_skip_steps,
    entry_step,
    project_flow_plan,
    project_preset_step_names,
    selection_errors,
    selection_warnings,
    toggled_skip_steps,
)

__all__ = [
    "write_flow_selection",
    "mismatched_workspaces",
    "FlowConfig",
    "_explicit_keys",
    "_flow_option",
    "_plan_or_error",
    "_policy_declared",
    "_policy_probe",
    "attach_klayout_signoff",
    "changed_insert_steps",
    "cli_step_policy",
    "degraded_step_warnings",
    "effective_insert_steps",
    "effective_klayout_signoff",
    "effective_lec_engine",
    "effective_no_clock",
    "effective_skip_steps",
    "entry_step",
    "project_flow_plan",
    "project_preset_step_names",
    "selection_errors",
    "selection_warnings",
    "toggled_skip_steps",
]


def write_flow_selection(
    config_path: str,
    *,
    preset: str,
    lec_engine: str,
    skip_steps: Sequence[str],
    insert_steps: Sequence[str],
    max_parallel_steps: int,
) -> None:
    """Declare the whole selection in ``ecc.toml`` ``[flow]``, comments kept.

    Every key is written explicitly, the defaults included, so the file alone
    states which steps the next fresh run executes. ``insert_steps`` is the
    exception: nothing inserted is the absent key, so it is removed then.
    """
    from chipcompiler.cli.project.toml_edit import remove_scoped_key, set_scoped_key
    from chipcompiler.utility.file import write_text_atomic

    with open(config_path, encoding="utf-8") as f:
        text = f.read()
    for name, value in (
        ("preset", preset),
        ("lec_engine", lec_engine),
        ("skip_steps", list(skip_steps)),
        ("max_parallel_steps", max_parallel_steps),
    ):
        text = set_scoped_key(text, "flow", name, value)
    if insert_steps:
        text = set_scoped_key(text, "flow", "insert_steps", list(insert_steps))
    else:
        text = remove_scoped_key(text, "flow", "insert_steps") or text
    write_text_atomic(Path(config_path), text)


def mismatched_workspaces(
    project_dir: str, flow_section: dict[str, object]
) -> list[tuple[str, str]]:
    """(workspace id, path) of existing workspaces whose ledger *flow_section* contradicts.

    A fresh or ``--overwrite`` run applies a new selection; existing ledgers
    are never re-filtered.
    """
    from chipcompiler.engine.reconcile import classify_workspace
    from chipcompiler.project.records.manifest import (
        MANIFEST_FILENAME,
        ManifestError,
        load_manifest,
    )

    if os.path.isfile(os.path.join(project_dir, MANIFEST_FILENAME)):
        try:
            workspaces = [
                (entry.workspace_id, entry.workspace_path)
                for entry in load_manifest(project_dir).workspaces
            ]
        except ManifestError:
            return []
    else:
        workspaces = [("default", os.path.join(project_dir, "default"))]
    return [
        (workspace_id, path)
        for workspace_id, path in workspaces
        if os.path.isfile(os.path.join(path, "home", "flow.json"))
        and classify_workspace(path, flow_section).outcome == "mismatch"
    ]
