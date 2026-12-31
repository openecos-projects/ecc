"""Local view of a verified generation inherited by a continuation.

Original paths are names, never locations to open. A different workspace's
directory can name an artifact only when the fork recorded that exact producer,
generation and manifest. Consumers still pin and verify the local artifacts.
"""

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from chipcompiler.data.handshake.messages import DesignFiles, StepResponse
from chipcompiler.data.signoff.lineage import (
    inherited_directory,
    original_outputs,
    response_paths,
    retained_provider_directory,
)
from chipcompiler.data.workspace.provenance import (
    bounded_origin,
    read_upstream_provenance,
    upstream_provenance_path,
)
from chipcompiler.storage.generation.metadata import GenerationHead
from chipcompiler.utility import json_read


def _inherited_directory(directory: Path, head: GenerationHead) -> Path | None:
    workspace = directory.parent
    path = upstream_provenance_path(workspace)
    ledger = path.parent / "flow.json"
    if any(item.is_symlink() for item in (directory, path.parent, path, ledger)):
        return None
    # Only read the saved ledger here. Reconciliation of unrelated live step
    # results during a parallel run is outside the artifact reader's scope.
    steps = json_read(ledger).get("steps")
    if not isinstance(steps, list):
        return None
    proof = read_upstream_provenance(workspace)
    if proof and all(isinstance(row, dict) and row.get("name") != head.step_id for row in steps):
        return retained_provider_directory(
            bounded_origin(proof) or {},
            step=head.step_id,
            directory=directory.name,
            generation_id=head.active_generation_id,
            manifest_sha256=head.manifest_sha256,
        )
    return inherited_directory(
        proof,
        steps,
        step=head.step_id,
        directory=directory.name,
        generation_id=head.active_generation_id,
        manifest_sha256=head.manifest_sha256,
    )


def local_response(
    directory: Path, head: GenerationHead, response: StepResponse
) -> StepResponse | None:
    """Project only a complete, single-origin set of committed output names."""
    design = response.design
    paths = response_paths(response)
    if all(path.is_relative_to(directory) for path in paths):
        return response
    source = _inherited_directory(directory, head)
    if source is None or not original_outputs(paths, source):
        return None
    local = {path: directory / path.relative_to(source) for path in paths}
    return replace(
        response,
        design=DesignFiles(
            def_=local[design.def_] if design.def_ else None,
            verilog=local[design.verilog] if design.verilog else None,
            gds=local[design.gds] if design.gds else None,
            db=local[design.db] if design.db else None,
        ),
        outputs=MappingProxyType(
            {key: tuple(local[path] for path in group) for key, group in response.outputs.items()}
        ),
    )
