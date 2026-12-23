"""Persisted upstream lineage and artifact fingerprint metadata for derived workspaces."""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.data.handshake import HandshakeError, ResponseStatus, load_response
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
from chipcompiler.utility import file_digest
from chipcompiler.data.signoff.lineage import inherited_directory
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.storage.artifacts.handshake import load_verified_response

_LAYOUT_INTEGRITY_ROLES = (
    ("verilog", "_filler.v.gz"),
    ("def", "_filler.def.gz"),
    ("gds", "_filler.gds"),
)


def validate_retained_lineage(
    source: Path, steps: Sequence[Mapping[str, Any]], retained: frozenset[str]
) -> None:
    """Check inherited generations before a second fork can issue a fresh proof."""
    if not retained.difference({"origin"}) or not upstream_provenance_path(source).exists():
        return
    prior = read_upstream_provenance(source)
    if not prior:
        raise WorkspaceLifecycleError("workspace_invalid", "Invalid upstream provenance")
    inherited = prior.get("inherited_steps")
    for step in steps:
        name, directory = step["name"], step["directory"]
        attempt = step.get("active_generation_id")
        manifest = step.get("manifest_sha256")
        if directory not in retained or step["state"] != StateEnum.Success.value:
            continue
        if not attempt and not manifest:
            continue  # Legacy ledgers retain their original, unverified status.
        entry = inherited.get(name) if isinstance(inherited, Mapping) else None
        same_generation = isinstance(entry, Mapping) and (
            entry.get("active_generation_id") == attempt or entry.get("manifest_sha256") == manifest
        )
        # A freshly rerun step is local. For carried generations also require
        # the previous proof, even for responses with no named output files.
        if (
            not attempt
            or not manifest
            or (
                same_generation
                and inherited_directory(
                    prior,
                    steps,
                    step=name,
                    directory=directory,
                    generation_id=attempt,
                    manifest_sha256=manifest,
                )
                is None
            )
            or load_verified_response(
                source / directory,
                expected_step=name,
                expected_attempt_id=attempt,
                expected_manifest_sha256=manifest,
                require_committed=True,
                require_success=True,
            )
            is None
        ):
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Cannot verify retained generation for step {name}"
            )


def _relative_text(workspace_dir: Path, path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(workspace_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def _digest_entry(workspace_dir: Path, path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    digest = file_digest(path)
    if digest is None:
        return None
    sha256, size_bytes = digest
    return {
        "path": _relative_text(workspace_dir, path),
        "sha256": sha256,
        "size_bytes": size_bytes,
    }


def _step_output_digests(workspace: Any, step_name: str, step_dir_name: str) -> dict[str, Any]:
    """Hash critical physical outputs for inherited signoff integrity checks."""
    if step_name != StepEnum.FILLER.value:
        return {}
    workspace_dir = Path(workspace.directory)
    design = getattr(getattr(workspace, "design", None), "name", "") or ""
    output_dir = workspace_dir / step_dir_name / "output"
    if not output_dir.is_dir():
        return {}
    outputs: dict[str, Any] = {}
    for role, suffix in _LAYOUT_INTEGRITY_ROLES:
        candidate = output_dir / f"{design}{suffix}" if design else None
        if candidate is None or not candidate.is_file():
            matches = sorted(output_dir.glob(f"*{suffix}"))
            candidate = matches[0] if len(matches) == 1 else None
        entry = _digest_entry(workspace_dir, candidate)
        if entry is not None:
            outputs[role] = entry
    return outputs


def _accepted_attempt_id(step_dir: Path) -> str | None:
    try:
        response = load_response(step_dir)
    except (HandshakeError, OSError):
        return None
    if response is not None and response.status is ResponseStatus.SUCCESS and response.attempt_id:
        return response.attempt_id
    return None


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
        attempt_id = _accepted_attempt_id(
            (attempt_workspace_dir or Path(workspace.directory)) / step_dir_name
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
        if (
            isinstance(prior_entry, Mapping)
            and prior_entry.get("source_workspace_id")
            and (not prior_attempt_id or prior_attempt_id == attempt_id)
            and prior_entry.get("directory") == step_dir_name
            and all(prior_entry.get(key) == value for key, value in identity.items())
        ):
            origin_ws = str(prior_entry["source_workspace_id"])
        entry: dict[str, Any] = {
            "source_workspace_id": origin_ws,
            "state": state,
            "directory": step_dir_name,
        }
        if attempt_id:
            entry["attempt_id"] = attempt_id
        if state == StateEnum.Success.value:
            entry.update(identity)
            digests = _step_output_digests(workspace, step_name, step_dir_name)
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
) -> dict[str, Any]:
    entry_inputs: dict[str, Any] = {}
    for key, path in (
        ("verilog", entry_verilog),
        ("def", entry_def),
        ("golden_verilog", golden_verilog),
    ):
        digest = _digest_entry(workspace_dir, path)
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
    """Verify inherited filler layout outputs still match their recorded SHA-256 digests.

    When a workspace forks after ``filler`` (for example from ``rcx``, ``sta``, or
    ``harden``), inherited ``drc``/``lvs``/``post_route_lec`` results are only
    valid while the filler DEF/Verilog/GDS remain byte-identical to what was
    inherited from the source workspace.
    """
    if not isinstance(provenance, Mapping) or provenance.get("mode") not in {
        "continuation",
        "bounded",
    }:
        return []
    inherited_steps = provenance.get("inherited_steps")
    if not isinstance(inherited_steps, Mapping):
        return []
    filler_entry = inherited_steps.get(StepEnum.FILLER.value)
    if not isinstance(filler_entry, Mapping):
        return []
    recorded_outputs = filler_entry.get("outputs")
    if not isinstance(recorded_outputs, Mapping) or not recorded_outputs:
        return []
    workspace_dir = Path(workspace.directory)
    # Pure bounded ranges can record an upstream filler without retaining it locally.
    if (
        provenance["mode"] == "bounded"
        and StepEnum.FILLER.value not in StepDirectories.at(workspace_dir).by_step
    ):
        return []
    mismatches: list[dict[str, str]] = []
    for role, expected in recorded_outputs.items():
        if not isinstance(expected, Mapping):
            continue
        rel_path = expected.get("path")
        expected_sha = expected.get("sha256")
        if not isinstance(rel_path, str) or not isinstance(expected_sha, str) or not expected_sha:
            continue
        candidate = workspace_dir / rel_path
        if not candidate.is_file():
            mismatches.append(
                {
                    "role": str(role),
                    "path": rel_path,
                    "reason": f"Inherited filler {role} output is missing.",
                }
            )
            continue
        actual = file_digest(candidate)
        if actual is None or actual[0] != expected_sha:
            mismatches.append(
                {
                    "role": str(role),
                    "path": rel_path,
                    "reason": (
                        f"Inherited filler {role} output changed after fork; "
                        "inherited DRC/LVS/LEC evidence is stale."
                    ),
                }
            )
    return mismatches
