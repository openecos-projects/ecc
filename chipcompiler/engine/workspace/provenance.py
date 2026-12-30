"""Persisted upstream lineage and artifact fingerprint metadata for derived workspaces."""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.data.handshake.messages import UpstreamResponse
from chipcompiler.data.signoff.evidence import accepted_attempt_id, inherited_layout_mismatches
from chipcompiler.data.signoff.lineage import inherited_directory
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.derive import DerivePlan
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
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.artifacts.handshake import (
    load_verified_response,
    verified_generation_outputs,
)
from chipcompiler.storage.artifacts.request import generation_bound, retained_provider_link
from chipcompiler.utility import file_digest

_LAYOUT_INTEGRITY_ROLES = (
    ("verilog", "_filler.v.gz"),
    ("def", "_filler.def.gz"),
    ("gds", "_filler.gds"),
)


def validate_retained_lineage(
    source: Path, steps: Sequence[Mapping[str, Any]], plan: DerivePlan, prior: dict[str, Any] | None
) -> dict[str, dict[Path, Path]]:
    """Check retained proofs and resolve bounded outputs before copying any mirrors."""
    if not plan.hardlink_dirs.difference({"origin"}):
        return {}
    if prior is None and upstream_provenance_path(source).exists():
        raise WorkspaceLifecycleError("workspace_invalid", "Invalid upstream provenance")
    inherited = (prior or {}).get("inherited_steps")
    outputs = {}
    for step in steps:
        name, directory = step["name"], step["directory"]
        if directory not in plan.hardlink_dirs or not generation_bound(source / directory, step):
            continue
        if plan.mode != "bounded" and not prior:
            # Ordinary continuations verify their local copy against the new proof.
            continue
        attempt = step.get("active_generation_id")
        manifest = step.get("manifest_sha256")
        entry = inherited.get(name) if isinstance(inherited, Mapping) else None
        same_generation = isinstance(entry, Mapping) and (
            entry.get("active_generation_id") == attempt or entry.get("manifest_sha256") == manifest
        )
        # Even a response with no output paths must retain its original producer.
        if (
            step["state"] != StateEnum.Success.value
            or not attempt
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
        ):
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Cannot verify retained generation for step {name}"
            )
        if plan.mode == "bounded":
            link = UpstreamResponse(directory, attempt, manifest, require_committed=True)
            outputs[directory] = _verified_outputs(source, name, link)
        elif (
            load_verified_response(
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

    # A previous bounded fork may already have removed the provider's ledger row.
    directories = StepDirectories.from_records(source, steps)
    for name in (StepEnum.RCX.value, StepEnum.POWER_ANALYSIS.value):
        directory = directories.name(name)
        if name not in directories.by_step and directory in plan.retained_dirs:
            link = retained_provider_link(source / directory, name)
            if link is not None:
                outputs[directory] = _verified_outputs(source, name, link)
    return outputs


def _verified_outputs(source: Path, name: str, link: UpstreamResponse) -> dict[Path, Path]:
    try:
        return verified_generation_outputs(source / link.step_directory, name, link)
    except (WorkspaceError, OSError, ValueError) as exc:
        raise WorkspaceLifecycleError(
            "workspace_invalid", f"Cannot verify retained generation for step {name}: {exc}"
        ) from exc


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
        attempt_id = record.get("active_generation_id") or accepted_attempt_id(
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
    return inherited_layout_mismatches(Path(workspace.directory), provenance)
