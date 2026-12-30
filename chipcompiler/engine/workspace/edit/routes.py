"""Publish a Native route snapshot under the workspace transaction lock."""

import hashlib
import json
import re
import shutil
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory

from chipcompiler.analysis.qor import REPORT_FILENAME
from chipcompiler.data.artifacts.gds import gds_merge_metadata_path
from chipcompiler.data.flow.controls import geometry_snapshot_codec
from chipcompiler.data.handshake.codec import load_request, load_response
from chipcompiler.data.handshake.messages import ResponseStatus
from chipcompiler.data.step import recorded_step_directory
from chipcompiler.data.types import StateEnum, StepEnum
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
from chipcompiler.engine.workspace.commands import read_workspace_commands, save_workspace_commands
from chipcompiler.engine.workspace.lifecycle import (
    WorkspaceLifecycleError,
    command_retry_record,
    read_committed_workspace,
    workspace_command_fingerprint,
    write_workspace_command,
)
from chipcompiler.tools.chip_viewer import render_thumbnail
from chipcompiler.tools.ecc.gds_merge import pdk_gds_files
from chipcompiler.tools.ecc.gds_provenance import provenance_path
from chipcompiler.utility.workspace_lock import workspace_lock

from . import worker
from .patch import DOMAINS, check_step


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


def route_history(root, source, step, digest=None):
    history = source.with_name("route-history.json")
    current = digest or _digest(source)
    result = {"schema_version": 2, "backend": "eccdb", "step": step, "sha256": current, "ops": []}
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
        result["ops"] = ops
        if "gds_pdk_sha256" in record:
            value = record["gds_pdk_sha256"]
            if (
                step != StepEnum.FILLER
                or not isinstance(value, str)
                or not re.fullmatch("[0-9a-f]{64}", value)
            ):
                raise ValueError("Invalid Filler GDS PDK fingerprint")
            result["gds_pdk_sha256"] = value
    receipt = _route_receipts(read_workspace_commands(root)).get(step)
    if result["ops"]:
        if not receipt:
            raise WorkspaceLifecycleError("revision_conflict", "Missing route history receipt")
        if receipt != _history_receipt(result, source.parents[1]):
            raise WorkspaceLifecycleError(
                "revision_conflict", "Route history and receipt describe different inputs"
            )
    elif receipt and not _republished(source, step, receipt):
        raise WorkspaceLifecycleError(
            "revision_conflict", "Missing route history for edited snapshot"
        )
    return result


def _republished(source, step, receipt):
    # Inverse moves can produce the same EDB as a clean rerun. Only a new,
    # successful request/response pair can supersede the missing undo stack.
    folder = source.parents[1]
    response = load_response(folder)
    if (
        response is None
        or response.status is not ResponseStatus.SUCCESS
        or response.attempt_id == receipt["attemptId"]
        or response.step != step
        or response.design.db != source
    ):
        return False
    request = load_request(folder)
    return (
        request.directory == folder
        and request.step == response.step
        and request.tool == response.tool
        and request.attempt_id == response.attempt_id
    )


