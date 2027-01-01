"""Verify the accepted request links and bind the inputs consumed by workers."""

import os
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from chipcompiler.data.handshake.messages import StepRequest
from chipcompiler.data.step import (
    recorded_step_directory,
    unindexed_step_directory,
)
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.models import Workspace
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.storage.artifacts.handshake import (
    link_requires_committed_verification,
    load_verified_response,
)
from chipcompiler.storage.artifacts.request import generation_bound
from chipcompiler.storage.artifacts.source import DIRECTORY_STEPS as _DIRECTORY_STEPS
from chipcompiler.storage.artifacts.source import pin_accepted_source
from chipcompiler.storage.generation.store import PinnedStepSnapshot


def _authoritative_request_upstream(
    workspace: Workspace,
    request: StepRequest,
) -> dict[str, str]:
    """Derive immutable expected upstream provenance from accepted ``req.json`` links.

    Enforces Head/manifest/response verification for EVERY committed or unanswered-committed
    upstream link even when the step directory already appears in the ledger mapping (R12-03 /
    R13-04).
    """
    from chipcompiler.runtime.protocol.termination import merge_upstream_generations

    dir_to_step = _DIRECTORY_STEPS.copy()
    flow_obj = getattr(workspace, "flow", None)
    steps_attr = getattr(flow_obj, "steps", None)
    raw_steps = steps_attr() if callable(steps_attr) else steps_attr
    flow_data = getattr(flow_obj, "data", None)
    if not raw_steps and isinstance(flow_data, Mapping):
        raw_steps = flow_data.get("steps", ())
    flow_steps = raw_steps if isinstance(raw_steps, (list, tuple)) else ()
    for record in flow_steps:
        if not isinstance(record, Mapping):
            continue
        rec_name = record.get("name")
        if not isinstance(rec_name, str) or not rec_name:
            continue
        try:
            rec_dir = recorded_step_directory(record)
        except ValueError:
            continue
        dir_to_step[rec_dir] = rec_name
        dir_to_step[unindexed_step_directory(rec_dir)] = rec_name

    links = []
    if request.design_source is not None:
        links.append(request.design_source)
    links.extend(request.upstream.values())

    authoritative: dict[str, str] = {}
    for link in links:
        if link is None:
            continue
        step_dir_name = link.step_directory
        needs_committed = link_requires_committed_verification(request.workspace_directory, link)
        if not link.attempt_id:
            if needs_committed:
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    (
                        f"Committed upstream link '{step_dir_name}' is unanswered "
                        "(missing accepted attempt_id)."
                    ),
                    category="concurrency",
                )
            continue
        step_name = dir_to_step.get(step_dir_name) or dir_to_step.get(
            unindexed_step_directory(step_dir_name)
        )
        if needs_committed:
            rsp = load_verified_response(
                request.workspace_directory / step_dir_name,
                expected_attempt_id=link.attempt_id,
                expected_manifest_sha256=link.manifest_sha256,
                require_success=True,
                require_committed=True,
            )
            if rsp is None:
                raise WorkspaceError(
                    "artifact.corrupt_or_stale",
                    (
                        f"Committed upstream link '{step_dir_name}@{link.attempt_id}' "
                        "failed Head/manifest/response verification."
                    ),
                    category="concurrency",
                )
            if not step_name and rsp.step:
                step_name = rsp.step
        elif not step_name:
            rsp = load_verified_response(
                request.workspace_directory / step_dir_name,
                expected_attempt_id=link.attempt_id,
                expected_manifest_sha256=link.manifest_sha256,
                require_success=True,
                require_committed=False,
            )
            if rsp is not None and rsp.step:
                step_name = rsp.step
            else:
                step_name = unindexed_step_directory(step_dir_name)
        if not step_name:
            step_name = unindexed_step_directory(step_dir_name)
        authoritative = merge_upstream_generations(authoritative, {step_name: link.attempt_id})
    return authoritative


def _output_path(path: Path, directory: Path) -> str:
    # The verified response has already accounted for any recorded fork.
    # Do not strip an arbitrary parent path or resolve against a live ancestor.
    if (
        directory.is_symlink()
        or not path.is_relative_to(directory / "output")
        or path == directory / "output"
        or ".." in path.parts
    ):
        raise WorkspaceError(
            "artifact.corrupt_or_stale",
            f"Invalid committed design path {path}",
            category="contract",
        )
    return path.relative_to(directory).as_posix()


