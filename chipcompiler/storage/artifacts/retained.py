"""Verify inherited generation bindings and outputs for fork preview and publication."""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.handshake.inputs import step_inputs
from chipcompiler.data.handshake.messages import UpstreamResponse
from chipcompiler.data.signoff.evidence import inherited_layout_mismatches
from chipcompiler.data.signoff.lineage import inherited_directory
from chipcompiler.data.step import StepDirectories, recorded_step_directory
from chipcompiler.data.types import LEC_STEP_TOOLS, StateEnum, StepEnum
from chipcompiler.data.workspace.derive import RETAINED_ANALYSIS_PROVIDERS, DerivePlan
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.data.workspace.models import Workspace, WorkspaceStep
from chipcompiler.data.workspace.provenance import upstream_provenance_path
from chipcompiler.data.workspace.range import (
    entry_golden_verilog,
    range_requires_def,
    validate_entry_outputs,
    validate_lec_golden,
)
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.generation.verify import (
    read_generation_head,
    verify_generation_head_and_manifest,
)

from .handshake import verify_generation_outputs
from .request import generation_bound, resolve_verified_entry_artifact, retained_provider_link


def validate_source_entry(
    workspace: Workspace,
    plan: DerivePlan,
    steps: Iterable[tuple[FlowStepEntry, WorkspaceStep | None]],
) -> None:
    """Validate the source handoff before copying can change file identity."""
    source = workspace.directory
    records = workspace.flow.steps()
    selected = [row for row in records if row["name"] in plan.reset_steps]
    first = selected[0]
    name = first["name"]
    if name == StepEnum.SYNTHESIS.value:
        return
    continuation = plan.mode == "continuation"
    lec = first["tool"] in LEC_STEP_TOOLS
    earlier = []
    entry = None
    for row, step in steps:
        if row["name"] == name:
            entry = step
            break
        earlier.append(step)
    golden = entry_golden_verilog(workspace, first, earlier, entry=entry)
    if not lec:
        if (
            golden.declared
            and resolve_verified_entry_artifact(source, records, golden.path) is None
        ):
            raise WorkspaceLifecycleError(
                "step_input_missing", f"Cannot verify declared golden netlist: {golden.path}"
            )
        if continuation:
            # Physical continuations retain the upstream flow, including unstarted steps.
            return

    if entry is None:
        raise WorkspaceLifecycleError("workspace_invalid", f"Cannot resolve inputs for {name}")
    inputs = step_inputs(entry)

    def verified(path: Path | None) -> Path | None:
        return resolve_verified_entry_artifact(source, records, path, strict=continuation)

    gate = verified(inputs.design.verilog)
    if continuation and gate is None:
        # No gate has been produced yet. A failed generation check already raised above.
        return
    require_def = range_requires_def(selected)
    gate = validate_entry_outputs(
        gate, verified(inputs.design.def_) if require_def else None, name, require_def=require_def
    )
    if lec:
        validate_lec_golden(
            verified(golden.path),
            gate,
            name,
            raw_golden=golden.path,
            raw_gate=inputs.design.verilog,
        )


def is_unpublished_output(root: Path, path: Path, records: Sequence[Mapping[str, object]]) -> bool:
    """Builders predict optional filenames even when the producer never published them."""
    if path.exists() or path.is_symlink() or not path.is_relative_to(root):
        return False
    for record in records:
        directory = root / recorded_step_directory(record)
        if not path.is_relative_to(directory):
            continue
        try:
            head = read_generation_head(directory, expected_step_id=str(record["name"]))
            if head is None or (
                head.active_generation_id != record.get("active_generation_id")
                or head.manifest_sha256 != record.get("manifest_sha256")
            ):
                return False
            _, manifest = verify_generation_head_and_manifest(directory, head)
        except WorkspaceError:
            return False
        relative = path.relative_to(directory).as_posix()
        return all(entry.relative_path != relative for entry in manifest.files)
    return False


def validate_retained_lineage(
    source: Path, steps: Sequence[Mapping[str, Any]], plan: DerivePlan, prior: dict[str, Any] | None
) -> dict[str, UpstreamResponse]:
    """Check retained proofs and select the generations to verify while copying."""
    if not plan.hardlink_dirs.difference({"origin"}):
        return {}
    if prior is None and upstream_provenance_path(source).exists():
        raise WorkspaceLifecycleError("workspace_invalid", "Invalid upstream provenance")
    inherited = (prior or {}).get("inherited_steps")
    outputs = {}
    for step in steps:
        name, directory = step["name"], step["directory"]
        if directory not in plan.hardlink_dirs:
            continue
        attempt = step.get("active_generation_id")
        manifest = step.get("manifest_sha256")
        entry = inherited.get(name) if isinstance(inherited, Mapping) else None
        same_generation = isinstance(entry, Mapping) and (
            entry.get("active_generation_id") == attempt or entry.get("manifest_sha256") == manifest
        )
        if (
            name == StepEnum.FILLER.value
            and same_generation
            and (mismatches := inherited_layout_mismatches(source, prior))
        ):
            raise WorkspaceLifecycleError("workspace_invalid", mismatches[0]["reason"])
        if not generation_bound(source / directory, step):
            continue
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
        outputs[name] = UpstreamResponse(directory, attempt, manifest, require_committed=True)

    # A previous bounded fork may already have removed the provider's ledger row.
    directories = StepDirectories.from_records(source, steps)
    for name in RETAINED_ANALYSIS_PROVIDERS.values():
        directory = directories.name(name)
        if name not in directories.by_step and directory in plan.retained_dirs:
            link = retained_provider_link(source / directory, name)
            if link is not None:
                outputs[name] = link
    return outputs


def verify_retained_outputs(
    source: Path, outputs: Mapping[str, UpstreamResponse], *, staging: Path | None = None
) -> None:
    """Check every output the fork retains, including optional design files."""
    for name, link in outputs.items():
        try:
            verify_generation_outputs(
                source / link.step_directory,
                name,
                link,
                copy_to=staging / link.step_directory if staging is not None else None,
            )
        except (WorkspaceError, OSError, ValueError) as exc:
            raise WorkspaceLifecycleError(
                "workspace_invalid", f"Cannot verify retained generation for step {name}: {exc}"
            ) from exc
