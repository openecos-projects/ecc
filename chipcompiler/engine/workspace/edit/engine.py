"""Workspace publication and recovery of manual wire and via edits."""

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_FILENAME
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.types import StateEnum
from chipcompiler.data.workspace.transaction import (
    WorkspaceFileTransaction,
    recover_workspace_file_transaction,
)
from chipcompiler.engine import rerun
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.snapshot.store import (
    SNAPSHOT_FILENAME,
    read_engineering_snapshot,
    refresh_engineering_snapshot,
)
from chipcompiler.engine.workspace.edit import routes
from chipcompiler.engine.workspace.edit.patch import (
    canonical_patch,
    check_step,
    render_tcl,
    validate_patch,
)
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    command_retry_record,
    exchange_directories,
    read_committed_workspace,
    workspace_command_fingerprint,
    write_workspace_command,
)
from chipcompiler.tools.ecc.builder import build_step
from chipcompiler.tools.ecc.clock_tree import clock_tree_stage_for_step
from chipcompiler.tools.geometry import manifest_version, read_manifest
from chipcompiler.utility.workspace_lock import workspace_lock


def _history(root, step):
    path = root / "config" / f"edit_{step}.json"
    if path.exists():
        return validate_patch(json.loads(path.read_text()), step)
    return {"schema_version": 1, "step": step, "units": "dbu", "ops": []}


def history_text(directory, step, fmt):
    return render_history(directory, step, fmt)[1]


def render_history(directory, step, fmt: str | None) -> tuple[str, str]:
    """Resolve the format and render the same locked workspace revision."""
    check_step(step)
    with workspace_lock(directory):
        root = Path(directory).resolve()
        recover_workspace_file_transaction(root)
        workspace = read_committed_workspace(root)
        source = routes.route_source(workspace, step)
        if fmt is None:
            fmt = "json" if source else "tcl"
        if source:
            if fmt != "json":
                raise ValueError("ECCDB route history is available as JSON only")
            return fmt, json.dumps(routes.route_history(root, source, step), indent=2) + "\n"
        patch = _history(root, step)
        if fmt == "json":
            return fmt, json.dumps(patch, indent=2) + "\n"
        if fmt == "tcl":
            return fmt, render_tcl(patch)
        raise ValueError("format must be json or tcl")


def _load_step(workspace, name, *, resetting=False):
    row = workspace.flow.get_step(name)
    if not row:
        raise WorkspaceLifecycleError("step_output_not_published", f"No recorded step {name}")
    directory = Path(workspace.directory) / recorded_step_directory(row)
    step = build_step(workspace, name, None, None, step_directory=directory)
    if step.output.db and Path(step.output.db).is_file():
        raise WorkspaceLifecycleError(
            "layout_edit_failed",
            "Use Chip Viewer to edit ECCDB routes. Legacy wire patches are unsupported.",
        )
    output = step.output.def_
    if output is None or output.resolve() != output or output.parent != directory / "output":
        raise ValueError(f"Invalid {name} DEF output path: {output}")
    if not resetting and (row.get("state") != StateEnum.Success or not output.is_file()):
        raise WorkspaceLifecycleError(
            "step_output_not_published", f"{name} requires a successful DEF output"
        )
    return step, output


def _geometry_schema_version(output: Path) -> int | None:
    # Shape IDs belong to the published geometry, not the edit patch format.
    try:
        fields = read_manifest(output / "geometry" / GEOMETRY_MANIFEST_FILENAME)
        return manifest_version(fields)
    except (OSError, ValueError):
        return None


def _worker(workspace, step, action, patch, source, stage):
    from chipcompiler.engine.workspace.edit.worker import run_worker

    request = {
        "action": action,
        "patch": patch,
        "source": str(source),
        "tech": str(workspace.pdk.tech or ""),
        "lefs": list(map(str, workspace.pdk.lefs)),
        "config": str(workspace.config["db"]),
        "geometry_schema_version": _geometry_schema_version(source.parent),
        "thumbnail": step.output.image is not None,
        "clock_stage": clock_tree_stage_for_step(workspace, step.name),
    }
    result = run_worker(request, stage)
    if result.get("ok") is False:
        diagnostics = result.get("diagnostics", [])
        error = next((entry for entry in diagnostics if entry.get("severity") == "error"), {})
        raise WorkspaceLifecycleError(
            error.get("code", "edit_rejected"), error.get("message", "Layout edit rejected"), result
        )
    return result


def query(directory, step, *, patch=None, action="inspect", net=None, domain=None):
    check_step(step)
    if action == "verify":
        if domain is not None or net is not None:
            raise ValueError("Shape filters require inspect")
        patch = validate_patch(patch, step)
    with workspace_lock(directory), TemporaryDirectory() as temp:
        recover_workspace_file_transaction(directory)
        workspace = read_committed_workspace(directory)
        source = routes.route_source(workspace, step)
        if source:
            return routes.query_routes(
                workspace, step, source, Path(temp), action, patch, net, domain
            )
        if net is not None or domain is not None:
            raise ValueError("Shape inspection requires an ECCDB snapshot")
        selected, output = _load_step(workspace, step)
        return _worker(workspace, selected, action, patch, output, Path(temp))