def _bind_db(snapshot: PinnedStepSnapshot, directory: Path, relative: str) -> Path | None:
    # iDB snapshots are directories. The manifest covers their individual files.
    from chipcompiler.storage.generation.verify import (
        verify_artifact_entry_file,
        verify_generation_head_and_manifest,
    )

    head = snapshot.head
    assert head is not None
    generation, manifest = verify_generation_head_and_manifest(directory, head)
    entries = [entry for entry in manifest.files if entry.relative_path.startswith(relative + "/")]
    if not entries:
        return snapshot.resolve(relative)
    verified = {
        verify_artifact_entry_file(generation, head.active_generation_id, entry)
        for entry in entries
    }
    folder = generation / relative
    for file in folder.rglob("*"):
        if file.is_symlink() or (not file.is_dir() and file not in verified):
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Unverified file in committed database: {file}",
                category="contract",
            )
    return folder


def _pending_design(request: StepRequest) -> dict[str, Path]:
    root = request.workspace_directory
    link = request.design_source
    if link is None or not link_requires_committed_verification(root, link):
        return {}
    pending: dict[str, Path] = {}
    for name in ("gds", "def_", "verilog", "db"):
        path = getattr(request.inputs.design, name)
        if path is None or not path.is_relative_to(root):
            continue
        parts = path.relative_to(root).parts
        if len(parts) < 3 or parts[1] not in {"output", ".generations"}:
            continue
        # Explicit project files can also live under a directory named output.
        if (
            parts[0] == link.step_directory
            or unindexed_step_directory(parts[0]) in _DIRECTORY_STEPS
            or generation_bound(root / parts[0], {})
        ):
            pending[name] = path
    return pending


def _bind_golden(request: StepRequest, pins: ExitStack) -> Path | None:
    root = request.workspace_directory
    golden = request.inputs.golden_verilog
    link = request.upstream.get(AnalysisData.GOLDEN_NETLIST)
    path = Path(os.path.abspath(root / golden)) if golden is not None else None
    if link is not None and link_requires_committed_verification(root, link):
        if path is None:
            raise WorkspaceError(
                "artifact.corrupt_or_stale", "Missing committed golden netlist", category="contract"
            )
        directory = root / link.step_directory
        relative = _output_path(path, directory)
        snapshot, _ = pin_accepted_source(root, link, pins)
        try:
            return snapshot.resolve(relative)
        except WorkspaceError as exc:
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Unverified golden netlist: {path}",
                category="contract",
            ) from exc
    if path is not None and path != root and path.is_relative_to(root):
        directory = root / path.relative_to(root).parts[0]
        if generation_bound(directory, {}):
            raise WorkspaceError(
                "artifact.corrupt_or_stale", f"Unlinked golden netlist: {path}", category="contract"
            )
    return golden


def bind_design_inputs(request: StepRequest, pins: ExitStack) -> StepRequest:
    """Pin the accepted golden and follow the design chain for physical inputs."""
    root = request.workspace_directory
    design = request.inputs.design
    pending = _pending_design(request)
    golden = _bind_golden(request, pins)
    link = request.design_source
    seen: set[str] = set()
    while pending and link is not None and link_requires_committed_verification(root, link):
        if link.step_directory in seen:
            raise WorkspaceError(
                "artifact.corrupt_or_stale", "Cyclic design lineage", category="contract"
            )
        seen.add(link.step_directory)
        directory = root / link.step_directory
        snapshot, response = pin_accepted_source(root, link, pins)
        for name, mirror in list(pending.items()):
            # Finishing replaces the GDS but carries its own input netlist and
            # DEF forward. Resolve those from their actual producing step.
            if name != "gds" and not mirror.is_relative_to(directory):
                continue
            produced: Path | None = getattr(response.design, name)
            if produced is None:
                if not mirror.is_relative_to(directory):
                    continue
                # Builders may wire optional output names (notably iDB) even
                # when nothing was produced. Never read a later mirror there.
                bound = None
            else:
                relative = _output_path(produced, directory)
                bound = (
                    _bind_db(snapshot, directory, relative)
                    if name == "db"
                    else snapshot.resolve(relative)
                )
            design = replace(design, **{name: bound})
            del pending[name]
        link = response.design_source
    for path in pending.values():
        owner = root / path.relative_to(root).parts[0]
        if generation_bound(owner, {}):
            raise WorkspaceError(
                "artifact.corrupt_or_stale",
                f"Design input outside accepted lineage: {path}",
                category="concurrency",
            )
    return replace(request, inputs=replace(request.inputs, design=design, golden_verilog=golden))
