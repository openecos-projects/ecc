"""Read recorded flows and verify design handoffs without opening a live flow."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from chipcompiler.data.flow.definition import (
    RETIRED_FLOW_STEPS,
    StateEnum,
    StepEnum,
    rtl2gds_step_names,
)
from chipcompiler.data.flow.document import load_flow_document
from chipcompiler.data.handshake.codec import (
    RSP_FILE,
    HandshakeError,
    load_response,
    parse_response_bytes,
)
from chipcompiler.data.handshake.messages import ResponseStatus
from chipcompiler.data.signoff.models import SignoffLineageContext
from chipcompiler.data.step import StepDirectories
from chipcompiler.data.workspace.provenance import (
    UPSTREAM_PROVENANCE_FILENAME as UPSTREAM_PROVENANCE_FILENAME,
)
from chipcompiler.data.workspace.provenance import (
    UPSTREAM_PROVENANCE_SCHEMA_VERSION as UPSTREAM_PROVENANCE_SCHEMA_VERSION,
)
from chipcompiler.data.workspace.provenance import (
    read_upstream_provenance as read_upstream_provenance,
)
from chipcompiler.data.workspace.provenance import (
    upstream_provenance_path as upstream_provenance_path,
)
from chipcompiler.data.workspace.range import range_requires_def
from chipcompiler.utility import file_digest
from chipcompiler.utility.path import path_is_within

_DESIGN_PRODUCING_STEPS = (
    StepEnum.SYNTHESIS.value,
    StepEnum.PRE_FLOORPLAN.value,
    StepEnum.MACRO_PLACEMENT.value,
    StepEnum.POST_FLOORPLAN.value,
    StepEnum.FLOORPLAN.value,
    StepEnum.PLACEMENT.value,
    StepEnum.CTS.value,
    StepEnum.ROUTING.value,
    StepEnum.FILLER.value,
    *sorted(RETIRED_FLOW_STEPS),
)

_DESIGN_PRODUCING_SET = frozenset(_DESIGN_PRODUCING_STEPS)

_NETLIST_ONLY_ENTRY_STEPS = frozenset({StepEnum.PRE_FLOORPLAN.value, StepEnum.FLOORPLAN.value})


def accepted_attempt_id(step_dir: Path) -> str | None:
    try:
        response = load_response(step_dir)
    except (HandshakeError, OSError):
        return None
    if response is not None and response.status is ResponseStatus.SUCCESS and response.attempt_id:
        return response.attempt_id
    return None


def matches_inherited_attempt(
    step_dir: Path, name: str, row: Mapping[str, Any], inherited: Mapping[str, Any]
) -> bool:
    """Match the frozen producer against its ledger and sealed response, or legacy mirror."""
    generation = inherited.get("active_generation_id")
    if not isinstance(generation, str) or not generation:
        attempt = inherited.get("attempt_id")
        return (
            not isinstance(attempt, str) or not attempt or accepted_attempt_id(step_dir) == attempt
        )

    manifest = inherited.get("manifest_sha256")
    expected_sha = str(manifest) if manifest else None
    if row.get("active_generation_id") != generation:
        return False
    if expected_sha and row.get("manifest_sha256") != expected_sha:
        return False
    verified = verified_generation_attempt_id(
        step_dir,
        expected_step=name,
        expected_generation_id=generation,
        expected_manifest_sha256=expected_sha,
    )
    return verified == generation


def verified_generation_attempt_id(
    step_dir: Path,
    *,
    expected_step: str,
    expected_generation_id: str,
    expected_manifest_sha256: str | None = None,
) -> str | None:
    """Verify a committed generation's Head, manifest, and sealed ``rsp.json``."""
    generations = step_dir / ".generations"
    head_path = generations / "head.json"
    gen_dir = generations / expected_generation_id
    manifest_path = gen_dir / "artifact-manifest.v1.json"
    rsp_path = gen_dir / RSP_FILE
    if (
        any(p.is_symlink() for p in (generations, head_path, gen_dir, manifest_path, rsp_path))
        or not path_is_within(gen_dir, generations)
        or not head_path.is_file()
        or not manifest_path.is_file()
        or not rsp_path.is_file()
    ):
        return None
    try:
        head = json.loads(head_path.read_text(encoding="utf-8"))
        manifest_raw = manifest_path.read_bytes()
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(head, Mapping) or not isinstance(manifest, Mapping):
        return None
    manifest_sha = head.get("manifest_sha256")
    if (
        head.get("step_id") != expected_step
        or head.get("active_generation_id") != expected_generation_id
        or not isinstance(manifest_sha, str)
        or not manifest_sha
        or (expected_manifest_sha256 and manifest_sha != expected_manifest_sha256)
        or hashlib.sha256(manifest_raw).hexdigest() != manifest_sha
        or manifest.get("step_id") != expected_step
        or manifest.get("attempt_id") != expected_generation_id
    ):
        return None
    files = manifest.get("files")
    if not isinstance(files, list):
        return None
    rsp_entry = next(
        (
            item
            for item in files
            if isinstance(item, Mapping) and item.get("relative_path") == RSP_FILE
        ),
        None,
    )
    if not isinstance(rsp_entry, Mapping):
        return None
    try:
        rsp_raw = rsp_path.read_bytes()
        response = parse_response_bytes(rsp_raw, source=str(rsp_path))
    except (HandshakeError, OSError):
        return None
    if (
        len(rsp_raw) != rsp_entry.get("size_bytes")
        or hashlib.sha256(rsp_raw).hexdigest() != rsp_entry.get("sha256")
        or response.status is not ResponseStatus.SUCCESS
        or response.step != expected_step
        or response.attempt_id != expected_generation_id
    ):
        return None
    return response.attempt_id