def mutate(
    directory,
    step,
    *,
    action,
    patch=None,
    expected_revision=None,
    command_id="",
    no_wait=False,
    commit_step_output=True,
):
    root = Path(directory).resolve()
    check_step(step)
    if action == "apply":
        patch = validate_patch(patch, step)
    elif action not in ("reset", "undo"):
        raise ValueError("Unknown edit mutation")
    fingerprint = workspace_command_fingerprint(
        "edit." + action, patch, [step, commit_step_output], expected_revision
    )
    with workspace_lock(root, blocking=not no_wait):
        recover_workspace_file_transaction(root)
        if command_id:
            previous = command_retry_record(root, command_id, fingerprint)
            if previous:
                return previous["metadata"]
        workspace = read_committed_workspace(root)
        flow = EngineFlow(workspace)
        snapshot = read_engineering_snapshot(workspace)
        revision = snapshot["workspaceRevision"]
        if expected_revision is not None and expected_revision != revision:
            raise WorkspaceLifecycleError(
                "revision_conflict",
                f"Expected revision {expected_revision}, current revision {revision}",
                {
                    "actualWorkspaceRevision": revision,
                    "expectedWorkspaceRevision": expected_revision,
                },
            )
        if routes.route_source(workspace, step):
            return routes.edit_routes(
                workspace,
                step,
                snapshot,
                command_id,
                fingerprint,
                action=action,
                patch=patch,
                commit_step_output=commit_step_output,
            )
        if action == "undo":
            raise ValueError("Undo requires an ECCDB route snapshot")
        reset = action == "reset"
        selected, output = _load_step(workspace, step, resetting=reset)
        backup = output.with_suffix("").with_suffix(".pre_edit.def.gz")
        geometry = output.parent / "geometry"
        history = root / "config" / f"edit_{step}.json"
        tcl = history.with_suffix(".tcl")
        record = {
            "step": step,
            "workspace_revision": revision,
            "applied_count": 0,
            "diagnostics": [],
            "summary": {},
            "modified_nets": [],
            "modified_special_nets": [],
            "geometry_manifest_path": str(geometry / GEOMETRY_MANIFEST_FILENAME),
            "edit_json_path": str(history),
            "edit_tcl_path": str(tcl),
        }
        if reset and not backup.exists():
            if history.exists() or tcl.exists():
                raise WorkspaceLifecycleError(
                    "edit_backup_missing", "Original DEF backup is missing"
                )
            record["message"] = "No edits to reset"
            if command_id:
                with WorkspaceFileTransaction.begin(root, [root / "home/workspace-commands.json"]):
                    write_workspace_command(
                        root, command_id, fingerprint, snapshot["workspaceId"], revision, record
                    )
            return record
        with TemporaryDirectory(dir=output.parent, prefix=".edit-") as temp:
            stage = Path(temp)
            result = _worker(workspace, selected, action, patch, backup if reset else output, stage)
            replacements = {output: stage / "edited.def.gz"}
            removals = []
            if reset:
                shutil.copy2(backup, replacements[output])
                removals = [backup, history, tcl]
            else:
                if not backup.exists():
                    shutil.copy2(output, stage / "backup.def.gz")
                    replacements[backup] = stage / "backup.def.gz"
                _stage_history(root, step, stage, result.pop("canonical_patch"))
                replacements[history] = stage / "history.json"
                replacements[tcl] = stage / "history.tcl"
            if step == "filler":
                gds = output.with_name(f"{workspace.design.name}_filler.gds")
                if gds.exists() or gds.is_symlink():
                    removals.append(gds)
                removals.extend(routes.filler_metadata(gds))
            if selected.output.image:
                replacements[selected.output.image] = stage / "thumbnail.png"
            record.update(result)
            paths = [
                *replacements,
                *removals,
                geometry,
                root / "home" / SNAPSHOT_FILENAME,
                root / "home/workspace-commands.json",
                workspace.flow.path,
            ]
            paths.extend(
                root / recorded_step_directory(row) / "state.json" for row in workspace.flow.steps()
            )
            with WorkspaceFileTransaction.begin(root, paths):
                for destination, source in replacements.items():
                    source.replace(destination)
                for path in removals:
                    path.unlink(missing_ok=True)
                _publish_geometry(stage / "geometry", geometry)
                if reset or commit_step_output:
                    rerun.invalidate_after(flow, step)
                else:
                    rerun.invalidate_from(flow, step)
                updated = refresh_engineering_snapshot(
                    workspace,
                    workspace_id=snapshot["workspaceId"],
                    cause="workspace.edit." + action,
                )
                record["workspace_revision"] = updated["workspaceRevision"]
                write_workspace_command(
                    root,
                    command_id,
                    fingerprint,
                    snapshot["workspaceId"],
                    record["workspace_revision"],
                    record,
                )
            return record


def _stage_history(root, step, stage, canonical):
    prior = _history(root, step)
    dbu = canonical["dbu_per_micron"]
    if prior["units"] == "dbu" and prior.get("dbu_per_micron", dbu) != dbu:
        raise WorkspaceLifecycleError("dbu_mismatch", "Saved edits use a different DBU scale")
    canonical["ops"] = canonical_patch(prior, dbu)["ops"] + canonical["ops"]
    (stage / "history.json").write_text(json.dumps(canonical, indent=2) + "\n")
    (stage / "history.tcl").write_text(render_tcl(canonical))


def _publish_geometry(source, destination):
    if not destination.exists():
        source.replace(destination)
        return
    with TemporaryDirectory(dir=destination.parent, prefix=".geometry-") as sibling:
        source.replace(sibling)
        exchange_directories(destination, Path(sibling))