def _pdk_file_version(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def filler_metadata(gds: Path) -> list[Path]:
    return [
        path
        for path in (gds_merge_metadata_path(gds), provenance_path(gds))
        if path.exists() or path.is_symlink()
    ]


def _filler_gds_options(pdk, gds, history):
    mapping = pdk.mapping_file
    libraries = [Path(path) for path in pdk.gds or pdk_gds_files(pdk)]
    if not mapping or not Path(mapping).is_file():
        raise WorkspaceLifecycleError(
            "revision_conflict", "Missing PDK layer mapping file. Restore the original PDK."
        )
    if any(not path.is_file() for path in libraries):
        raise WorkspaceLifecycleError(
            "revision_conflict", "Missing PDK GDS library. Restore the original PDK."
        )

    # A chain of EDB checkpoints shares one export environment. Hash fixed-size
    # content digests in merge order, never read paths from the history file.
    fingerprint = hashlib.sha256()
    versions = {}
    for path in [Path(mapping), *libraries]:
        versions[path] = _pdk_file_version(path)
        fingerprint.update(bytes.fromhex(_digest(path)))
    digest = fingerprint.hexdigest()
    if history.setdefault("gds_pdk_sha256", digest) != digest:
        raise WorkspaceLifecycleError(
            "revision_conflict",
            "Filler GDS mapping or libraries changed. Restore the original PDK.",
        )
    options = {
        "previous": str(gds),
        "layer_map_path": str(mapping),
        "lib_gds_paths": [str(path) for path in libraries],
    }
    return options, versions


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
    # A flow can keep the same states after an edit. The old score then
    # appears current to consumers that compare only the flow ledger.
    qor = root / "home" / REPORT_FILENAME
    if qor.is_file():
        targets[qor] = root / f"home/route-stale-qor-{revision}.json"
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
        return edit_routes(
            workspace, step, snapshot, command_id, fingerprint, action="publish", request=request
        )


def query_routes(workspace, step, source, stage, action, patch, net, domain):
    if action not in ("inspect", "verify"):
        raise ValueError("Unknown route query")
    if domain is not None and net is None:
        raise ValueError("--domain requires --net")
    if net is not None:
        domain = domain or ("pdn" if step == "post_floorplan" else "net")
        if domain not in DOMAINS[step] or not net.strip():
            raise ValueError("Invalid route domain or net")
    row = workspace.flow.get_step(step)
    if action == "verify" and (not row or row.get("state") != StateEnum.Success):
        raise WorkspaceLifecycleError(
            "step_output_not_published", f"{step} requires a successful output"
        )
    history = route_history(Path(workspace.directory), source, step)
    result = worker.run_worker(
        {
            "action": action + "_routes",
            "source": str(source),
            "step": step,
            "patch": patch,
            "net": net,
            "domain": domain,
        },
        stage,
    )
    result["workspace_revision"] = read_engineering_snapshot(workspace)["workspaceRevision"]
    return {**result, **history}


def _route_receipts(ledger):
    receipts = ledger.setdefault("routeCheckpoints", {})
    if not isinstance(receipts, dict) or any(
        not isinstance(value, dict) or set(value) != {"sha256", "fingerprint", "attemptId"}
        for value in receipts.values()
    ):
        raise WorkspaceLifecycleError("workspace_invalid", "Invalid route checkpoints")
    return receipts


def _history_receipt(history, folder):
    # The command ledger is separate from editable step outputs. Cover the
    # whole history, including the PDK used for Filler GDS regeneration.
    response = load_response(folder)
    return {
        "attemptId": response.attempt_id if response else None,
        "sha256": history["sha256"],
        "fingerprint": workspace_command_fingerprint("edit.checkpoint", history, None),
    }


def _save_history_receipt(root, folder, step, history):
    ledger = read_workspace_commands(root)
    receipts = _route_receipts(ledger)
    if history["ops"]:
        receipts[step] = _history_receipt(history, folder)
    else:
        receipts.pop(step, None)
    save_workspace_commands(root, ledger)


def _stage_candidate(root, source, stage, request, checkpoints):
    if request:
        commands = source.parents[1] / ".chip-viewer/layout-edit/commands" / request["bridge_id"]
        path = commands / f"routes-{request['command_id']}.edb"
        files = [(_file(root, path, staged=True), request["staged_sha256"])]
    else:
        files = [
            (_file(root, _checkpoint(source, op["revision"])), op["before"]) for op in checkpoints
        ]
    for i, (path, expected) in enumerate(files):
        candidate = stage / (f"before-{i}.edb" if i else "candidate.edb")
        shutil.copyfile(path, candidate)
        if _digest(candidate) != expected:
            raise ValueError("Staged snapshot digest mismatch")


def edit_routes(
    workspace,
    step,
    snapshot,
    command_id,
    fingerprint,
    *,
    action,
    request=None,
    patch=None,
    commit_step_output=True,
):
    if action not in {"apply", "publish", "reset", "undo"}:
        raise ValueError("Unknown route edit")
    restore = action in ("reset", "undo")
    root = Path(workspace.directory).resolve()
    revision = snapshot["workspaceRevision"]
    row = workspace.flow.get_step(step)
    if not row or not (
        row.get("state") == StateEnum.Success or (restore and row.get("state") == StateEnum.Unstart)
    ):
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
    history = route_history(root, source, step, current)
    ops = history["ops"]
    index = len(ops) - 1 if action == "undo" else 0
    if restore and not ops:
        raise WorkspaceLifecycleError("edit_backup_missing", "No ECCDB edits to restore")
    checkpoints = ops[index:] if restore else []
    layout = output / f"{workspace.design.name}_{step}.def.gz"
    image = output / "thumbnail.png"
    if layout.parent != output or layout.resolve() != layout or image.resolve() != image:
        raise ValueError("Invalid step output path")
    gds = output / f"{workspace.design.name}_{step}.gds"
    gds_options = None
    pdk_versions = {}
    if step == StepEnum.FILLER and (gds.exists() or gds.is_symlink()):
        _file(output, gds)
        gds_options, pdk_versions = _filler_gds_options(workspace.pdk, gds, history)
    elif "gds_pdk_sha256" in history:
        raise WorkspaceLifecycleError(
            "revision_conflict", "Filler GDS is missing. Restore it before editing routes."
        )
    with TemporaryDirectory(dir=output, prefix=".route-publish-") as directory_name:
        stage = Path(directory_name)
        (stage / ".ecc-route-stage").touch(exist_ok=False)
        if request or restore:
            _stage_candidate(root, source, stage, request, checkpoints)
        result = worker.run_worker(
            {
                "action": "restore_routes" if restore else action + "_routes",
                "patch": patch,
                "checkpoints": checkpoints,
                "source": str(source),
                "step": step,
                "codec": geometry_snapshot_codec(workspace),
                "export_def": layout.is_file(),
                "gds": gds_options,
            },
            stage,
        )
        bundle = stage / "design.edb"
        replacements = {source: bundle}
        if gds_options:
            replacements[gds] = stage / "layout.gds"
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
            if action == "apply":
                ops[-1]["patch"] = result.pop("canonical_patch")
        history["sha256"] = result["sha256"]
        ledger = output / "route-history.json"
        if ops:
            (stage / "history.json").write_text(json.dumps(history))
            replacements[ledger] = stage / "history.json"
        else:
            removals.append(ledger)
        if step == StepEnum.FILLER:
            # The old merge report and provenance describe the pre-edit geometry.
            removals.extend(filler_metadata(gds))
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
        # Check for concurrent replacement without hashing large libraries twice.
        if any(
            not path.is_file() or _pdk_file_version(path) != version
            for path, version in pdk_versions.items()
        ):
            raise WorkspaceLifecycleError(
                "revision_conflict", "PDK changed during GDS export. Restore the original PDK."
            )
        cause = "workspace.edit." + ("publish_routes" if request else action)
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
            keep_step = row["state"] == StateEnum.Success and (restore or commit_step_output)
            invalidate = rerun.invalidate_after if keep_step else rerun.invalidate_from
            invalidated = invalidate(EngineFlow(workspace), step)
            result["invalidated_steps"] = invalidated
            if invalidated:
                updated = invalidate_engineering_snapshot(
                    workspace,
                    workspace_id=snapshot["workspaceId"],
                    cause=cause,
                    first_invalidated_step=invalidated[0],
                    # Restoring a route does not republish invalidated upstream results.
                    preserve_pending=True,
                )
            else:
                updated = refresh_engineering_snapshot(
                    workspace,
                    workspace_id=snapshot["workspaceId"],
                    cause=cause,
                )
            result["workspace_revision"] = updated["workspaceRevision"]
            _save_history_receipt(root, folder, step, history)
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
