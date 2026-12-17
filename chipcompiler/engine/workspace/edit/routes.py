"""Publish a Native route snapshot under the workspace transaction lock."""

import hashlib
import json
import re
import shutil
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory

from chipcompiler.data import StateEnum
from chipcompiler.data.flow.options import geometry_snapshot_codec
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.workspace.transaction import (
    WorkspaceFileTransaction,
    recover_workspace_file_transaction,
)
from chipcompiler.engine import rerun
from chipcompiler.engine.flow.runner import EngineFlow
from chipcompiler.engine.snapshot.store import (
    SNAPSHOT_FILENAME,
    STALE_SNAPSHOT_FILENAME,
    invalidate_engineering_snapshot,
    read_engineering_snapshot,
    refresh_engineering_snapshot,
)
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    command_retry_record,
    read_committed_workspace,
    workspace_command_fingerprint,
    write_workspace_command,
)
from chipcompiler.tools.chip_viewer import render_thumbnail
from chipcompiler.utility.workspace_lock import workspace_lock

from . import worker
from .patch import check_step


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_request(request, command_id, revision):
    if not isinstance(request, dict) or set(request) != {
        "bridge_id",
        "command_id",
        "source_sha256",
        "staged_sha256",
    }:
        raise ValueError("Invalid route publication request")
    bridge, number = request["bridge_id"], request["command_id"]
    if (
        type(revision) is not int
        or revision < 1
        or not isinstance(bridge, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", bridge)
        or type(number) is not int
        or not 0 <= number < 2**53
        or command_id != f"{bridge}:{number}"
        or any(
            not isinstance(request[k], str) or not re.fullmatch("[0-9a-f]{64}", request[k])
            for k in ("source_sha256", "staged_sha256")
        )
    ):
        raise ValueError("Invalid route publication identity, revision or digest")


def _file(root, path, *, staged=False):
    if (
        not path.is_relative_to(root)
        or path.resolve() != path
        or not path.is_file()
        or (staged and path.stat().st_nlink != 1)
    ):
        raise ValueError("Unsafe or missing route snapshot")
    return path


def _clear_interrupted_stages(output):
    # The workspace lock excludes another publisher. Only remove private
    # staging directories that we marked before writing any large files.
    for path in output.glob(".route-publish-*"):
        if path.is_symlink() or not path.is_dir():
            continue
        marker = path / ".ecc-route-stage"
        if marker.is_file() and not marker.is_symlink() and marker.stat().st_size == 0:
            shutil.rmtree(path)


def route_source(workspace, step):
    row = workspace.flow.get_step(step)
    if not row:
        return None
    root = Path(workspace.directory).resolve()
    source = root / recorded_step_directory(row) / "output/design.edb"
    return _file(root, source) if source.is_file() else None


def route_history(source, step, digest=None):
    history = source.with_name("route-history.json")
    current = digest or _digest(source)
    ops = []
    if history.exists():
        record = json.loads(_file(source.parent, history).read_bytes())
        if (
            not isinstance(record, dict)
            or record.get("schema_version") != 2
            or record.get("step") != step
            or not isinstance(record.get("ops"), list)
            or not record["ops"]
        ):
            raise ValueError("Invalid ECCDB route history")
        ops = record["ops"]
        previous = None
        for op in ops:
            if (
                not isinstance(op, dict)
                or type(op.get("revision")) is not int
                or any(
                    not isinstance(op.get(k), str) or not re.fullmatch("[0-9a-f]{64}", op[k])
                    for k in ("before", "after")
                )
                or op["revision"] < 1
                or type(op.get("applied_count")) is not int
                or op["applied_count"] < 1
                or (
                    previous
                    and (
                        op["revision"] <= previous["revision"] or op["before"] != previous["after"]
                    )
                )
            ):
                raise ValueError("Invalid ECCDB route history chain")
            previous = op
        if record.get("sha256") != current or (previous and previous["after"] != current):
            raise WorkspaceLifecycleError(
                "revision_conflict", "Route history does not match the current snapshot"
            )
    return {"schema_version": 2, "backend": "eccdb", "step": step, "sha256": current, "ops": ops}


def _checkpoint(source, revision):
    return source.with_name(f"route-before-{revision}.edb")


def _retire_analysis(folder, root, revision):
    # Only generated analysis directories are retired. Keep them out of the
    # live report and heatmap paths, including for readers outside the GUI.
    targets = {}
    for name in ("report", "analysis", "feature"):
        path = folder / name
        if path.is_symlink():
            raise ValueError("Unsafe analysis directory")
        if path.is_dir() and any(path.iterdir()):
            targets[path] = folder / f"route-stale-{name}-{revision}"
    checklist = root / "home/checklist.json"
    if checklist.is_file():
        targets[checklist] = root / f"home/route-stale-checklist-{revision}.json"
    return targets


def publish_routes(directory, step, request, *, command_id, expected_revision, no_wait=False):
    check_step(step)
    _check_request(request, command_id, expected_revision)
    root = Path(directory).resolve()
    fingerprint = workspace_command_fingerprint(
        "edit.publish-routes", request, [step], expected_revision
    )
    with workspace_lock(root, blocking=not no_wait):
        recover_workspace_file_transaction(root)
        previous = command_retry_record(root, command_id, fingerprint)
        if previous:
            return previous["metadata"]
        workspace = read_committed_workspace(root)
        snapshot = read_engineering_snapshot(workspace)
        revision = snapshot["workspaceRevision"]
        if expected_revision != revision:
            raise WorkspaceLifecycleError(
                "revision_conflict",
                "Workspace changed. Reopen the layout.",
                {
                    "actualWorkspaceRevision": revision,
                    "expectedWorkspaceRevision": expected_revision,
                },
            )
        return _publish_locked(workspace, step, snapshot, command_id, fingerprint, request=request)


def restore_routes(workspace, step, snapshot, command_id, fingerprint, action):
    return _publish_locked(workspace, step, snapshot, command_id, fingerprint, restore=action)


def _publish_locked(
    workspace, step, snapshot, command_id, fingerprint, *, request=None, restore=None
):
    root = Path(workspace.directory).resolve()
    revision = snapshot["workspaceRevision"]
    row = workspace.flow.get_step(step)
    if not row or row.get("state") != StateEnum.Success:
        raise WorkspaceLifecycleError(
            "step_output_not_published", f"{step} requires a successful output"
        )
    folder = root / recorded_step_directory(row)
    output = folder / "output"
    source = _file(root, output / "design.edb")
    _clear_interrupted_stages(output)
    current = _digest(source)
    if request and current != request["source_sha256"]:
        raise WorkspaceLifecycleError(
            "revision_conflict", "Source snapshot changed. Reopen the layout."
        )
    history = route_history(source, step, current)
    ops = history["ops"]
    if restore:
        if not ops:
            raise WorkspaceLifecycleError("edit_backup_missing", "No ECCDB edits to restore")
        index = len(ops) - 1 if restore == "undo" else 0
        staged = _file(root, _checkpoint(source, ops[index]["revision"]))
        expected = ops[index]["before"]
    else:
        assert request is not None
        commands = folder / ".chip-viewer/layout-edit/commands" / request["bridge_id"]
        staged = _file(root, commands / f"routes-{request['command_id']}.edb", staged=True)
        expected = request["staged_sha256"]
    layout = output / f"{workspace.design.name}_{step}.def.gz"
    image = output / "thumbnail.png"
    if layout.parent != output or layout.resolve() != layout or image.resolve() != image:
        raise ValueError("Invalid step output path")
    with TemporaryDirectory(dir=output, prefix=".route-publish-") as directory_name:
        stage = Path(directory_name)
        (stage / ".ecc-route-stage").touch(exist_ok=False)
        candidate = stage / "candidate.edb"
        shutil.copyfile(staged, candidate)
        if _digest(candidate) != expected:
            raise ValueError("Staged snapshot digest mismatch")
        result = worker.run_worker(
            {
                "action": "restore_routes" if restore else "publish_routes",
                "source": str(source),
                "step": step,
                "codec": geometry_snapshot_codec(workspace),
                "export_def": layout.is_file(),
            },
            stage,
        )
        bundle = stage / "design.edb"
        replacements = {source: bundle}
        if layout.is_file():
            replacements[layout] = stage / "layout.def.gz"
        try:
            if image.is_file() and render_thumbnail(bundle, stage / "thumbnail.png"):
                replacements[image] = stage / "thumbnail.png"
        except SubprocessError as exc:
            raise RuntimeError("Could not render the edited route thumbnail") from exc
        result.update(ok=True, step=step, sha256=_digest(bundle))
        if restore:
            result["database_path"] = str(source)
            removals = [_checkpoint(source, op["revision"]) for op in ops[index:]]
            del ops[index:]
        else:
            removals = []
            backup = _checkpoint(source, revision)
            if backup.exists():
                raise ValueError("Route checkpoint already exists")
            shutil.copyfile(source, stage / "before.edb")
            replacements[backup] = stage / "before.edb"
            ops.append(
                {
                    "revision": revision,
                    "before": current,
                    "after": result["sha256"],
                    "applied_count": result["applied_count"],
                }
            )
        history["sha256"] = result["sha256"]
        ledger = output / "route-history.json"
        if ops:
            (stage / "history.json").write_text(json.dumps(history))
            replacements[ledger] = stage / "history.json"
        else:
            removals.append(ledger)
        retired = _retire_analysis(folder, root, revision)
        for path in [output / f"{workspace.design.name}_{step}.png"]:
            if path.is_file() and path.parent == output and path != image:
                removals.append(path)
        paths = [
            *replacements,
            *removals,
            *retired,
            *retired.values(),
            root / "home" / SNAPSHOT_FILENAME,
            root / "home" / STALE_SNAPSHOT_FILENAME,
            root / "home/workspace-commands.json",
            workspace.flow.path,
            *(root / recorded_step_directory(s) / "state.json" for s in workspace.flow.steps()),
        ]
        if image.is_file() and image not in replacements:
            paths.append(image)
        if _digest(source) != current:
            raise WorkspaceLifecycleError("revision_conflict", "Source changed during publication")
        cause = "workspace.edit." + (restore or "publish_routes")
        with WorkspaceFileTransaction.begin(root, paths):
            for path, archive in retired.items():
                if archive.exists() or archive.is_symlink():
                    raise ValueError("Analysis archive already exists")
                path.replace(archive)
                if archive.is_dir():
                    path.mkdir()
            for path in removals:
                path.unlink()
            for target, artifact in replacements.items():
                artifact.replace(target)
            if image in paths and image not in replacements:
                image.unlink()
            invalidated = rerun.invalidate_after(EngineFlow(workspace), step)
            result["invalidated_steps"] = invalidated
            if invalidated:
                updated = invalidate_engineering_snapshot(
                    workspace,
                    workspace_id=snapshot["workspaceId"],
                    cause=cause,
                    first_invalidated_step=invalidated[0],
                )
            else:
                updated = refresh_engineering_snapshot(
                    workspace,
                    workspace_id=snapshot["workspaceId"],
                    cause=cause,
                )
            result["workspace_revision"] = updated["workspaceRevision"]
            if command_id:
                write_workspace_command(
                    root,
                    command_id,
                    fingerprint,
                    snapshot["workspaceId"],
                    result["workspace_revision"],
                    result,
                )
        return result
