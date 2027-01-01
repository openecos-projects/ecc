"""Bind worker-side native Replay operations only when the database is needed."""

from pathlib import Path

from chipcompiler.data.artifacts.names import GEOMETRY_MANIFEST_PATH
from chipcompiler.data.workspace.layout import EccStep
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.replay.operations import NativeCapture
from chipcompiler.tools.geometry import side_files, validate_manifest


def resolve_input_geometry(workspace: Workspace, step: WorkspaceStep) -> Path | None:
    """Follow the worker-bound DEF, never a guessed predecessor or a newer mirror."""
    from chipcompiler.tools.ecc.geometry_reuse import accepted_design

    if not isinstance(step, EccStep) or not step.input.def_:
        return None
    output = step.input.def_.parent
    manifest = output / GEOMETRY_MANIFEST_PATH
    if not manifest.is_file():
        # A lazy upstream generation has only a marker. Never use a materialized
        # public mirror in place of the generation bound to the worker.
        return None
    if output.parent.parent.name != ".generations":
        accepted = accepted_design(workspace, step)
        if accepted is None:
            return None
        manifest = accepted / GEOMETRY_MANIFEST_PATH
        validate_manifest(manifest)
        return manifest

    # bind_design_inputs holds the generation pin for the lifetime of this worker.
    # It verified the DEF, but the display artifacts also need to be verified.
    from chipcompiler.storage.generation.verify import (
        read_generation_head,
        verify_artifact_entry_file,
        verify_generation_head_and_manifest,
    )

    owner = output.parents[2]
    head = read_generation_head(owner)
    if head is None or owner.parent != workspace.directory:
        return None
    generation, inventory = verify_generation_head_and_manifest(owner, head)
    if output != generation / "output":
        return None
    fields = validate_manifest(manifest)
    entries = {entry.relative_path: entry for entry in inventory.files}
    for path in [manifest, *(manifest.parent / fields[k] for k in side_files(fields))]:
        entry = entries.get(path.relative_to(generation).as_posix())
        if entry is None:
            return None
        verify_artifact_entry_file(generation, generation.name, entry, require_sealed_inode=True)
    return manifest


def native_capture() -> NativeCapture:
    from chipcompiler.tools.ecc.metrics import build_metrics_db, save_qor_metrics
    from chipcompiler.tools.ecc.runner import create_db_engine

    return NativeCapture(create_db_engine, build_metrics_db, save_qor_metrics)
