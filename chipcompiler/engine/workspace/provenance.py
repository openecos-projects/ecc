"""Persisted upstream lineage and artifact fingerprint metadata for derived workspaces."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.data.signoff.evidence import accepted_attempt_id, inherited_layout_mismatches
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.provenance import (
    UPSTREAM_PROVENANCE_FILENAME as UPSTREAM_PROVENANCE_FILENAME,
)
from chipcompiler.data.workspace.provenance import (
    UPSTREAM_PROVENANCE_SCHEMA_VERSION,
)
from chipcompiler.data.workspace.provenance import (
    read_upstream_provenance as read_upstream_provenance,
)
from chipcompiler.data.workspace.provenance import (
    upstream_provenance_path as upstream_provenance_path,
)
from chipcompiler.data.workspace.provenance import (
    write_upstream_provenance as write_upstream_provenance,
)
from chipcompiler.storage.artifacts.handshake import load_verified_response
from chipcompiler.storage.artifacts.request import generation_bound, resolve_verified_entry_artifact
from chipcompiler.storage.artifacts.retained import is_unpublished_output
from chipcompiler.utility import file_digest

_LAYOUT_INTEGRITY_ROLES = (
    ("verilog", "_filler.v.gz"),
    ("def", "_filler.def.gz"),
    ("gds", "_filler.gds"),
)


def _digest_entry(
    workspace_dir: Path, path: Path | None, records: Sequence[Mapping[str, object]] = ()
) -> dict[str, Any] | None:
    content = resolve_verified_entry_artifact(workspace_dir, records, path, strict=True)
    if path is None or content is None:
        return None
    digest = file_digest(content)
    if digest is None:
        raise WorkspaceLifecycleError("workspace_invalid", f"Cannot digest artifact: {path}")
    sha256, size_bytes = digest
    return {
        "path": str(
            path.relative_to(workspace_dir) if path.is_relative_to(workspace_dir) else path
        ),
        "sha256": sha256,
        "size_bytes": size_bytes,
    }


def _step_output_digests(
    workspace_dir: Path, design: str, record: Mapping[str, Any], *, staging: Path, retain_lec: bool
) -> dict[str, Any]:
    """Verify staged layout mirrors and any physical evidence backing an inherited LEC."""
    directory = workspace_dir / record["directory"]
    candidates: dict[str, Path | None] = {}
    if generation_bound(directory, record):
        response = load_verified_response(
            directory,
            expected_step=StepEnum.FILLER.value,
            expected_attempt_id=record.get("active_generation_id"),
            expected_manifest_sha256=record.get("manifest_sha256"),
            require_success=True,
            require_committed=True,
        )
        if response is None or response.design.verilog is None:
            raise WorkspaceLifecycleError("workspace_invalid", "Cannot verify committed filler")
        candidates = {
            "verilog": response.design.verilog,
            "def": response.design.def_,
            "gds": response.design.gds,
        }
    # Generation-backed mirrors in staging contain only verified manifest files,
    # including optional layout outputs that older responses did not name.
    output = staging / record["directory"] / "output"
    for role, suffix in _LAYOUT_INTEGRITY_ROLES:
        if candidates.get(role) is not None:
            continue
        candidate = output / f"{design}{suffix}"
        if not candidate.is_file():
            matches = list(output.glob(f"*{suffix}"))
            if len(matches) != 1:
                continue
            candidate = matches[0]
        candidates[role] = directory / "output" / candidate.name

    # Re-running LEC can restore inputs from the sealed generation. Carrying
    # a proof forward must also authenticate the layout it was issued for.
    roots = {staging, workspace_dir} if retain_lec else {staging}
    outputs = {}
    for role, path in candidates.items():
        digest = _digest_entry(workspace_dir, path, [record])
        if digest is None:
            continue
        expected = digest["sha256"], digest["size_bytes"]
        if any(file_digest(root / digest["path"]) != expected for root in roots):
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Inherited filler {role} output is missing or diverged"
            )
        outputs[role] = digest
    return outputs


def _inherited_step_map(
    workspace: Any,
    *,
    source_workspace_id: str,
    inherited_step_names: Sequence[str],
    prior_provenance: Mapping[str, Any] | None,
    attempt_workspace_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    prior_steps = (
        prior_provenance.get("inherited_steps", {}) if isinstance(prior_provenance, Mapping) else {}
    )
    if not isinstance(prior_steps, Mapping):
        prior_steps = {}
    directories = StepDirectories.of(workspace)
    staging = Path(workspace.directory)
    source = attempt_workspace_dir or staging
    records = {
        str(record.get("name")): record
        for record in workspace.flow.steps()
        if isinstance(record, Mapping) and record.get("name")
    }
    inherited: dict[str, dict[str, Any]] = {}
    for step_name in inherited_step_names:
        record = records.get(step_name)
        if not isinstance(record, Mapping):
            continue
        state = str(record.get("state", ""))
        step_dir_name = directories.name(step_name)
        prior_entry = prior_steps.get(step_name)
        attempt_id = record.get("active_generation_id") or accepted_attempt_id(
            source / step_dir_name
        )
        prior_attempt_id = (
            prior_entry.get("attempt_id") if isinstance(prior_entry, Mapping) else None
        )
        # A previously inherited step may have been rerun in this parent.
        # Carry the original producer forward only for the same generation.
        identity = {
            key: record[key]
            for key in ("active_generation_id", "manifest_sha256")
            if record.get(key)
        }
        origin_ws = source_workspace_id
        prior_outputs = None
        if (
            isinstance(prior_entry, Mapping)
            and prior_entry.get("source_workspace_id")
            and (not prior_attempt_id or prior_attempt_id == attempt_id)
            and prior_entry.get("directory") == step_dir_name
            and all(prior_entry.get(key) == value for key, value in identity.items())
        ):
            origin_ws = str(prior_entry["source_workspace_id"])
            prior_outputs = prior_entry.get("outputs")
        entry: dict[str, Any] = {
            "source_workspace_id": origin_ws,
            "state": state,
            "directory": step_dir_name,
        }
        if attempt_id:
            entry["attempt_id"] = attempt_id
        if state == StateEnum.Success.value:
            entry.update(identity)
            if step_name == StepEnum.FILLER.value:
                design = getattr(getattr(workspace, "design", None), "name", "")
                lec = SkippableStepEnum.POST_ROUTE_LEC.value
                digests = _step_output_digests(
                    source,
                    design,
                    record,
                    staging=staging,
                    retain_lec=lec in inherited_step_names
                    and records[lec]["state"] == StateEnum.Success.value,
                )
                if prior_outputs is not None and digests != prior_outputs:
                    raise WorkspaceLifecycleError(
                        "workspace_invalid", "Inherited filler outputs changed during fork"
                    )
                if digests:
                    entry["outputs"] = digests
        inherited[step_name] = entry
    return inherited


def _extend_lineage_chain(
    prior_provenance: Mapping[str, Any] | None,
    *,
    source_workspace_id: str,
    source_workspace_path: Path,
    branch_step: str,
    mode: str,
) -> list[dict[str, str]]:
    chain: list[dict[str, str]] = []
    if isinstance(prior_provenance, Mapping):
        existing = prior_provenance.get("lineage_chain")
        if isinstance(existing, list):
            for hop in existing:
                if isinstance(hop, Mapping) and hop.get("workspace_id"):
                    chain.append(
                        {
                            "workspace_id": str(hop["workspace_id"]),
                            "workspace_path": str(hop.get("workspace_path", "")),
                            "branch_step": str(hop.get("branch_step", "")),
                            "mode": str(hop.get("mode", "")),
                        }
                    )
    chain.append(
        {
            "workspace_id": source_workspace_id,
            "workspace_path": str(source_workspace_path),
            "branch_step": branch_step,
            "mode": mode,
        }
    )
    return chain


def entry_input_digests(
    workspace_dir: Path,
    entry_verilog: Path | None,
    entry_def: Path | None,
    golden_verilog: Path | None,
    *,
    records: Sequence[Mapping[str, object]] = (),
    unpublished_roles: Collection[str] = (),
) -> dict[str, Any]:
    entry_inputs: dict[str, Any] = {}
    for key, path in (
        ("verilog", entry_verilog),
        ("def", entry_def),
        ("golden_verilog", golden_verilog),
    ):
        if (
            key in unpublished_roles
            and path
            and is_unpublished_output(workspace_dir, path, records)
        ):
            continue
        digest = _digest_entry(workspace_dir, path, records)
        if digest is not None:
            entry_inputs[key] = digest
    return entry_inputs


def build_upstream_provenance(
    workspace: Any,
    *,
    mode: str,
    source_workspace_id: str,
    source_workspace_path: Path,
    branch_step: str,
    entry_step: str,
    end_step: str,
    inherited_step_names: Sequence[str],
    entry_verilog: Path | None = None,
    entry_def: Path | None = None,
    golden_verilog: Path | None = None,
    prior_provenance: Mapping[str, Any] | None = None,
    attempt_workspace_dir: Path | None = None,
) -> dict[str, Any]:
    """Build the ``home/upstream_provenance.json`` document for a derived workspace."""
    return {
        "schema_version": UPSTREAM_PROVENANCE_SCHEMA_VERSION,
        "mode": mode,
        "source_workspace_id": source_workspace_id,
        "source_workspace_path": str(source_workspace_path),
        "branch_step": branch_step,
        "entry_step": entry_step,
        "end_step": end_step,
        "entry_inputs": entry_input_digests(
            Path(workspace.directory), entry_verilog, entry_def, golden_verilog
        ),
        "inherited_steps": _inherited_step_map(
            workspace,
            source_workspace_id=source_workspace_id,
            inherited_step_names=inherited_step_names,
            prior_provenance=prior_provenance,
            attempt_workspace_dir=attempt_workspace_dir,
        ),
        "lineage_chain": _extend_lineage_chain(
            prior_provenance,
            source_workspace_id=source_workspace_id,
            source_workspace_path=source_workspace_path,
            branch_step=branch_step,
            mode=mode,
        ),
    }


def drop_inherited_steps(workspace_dir: Path | str, step_names: Iterable[str]) -> None:
    """Forget inherited producers for steps whose local evidence was invalidated."""
    provenance = read_upstream_provenance(workspace_dir)
    if provenance is None:
        return
    inherited = provenance.get("inherited_steps")
    if not isinstance(inherited, dict):
        return
    removed = set(step_names).intersection(inherited)
    if not removed:
        return
    provenance["inherited_steps"] = {
        name: entry for name, entry in inherited.items() if name not in removed
    }
    write_upstream_provenance(workspace_dir, provenance)


def verify_inherited_layout_integrity(
    workspace: Any, provenance: Mapping[str, Any] | None
) -> list[dict[str, str]]:
    return inherited_layout_mismatches(Path(workspace.directory), provenance)