def flow_steps(workspace_dir: Path, workspace: Any = None) -> list[dict[str, Any]]:
    flow = getattr(workspace, "flow", None)
    if flow is not None:
        steps_fn = getattr(flow, "steps", None)
        if callable(steps_fn):
            steps = steps_fn()
            if isinstance(steps, list) and steps:
                return [dict(item) for item in steps if isinstance(item, Mapping)]
        raw = getattr(flow, "data", None)
        if isinstance(raw, Mapping) and isinstance(raw.get("steps"), list):
            return [dict(item) for item in raw["steps"] if isinstance(item, Mapping)]
    try:
        document = load_flow_document(workspace_dir / "home" / "flow.json", validate_records=False)
    except Exception:
        return []
    steps = document.get("steps", [])
    return (
        [dict(item) for item in steps if isinstance(item, Mapping)]
        if isinstance(steps, list)
        else []
    )


def _find_output_file(
    output_dir: Path,
    design: str,
    step_name: str,
    *,
    preferred_suffixes: tuple[str, ...],
    glob_patterns: tuple[str, ...],
) -> Path | None:
    if not output_dir.is_dir():
        return None
    if design:
        for suffix in preferred_suffixes:
            preferred = output_dir / f"{design}_{step_name}{suffix}"
            if preferred.is_file():
                return preferred
    for pattern in glob_patterns:
        matches = sorted(path for path in output_dir.glob(pattern) if path.is_file())
        if len(matches) == 1:
            return matches[0]
    return None


def step_output_verilog(
    workspace_dir: Path, steps: list[dict[str, Any]], step_name: str, design: str
) -> Path | None:
    step_dir = StepDirectories.from_records(workspace_dir, steps).path(step_name)
    return _find_output_file(
        step_dir / "output",
        design,
        step_name,
        preferred_suffixes=(".v.gz", ".v"),
        glob_patterns=("*.v.gz", "*.v"),
    )


def _step_output_def(
    workspace_dir: Path, steps: list[dict[str, Any]], step_name: str, design: str
) -> Path | None:
    step_dir = StepDirectories.from_records(workspace_dir, steps).path(step_name)
    return _find_output_file(
        step_dir / "output",
        design,
        step_name,
        preferred_suffixes=(".def.gz", ".def"),
        glob_patterns=("*.def.gz", "*.def"),
    )


