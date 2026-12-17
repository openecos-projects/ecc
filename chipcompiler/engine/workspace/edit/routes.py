"""Publish a Native route snapshot under the workspace transaction lock."""

import hashlib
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
        or revision < 0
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
        row = workspace.flow.get_step(step)
        if not row or row.get("state") != StateEnum.Success:
            raise WorkspaceLifecycleError(
                "step_output_not_published", f"{step} requires a successful output"
            )
        folder = root / recorded_step_directory(row)
        output = folder / "output"
        # A derived workspace may share read-only upstream files. Publication
        # replaces the directory entry and never writes into the shared inode.
        source = _file(root, output / "design.edb")
        _clear_interrupted_stages(output)
        commands = folder / ".chip-viewer/layout-edit/commands" / request["bridge_id"]
        staged = _file(root, commands / f"routes-{request['command_id']}.edb", staged=True)
        if _digest(source) != request["source_sha256"]:
            raise WorkspaceLifecycleError(
                "revision_conflict", "Source snapshot changed. Reopen the layout."
            )
        layout = output / f"{workspace.design.name}_{step}.def.gz"
        image = output / "thumbnail.png"
        if layout.parent != output or layout.resolve() != layout or image.resolve() != image:
            raise ValueError("Invalid step output path")
        with TemporaryDirectory(dir=output, prefix=".route-publish-") as directory_name:
            stage = Path(directory_name)
            (stage / ".ecc-route-stage").touch(exist_ok=False)
            candidate = stage / "candidate.edb"
            shutil.copyfile(staged, candidate)
            if _digest(candidate) != request["staged_sha256"]:
                raise ValueError("Staged snapshot digest mismatch")
            result = worker.run_worker(
                {
                    "action": "publish_routes",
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
            paths = [
                *replacements,
                root / "home" / SNAPSHOT_FILENAME,
                root / "home" / STALE_SNAPSHOT_FILENAME,
                root / "home/workspace-commands.json",
                workspace.flow.path,
                *(root / recorded_step_directory(s) / "state.json" for s in workspace.flow.steps()),
            ]
            if image.is_file() and image not in replacements:
                paths.append(image)
            if _digest(source) != request["source_sha256"]:
                raise WorkspaceLifecycleError(
                    "revision_conflict", "Source changed during publication"
                )
            with WorkspaceFileTransaction.begin(root, paths):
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
                        cause="workspace.edit.publish_routes",
                        first_invalidated_step=invalidated[0],
                    )
                else:
                    updated = refresh_engineering_snapshot(
                        workspace,
                        workspace_id=snapshot["workspaceId"],
                        cause="workspace.edit.publish_routes",
                    )
                result["workspace_revision"] = updated["workspaceRevision"]
                write_workspace_command(
                    root,
                    command_id,
                    fingerprint,
                    snapshot["workspaceId"],
                    result["workspace_revision"],
                    result,
                )
            return result
