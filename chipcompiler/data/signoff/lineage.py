"""Validate inherited producers, fork boundaries and original output names."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from chipcompiler.data.flow.definition import rtl2gds_step_names
from chipcompiler.data.step.names import is_step_directory_name
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.provenance import UPSTREAM_PROVENANCE_SCHEMA_VERSION

if TYPE_CHECKING:
    from chipcompiler.data.handshake.messages import StepResponse


def _source_root(
    doc: Mapping[str, Any], entry: Mapping[str, Any], boundaries: set[str]
) -> Path | None:
    chain = doc.get("lineage_chain")
    last = {
        "workspace_id": doc.get("source_workspace_id"),
        "workspace_path": doc.get("source_workspace_path"),
        "branch_step": doc.get("branch_step"),
        "mode": doc["mode"],
    }
    if not isinstance(chain, list) or not chain or chain[-1] != last:
        return None
    if doc["mode"] == "bounded":
        # A later analysis-only fork can retain a provider produced after the
        # physical handoff. Its chain must extend the same verified prefix.
        extended = entry.get("provider_chain", chain)
        if (
            not isinstance(extended, list)
            or extended[: len(chain)] != chain
            or not isinstance(extended[-1], dict)
            or extended[-1].get("mode") != "bounded"
        ):
            return None
        chain = extended
    owner = entry.get("source_workspace_id")
    source = None
    seen: set[str] = set()
    for item in chain:
        if not isinstance(item, dict):
            return None
        hop = cast(dict, item)
        key = hop.get("workspace_id")
        path = hop.get("workspace_path")
        branch = hop.get("branch_step")
        if (
            not isinstance(key, str)
            or not key
            or key in seen
            or not isinstance(path, str)
            or "\0" in path
            or not isinstance(branch, str)
            or not branch
            or hop.get("mode") not in ("continuation", "bounded")
        ):
            return None
        seen.add(key)
        root = Path(path)
        if not root.is_absolute() or not root.name or ".." in root.parts or str(root) != path:
            return None
        if key == owner:
            source = root
        # Earlier branches may have reset this step or selected a bounded flow.
        # From its actual producer onward every hop must have retained it.
        if source is not None and (
            branch not in boundaries
            or (doc["mode"] == "continuation" and hop["mode"] != "continuation")
        ):
            return None
    return source


def retained_provider_directory(
    origin: Mapping[str, Any],
    *,
    step: str,
    directory: str,
    generation_id: str,
    manifest_sha256: str,
) -> Path | None:
    """Only bounded analysis providers may be read outside the local ledger."""
    if step not in (StepEnum.RCX.value, StepEnum.POWER_ANALYSIS.value):
        return None
    entries = origin.get("inherited_steps")
    entry = entries.get(step) if isinstance(entries, Mapping) else None
    if (
        origin.get("schema_version") != UPSTREAM_PROVENANCE_SCHEMA_VERSION
        or origin.get("mode") != "bounded"
        or not isinstance(entry, Mapping)
        or entry.get("state") != StateEnum.Success.value
        or entry.get("directory") != directory
        or entry.get("active_generation_id") != generation_id
        or entry.get("manifest_sha256") != manifest_sha256
    ):
        return None
    order = rtl2gds_step_names()
    root = _source_root(origin, entry, set(order[order.index(step) + 1 :]))
    return root / directory if root else None


def inherited_directory(
    doc: Mapping[str, Any] | None,
    steps: Sequence[Mapping[str, Any]],
    *,
    step: str,
    directory: str,
    generation_id: object,
    manifest_sha256: object,
) -> Path | None:
    """Return an original directory name for comparison only. Never open this path."""
    if not doc or type(doc.get("schema_version")) is not int:
        return None
    names: list[str] = []
    for record in steps:
        name = record.get("name") if isinstance(record, Mapping) else None
        if not isinstance(name, str) or not name:
            return None
        names.append(name)
    branch = doc.get("entry_step")
    inherited = doc.get("inherited_steps")
    if (
        doc["schema_version"] != UPSTREAM_PROVENANCE_SCHEMA_VERSION
        or doc.get("mode") != "continuation"
        or doc.get("branch_step") != branch
        or branch not in names
        or step not in names
        or len(set(names)) != len(names)
        or not isinstance(inherited, Mapping)
        # A partial rerun drops only its own inherited claim.
        or not set(inherited).issubset(names[: names.index(branch)])
    ):
        return None
    prior = inherited.get(step)
    if (
        not isinstance(prior, Mapping)
        or not is_step_directory_name(directory)
        or not isinstance(generation_id, str)
        or not generation_id
        or not isinstance(manifest_sha256, str)
        or not manifest_sha256
    ):
        return None
    for record in (prior, steps[names.index(step)]):
        if (
            record.get("state") != StateEnum.Success.value
            or record.get("directory") != directory
            or record.get("active_generation_id") != generation_id
            or record.get("manifest_sha256") != manifest_sha256
        ):
            return None
    root = _source_root(doc, prior, set(names[names.index(step) + 1 :]))
    return root / directory if root else None


def response_paths(response: "StepResponse") -> tuple[Path, ...]:
    design = response.design
    files = (design.def_, design.verilog, design.gds, design.db)
    return tuple(path for path in files if path) + tuple(
        path for group in response.outputs.values() for path in group
    )


def original_outputs(paths: Sequence[Path], source: Path) -> bool:
    """Only single-origin descendants of the producing step's output can be relocated."""
    output = source / "output"
    return all(
        path.is_relative_to(output) and path != output and ".." not in path.parts for path in paths
    )