def _predecessor_design_step(parent_steps: list[dict[str, Any]], entry_step: str) -> str | None:
    canonical = rtl2gds_step_names()
    parent_order = [str(s.get("name", "")) for s in parent_steps if s.get("name")]
    parent_states = {
        str(s.get("name", "")): str(s.get("state", "")) for s in parent_steps if s.get("name")
    }
    if entry_step in parent_order:
        prefix = parent_order[: parent_order.index(entry_step)]
    elif canonical and entry_step in canonical:
        cutoff = canonical.index(entry_step)
        prefix = [
            name for name in parent_order if name in canonical and canonical.index(name) < cutoff
        ]
    else:
        prefix = parent_order
    for candidate in reversed(prefix):
        if (
            candidate in _DESIGN_PRODUCING_SET
            and parent_states.get(candidate) == StateEnum.Success.value
        ):
            return candidate
    return None


def _origin_entry_files(
    workspace_dir: Path,
    workspace: Any,
    provenance: Mapping[str, Any] | None,
) -> tuple[Path | None, Path | None]:
    origin_dir = workspace_dir / "origin"
    design_obj = getattr(workspace, "design", None) if workspace is not None else None
    entry_v: Path | None = None
    entry_def: Path | None = None
    if design_obj is not None:
        raw_v = getattr(design_obj, "origin_verilog", None)
        if raw_v and Path(raw_v).is_file():
            entry_v = Path(raw_v)
        raw_def = getattr(design_obj, "origin_def", None)
        if raw_def and Path(raw_def).is_file():
            entry_def = Path(raw_def)
    inputs = provenance.get("entry_inputs") if provenance else None

    def recorded_file(role: str) -> Path | None:
        record = inputs.get(role) if isinstance(inputs, Mapping) else None
        path = record.get("path") if isinstance(record, Mapping) else None
        if not isinstance(path, str) or Path(path).is_absolute():
            return None
        candidate = workspace_dir / path
        if path_is_within(candidate, workspace_dir) and candidate.is_file():
            return candidate
        return None

    entry_v = entry_v or recorded_file("verilog")
    entry_def = entry_def or recorded_file("def")
    if entry_v is None and origin_dir.is_dir():
        for pattern in ("*.v.gz", "*.v"):
            matches = sorted(
                p
                for p in origin_dir.glob(pattern)
                if p.is_file() and not p.name.startswith("golden_")
            )
            if len(matches) == 1:
                entry_v = matches[0]
                break
    if entry_def is None and origin_dir.is_dir():
        for pattern in ("*.def.gz", "*.def"):
            matches = sorted(p for p in origin_dir.glob(pattern) if p.is_file())
            if len(matches) == 1:
                entry_def = matches[0]
                break
    return entry_v, entry_def


def verify_hop_handoff(
    child_dir: Path,
    child_workspace: Any,
    child_provenance: Mapping[str, Any] | None,
    entry_step: str,
    parent_dir: Path,
    parent_steps: list[dict[str, Any]],
    design: str,
) -> tuple[bool, str]:
    pred_step = _predecessor_design_step(parent_steps, entry_step)
    if pred_step is None:
        return False, f"Ancestor has no completed design step before '{entry_step}'."

    child_v, child_def = _origin_entry_files(child_dir, child_workspace, child_provenance)
    recorded_inputs = (
        child_provenance.get("entry_inputs", {})
        if isinstance(child_provenance, Mapping)
        and isinstance(child_provenance.get("entry_inputs"), Mapping)
        else {}
    )
    parent_v = step_output_verilog(parent_dir, parent_steps, pred_step, design)
    if child_v is None or parent_v is None:
        return (
            False,
            f"Cannot verify handoff netlist between '{entry_step}' and ancestor '{pred_step}'.",
        )
    child_v_digest = file_digest(child_v)
    parent_v_digest = file_digest(parent_v)
    if child_v_digest is None or parent_v_digest is None or child_v_digest[0] != parent_v_digest[0]:
        return (
            False,
            f"Entry netlist SHA-256 does not match ancestor step '{pred_step}' output.",
        )
    recorded_v_sha = (
        recorded_inputs.get("verilog", {}).get("sha256")
        if isinstance(recorded_inputs.get("verilog"), Mapping)
        else None
    )
    if isinstance(recorded_v_sha, str) and recorded_v_sha and child_v_digest[0] != recorded_v_sha:
        return False, "Entry netlist was modified after fork creation."

    child_steps = flow_steps(child_dir, child_workspace)
    needs_def = entry_step not in _NETLIST_ONLY_ENTRY_STEPS and (
        not child_steps or range_requires_def(child_steps)
    )
    if needs_def or child_def is not None:
        parent_def = _step_output_def(parent_dir, parent_steps, pred_step, design)
        if child_def is None or parent_def is None:
            return (
                False,
                f"Cannot verify handoff DEF between '{entry_step}' and ancestor '{pred_step}'.",
            )
        child_def_digest = file_digest(child_def)
        parent_def_digest = file_digest(parent_def)
        if (
            child_def_digest is None
            or parent_def_digest is None
            or child_def_digest[0] != parent_def_digest[0]
        ):
            return (
                False,
                f"Entry DEF SHA-256 does not match ancestor step '{pred_step}' output.",
            )
        recorded_def_sha = (
            recorded_inputs.get("def", {}).get("sha256")
            if isinstance(recorded_inputs.get("def"), Mapping)
            else None
        )
        if (
            isinstance(recorded_def_sha, str)
            and recorded_def_sha
            and child_def_digest[0] != recorded_def_sha
        ):
            return False, "Entry DEF was modified after fork creation."
    return True, f"Verified SHA-256 handoff from ancestor step '{pred_step}'."


