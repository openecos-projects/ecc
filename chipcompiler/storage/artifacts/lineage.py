"""Local view of a verified generation inherited by a continuation.

Original paths are names, never locations to open. A different workspace's
directory can name an artifact only when the fork recorded that exact producer,
generation and manifest. Consumers still pin and verify the local artifacts.
"""

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from chipcompiler.data.handshake.messages import DesignFiles, StepResponse
from chipcompiler.data.signoff.evidence import read_upstream_provenance, upstream_provenance_path
from chipcompiler.data.types import StateEnum
from chipcompiler.storage.generation.metadata import GenerationHead


def _inherited_directory(directory: Path, head: GenerationHead) -> Path | None:
    workspace = directory.parent
    proof = upstream_provenance_path(workspace)
    if directory.is_symlink() or proof.parent.is_symlink() or proof.is_symlink():
        return None
    data = read_upstream_provenance(workspace)
    if (
        not data
        or type(data.get("schema_version")) is not int
        or data.get("mode") != "continuation"
    ):
        return None
    chain = data.get("lineage_chain")
    last = {
        "workspace_id": data.get("source_workspace_id"),
        "workspace_path": data.get("source_workspace_path"),
        "branch_step": data.get("entry_step"),
        "mode": "continuation",
    }
    if (
        not isinstance(chain, list)
        or not chain
        or chain[-1] != last
        or not all(isinstance(value, str) and value for value in last.values())
        or data.get("branch_step") != last["branch_step"]
    ):
        return None
    steps = data.get("inherited_steps")
    entry = steps.get(head.step_id) if isinstance(steps, dict) else None
    if (
        not isinstance(entry, dict)
        or entry.get("state") != StateEnum.Success.value
        or entry.get("directory") != directory.name
        or entry.get("active_generation_id") != head.active_generation_id
        or entry.get("manifest_sha256") != head.manifest_sha256
    ):
        return None
    origin = entry.get("source_workspace_id")
    if not isinstance(origin, str) or not origin:
        return None
    matches = [hop for hop in chain if isinstance(hop, dict) and hop.get("workspace_id") == origin]
    if len(matches) != 1 or matches[0].get("mode") != "continuation":
        return None
    source = matches[0].get("workspace_path")
    if not isinstance(source, str) or "\0" in source:
        return None
    root = Path(source)
    if not root.is_absolute() or not root.name or ".." in root.parts or str(root) != source:
        return None
    return root / directory.name


def local_response(
    directory: Path, head: GenerationHead, response: StepResponse
) -> StepResponse | None:
    """Project only a complete, single-origin set of committed output names."""
    design = response.design
    paths = [path for path in (design.def_, design.verilog, design.gds, design.db) if path]
    paths.extend(path for group in response.outputs.values() for path in group)
    if all(path.is_relative_to(directory) for path in paths):
        return response
    source = _inherited_directory(directory, head)
    if source is None or any(
        not path.is_relative_to(source / "output")
        or path == source / "output"
        or ".." in path.parts
        for path in paths
    ):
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
