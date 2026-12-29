"""Read-only ownership and freshness of a post-route equivalence proof."""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from chipcompiler.data.flow.policy import FlowInputStepError, is_skipped_record
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.types import SkippableStepEnum, StateEnum, StepEnum
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.utility import file_digest, json_read
from chipcompiler.utility.path import path_is_within

_LEC = SkippableStepEnum.POST_ROUTE_LEC.value
_SYNTHESIS = StepEnum.SYNTHESIS.value
_Status = Literal[
    "proven", "stale", "not_proven", "invalid", "missing", "unavailable", "not_required"
]


@dataclass(frozen=True)
class PostRouteLecVerdict:
    proof_root: Path
    required: bool = True
    status: _Status = "unavailable"
    source_prefix: str = ""
    result_json: Path | None = None
    source: str | None = None
    golden_verilog: Path | None = None
    gate_verilog: Path | None = None

    @property
    def stale(self) -> bool:
        return self.status in ("stale", "missing")

    @property
    def inherited(self) -> bool:
        return bool(self.source_prefix)


def _target_status(root, workspace, steps, proof: PostRouteLecVerdict) -> _Status:
    """A local physical output supersedes the frozen entry, even when missing."""
    from chipcompiler.data.signoff.evidence import (
        _DESIGN_PRODUCING_SET,
        _origin_entry_files,
        step_output_verilog,
    )
    from chipcompiler.data.workspace.provenance import read_upstream_provenance

    design = workspace.design
    local = [step["name"] for step in steps if not is_skipped_record(step)]
    for name in reversed(local):
        if name in _DESIGN_PRODUCING_SET and name != _SYNTHESIS:
            gate = step_output_verilog(root, steps, name, design.name)
            if gate is None:
                return "stale"
            break
    else:
        gate, _ = _origin_entry_files(root, workspace, read_upstream_provenance(root))
    digest = file_digest(gate) if gate and path_is_within(gate, root) else None
    if digest is None:
        return "unavailable"
    if digest != file_digest(proof.gate_verilog):
        return "stale"
    if design.golden_verilog or _SYNTHESIS in local:
        golden = (
            root / design.golden_verilog
            if design.golden_verilog
            else step_output_verilog(root, steps, _SYNTHESIS, design.name)
        )
        if not golden or file_digest(golden) != file_digest(proof.golden_verilog):
            return "stale"
    return "proven"


def _inherited_proof(root, workspace, steps, owner) -> PostRouteLecVerdict:
    prefix = f"{owner.workspace_id}/"
    unavailable = PostRouteLecVerdict(owner.workspace_dir, source_prefix=prefix)
    if owner.state != StateEnum.Success.value:
        return unavailable
    try:
        ancestor = load_workspace(owner.workspace_dir, read_only=True)
        workspace = workspace or load_workspace(root, read_only=True)
    except (OSError, ValueError):
        return unavailable
    if ancestor is None or workspace is None:
        return unavailable
    proof = evaluate_post_route_lec(owner.workspace_dir, workspace=ancestor)
    if not proof.required:
        return unavailable
    status = proof.status
    if status == "proven":
        status = _target_status(root, workspace, steps, proof)
    source = prefix + proof.source if proof.source else None
    return replace(proof, status=status, source_prefix=prefix, source=source)


def evaluate_post_route_lec(
    root: Path,
    *,
    workspace=None,
    flow_data: dict | None = None,
    lineage=None,
    golden_verilog: Path | str | None = None,
    gate_verilog: Path | str | None = None,
    require_expected_paths: bool = True,
) -> PostRouteLecVerdict:
    """Verify the nearest declaration against its own inputs and the target design."""
    from chipcompiler.data.artifacts.lec import lec_result_status
    from chipcompiler.data.signoff.evidence import flow_steps
    from chipcompiler.tools.ecc.lec_gates import post_route_lec_netlists, requires_post_route_lec

    root = Path(root)
    steps = flow_steps(root, workspace) if flow_data is None else flow_data.get("steps", [])
    records = [s for s in steps if isinstance(s, dict) and s.get("name") == _LEC]
    if not records and lineage is not None:
        if owner := lineage.resolved_steps.get(_LEC):
            return _inherited_proof(root, workspace, steps, owner)
        if lineage.lec_ownership_unresolved:
            return PostRouteLecVerdict(root)
    verdict = PostRouteLecVerdict(root)
    if len(records) > 1:
        return verdict
    try:
        output = StepDirectories.from_records(root, records).path(_LEC) / "output"
    except ValueError:
        return verdict
    matches = list(output.glob("*_result.json"))
    result = matches[0] if len(matches) == 1 else None
    source = (result or output).relative_to(root).as_posix()
    verdict = replace(verdict, result_json=result, source=source)
    if not records or is_skipped_record(records[0]):
        return replace(verdict, required=False, status="not_required")

    need_inputs = not golden_verilog or not gate_verilog
    try:
        if workspace is None and need_inputs:
            workspace = load_workspace(root, read_only=True)
        if records[0].get("state") != StateEnum.Success.value:
            required = workspace is None or requires_post_route_lec(workspace)
            return verdict if required else replace(verdict, required=False, status="not_required")
        if workspace is not None and need_inputs:
            golden, gate = post_route_lec_netlists(workspace)
            golden_verilog = golden_verilog or golden
            gate_verilog = gate_verilog or gate
    except (FlowInputStepError, ImportError, OSError, ValueError, TypeError):
        return verdict
    verdict = replace(
        verdict,
        golden_verilog=root / golden_verilog if golden_verilog else None,
        gate_verilog=root / gate_verilog if gate_verilog else None,
    )
    status = lec_result_status(
        result, golden_verilog=golden_verilog, gate_verilog=gate_verilog, base_dir=root
    )
    if status == "incomplete":
        status = "not_proven" if result and json_read(result) else "invalid"
    if status == "proven" and require_expected_paths and not (golden_verilog and gate_verilog):
        return verdict
    return replace(verdict, status=status)


def inherited_lec_items(workspace, lineage) -> list[dict]:
    from chipcompiler.tools.ecc.lec_gates import lec_result_items

    lec = evaluate_post_route_lec(workspace.directory, workspace=workspace, lineage=lineage)
    return lec_result_items(_LEC, lec.status, lec.source)