def inherited_layout_mismatches(
    workspace_dir: Path, provenance: Mapping[str, Any] | None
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
    directories = StepDirectories.at(workspace_dir)
    # Pure bounded ranges can record an upstream filler without retaining it locally.
    if provenance["mode"] == "bounded" and StepEnum.FILLER.value not in directories.by_step:
        return []
    return resolved_layout_mismatches(directories.path(StepEnum.FILLER.value), provenance)


def resolved_layout_mismatches(
    step_dir: Path, provenance: Mapping[str, Any] | None, *, workspace_prefix: str = ""
) -> list[dict[str, str]]:
    """Check the resolved filler's outputs against the child's frozen digests."""
    inherited_steps = provenance.get("inherited_steps") if provenance else None
    if not isinstance(inherited_steps, Mapping):
        return []
    filler_entry = inherited_steps.get(StepEnum.FILLER.value)
    if not isinstance(filler_entry, Mapping):
        return []
    recorded_outputs = filler_entry.get("outputs")
    if not isinstance(recorded_outputs, Mapping) or not recorded_outputs:
        return []
    mismatches: list[dict[str, str]] = []
    for role, expected in recorded_outputs.items():
        if not isinstance(expected, Mapping):
            continue
        rel_path = expected.get("path")
        expected_sha = expected.get("sha256")
        if not isinstance(rel_path, str) or not isinstance(expected_sha, str) or not expected_sha:
            continue
        # The producer's directory can differ from the one recorded at the fork.
        candidate = step_dir / "output" / Path(rel_path).name
        location = (Path(workspace_prefix) / step_dir.name / "output" / candidate.name).as_posix()
        if not candidate.is_file():
            reason = f"Inherited filler {role} output is missing."
        else:
            actual = file_digest(candidate)
            if actual is not None and actual[0] == expected_sha:
                continue
            reason = (
                f"Inherited filler {role} output changed after fork; "
                "inherited DRC/LVS/LEC evidence is stale."
            )
        mismatches.append({"role": str(role), "path": location, "reason": reason})
    return mismatches


def resolve_step_dir(
    workspace_dir: Path,
    directories: StepDirectories,
    lineage: SignoffLineageContext,
    step_name: str,
    *,
    local_steps: set[str],
) -> tuple[Path, str | None, bool]:
    """Resolve *(step_dir, source_workspace_id, inherited)* for *step_name*."""
    if step_name in local_steps:
        inherited_entry = lineage.inherited_steps.get(step_name)
        if isinstance(inherited_entry, Mapping):
            origin_ws = (
                str(inherited_entry.get("source_workspace_id") or "") or lineage.source_workspace_id
            )
            return directories.path(step_name), origin_ws, True
        return directories.path(step_name), None, False
    resolved = lineage.resolved_steps.get(step_name)
    if resolved is not None:
        return resolved.step_dir, resolved.workspace_id, True
    return directories.path(step_name), None, False
