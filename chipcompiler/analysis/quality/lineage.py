"""Step resource evidence across a verified project fork.

A bounded fork intentionally has different inputs and flow from its parent.
This check does not change PPA compatibility, assign an unrun tool a version,
or turn a parent's observation into a measurement of the child.
"""

from pathlib import Path

from chipcompiler.data.parameter_targets import MISSING
from chipcompiler.data.signoff.evidence import (
    UPSTREAM_PROVENANCE_FILENAME,
    UPSTREAM_PROVENANCE_SCHEMA_VERSION,
)
from chipcompiler.data.types import StateEnum, StepEnum
from chipcompiler.data.workspace.config import FLOW_POLICY_KEYS

from .assessment import Assessment
from .files import MIB
from .parameters.recorded import Run
from .parameters.values import Fingerprints
from .reader import Workspace, identifier, mapping, records, step_identifier


def _locations(ws: Workspace) -> set[Path]:
    # Bind mounts may have a different root. Compare the recorded path as text
    # only. Every actual read goes through the selected workspace descriptor.
    paths = {ws.path}
    root = ws.project.get("root_path")
    if isinstance(root, str) and Path(root).is_absolute():
        paths.add(Path(root) / ws.workspace_id)
    return paths


def _direct(current: Workspace, source: Workspace, doc: dict) -> bool:
    key = source.workspace_id
    branch = mapping(current.entry.get("branch_from"))
    entry = doc.get("entry_step")
    path = doc.get("source_workspace_path")
    chain = doc.get("lineage_chain")
    return (
        current.path.parent == source.path.parent
        and current.project == source.project
        and current.workspace_id != key
        and all(
            ws.entry.get("status") != "archived"
            and ws.entry.get("workspace_id") == ws.workspace_id
            and ws.entry in records(ws.project.get("workspaces"))
            and ws.snapshot_current
            for ws in (current, source)
        )
        and current.entry.get("source_workspace_id") == key
        and branch.get("source_workspace_id") == key
        and step_identifier(entry)
        and branch.get("source_step", entry) == doc.get("branch_step") == entry
        and type(doc.get("schema_version")) is int
        and doc["schema_version"] == UPSTREAM_PROVENANCE_SCHEMA_VERSION
        and doc.get("mode") in ("bounded", "continuation")
        and doc.get("source_workspace_id") == key
        and isinstance(path, str)
        and Path(path) in _locations(source)
        and isinstance(chain, list)
        and bool(chain)
        and chain[-1]
        == {
            "workspace_id": key,
            "workspace_path": path,
            "branch_step": entry,
            "mode": doc["mode"],
        }
    )


def _spec(ws: Workspace) -> dict:
    return mapping(ws.snapshot.get("workspaceSpec"))


def _bindings(ws: Workspace) -> dict:
    return mapping(mapping(ws.snapshot.get("workspaceBindings")).get("inputs"))


def _same_context(current: Assessment, source: Assessment, mode: str) -> bool:
    left, right = current.sample["fingerprint"], source.sample["fingerprint"]
    child, parent = current.ws, source.ws
    design = mapping(_spec(child).get("design"))
    pdk = mapping(_spec(child).get("pdk"))
    lhs = mapping(mapping(child.snapshot.get("parameters")).get("_flow"))
    rhs = mapping(mapping(parent.snapshot.get("parameters")).get("_flow"))
    corners = mapping(left["parts"].get("corners")).get("configured")
    if mode == "bounded":
        if _spec(child).get("inputMode") != "postSynthesis":
            return False
    elif any(left["axes"].get(k) != right["axes"].get(k) for k in ("inputs", "design")):
        return False
    if pdk.get("mode") == "manual":
        files = mapping(mapping(child.snapshot.get("workspaceBindings")).get("pdk")).get("files")
        if not files or files != mapping(
            mapping(parent.snapshot.get("workspaceBindings")).get("pdk")
        ).get("files"):
            return False
    return bool(
        design.get("topModule")
        and design == _spec(parent).get("design")
        and (pdk.get("version") or pdk.get("commit"))
        and pdk == _spec(parent).get("pdk")
        and all(
            left["axes"].get(axis) and left["axes"][axis] == right["axes"].get(axis)
            for axis in ("constraints", "pdk", "models")
        )
        and corners
        and corners == mapping(right["parts"].get("corners")).get("configured")
        and left["axes"].get("inputs")
        and right["axes"].get("inputs")
        and all(lhs.get(key) == rhs.get(key) for key in FLOW_POLICY_KEYS)
        and child.flow.get("options") == parent.flow.get("options")
        and not any(_bindings(ws).get("spef") for ws in (child, parent))
    )


def _committed_output(ws: Workspace, name: str, role: str, record: dict) -> Path | None:
    step = ws.step(name) or {}
    folder = ws.step_dir(step)
    attempt = step.get("active_generation_id")
    if not folder or not identifier(attempt) or not ws.generation_ok(step):
        return None
    rows = records(mapping(ws.snapshot.get("stepOutputs")).get("steps"))
    outputs = [row for row in rows if row.get("step") == name]
    if (
        len(outputs) != 1
        or outputs[0].get("tool") != step.get("tool")
        or outputs[0].get("state") != StateEnum.Success.value
    ):
        return None
    output = mapping(outputs[0].get(role))
    raw = output.get("path")
    if output.get("exists") is not True or not isinstance(raw, str):
        return None
    path = Path(raw)
    if path.parent != folder / "output":
        return None
    manifest = mapping(
        ws.read_json(folder / ".generations" / attempt / "artifact-manifest.v1.json")
    )
    entries = [
        item
        for item in records(manifest.get("files"))
        if item.get("relative_path") == str(path.relative_to(folder))
    ]
    size = record.get("size_bytes")
    if (
        manifest.get("attempt_id") != attempt
        or len(entries) != 1
        or type(size) is not int
        or not 0 < size <= 64 * MIB
        or size != entries[0].get("size_bytes")
        or not record.get("sha256")
        or record["sha256"] != entries[0].get("sha256")
        or ws.digest(path) != record["sha256"]
    ):
        return None
    return path


def _handoff(child: Workspace, parent: Workspace, doc: dict) -> bool:
    """Bind the child's actual bytes to the committed producer and consumer.

    Parallel signoff steps can all consume the same earlier design. The item
    immediately before the fork in the ledger is not necessarily its producer.
    """
    first = doc["entry_step"]
    nodes = mapping(mapping(parent.flow.get("topology")).get("steps"))
    producer = mapping(nodes.get(first)).get("design_source")
    inherited = mapping(doc.get("inherited_steps"))
    folder = parent.step_dir(parent.step(first) or {})
    if not folder or not step_identifier(producer) or producer not in inherited:
        return False
    request = mapping(parent.read_json(folder / "req.json", limit=MIB))
    if request.get("attempt_id") != mapping(parent.step(first)).get("active_generation_id"):
        return False
    design = mapping(mapping(request.get("inputs")).get("design"))
    inputs = mapping(doc.get("entry_inputs"))
    roles = {"verilog": "netlist", "def": "def", "golden_verilog": "goldenNetlist"}
    required = {"verilog"}
    if first != StepEnum.PRE_FLOORPLAN.value:
        required.add("def")
    if _bindings(child).get("goldenNetlist") or (
        producer != StepEnum.SYNTHESIS.value and StepEnum.SYNTHESIS.value in inherited
    ):
        required.add("golden_verilog")
    if not required <= inputs.keys() <= roles.keys():
        return False
    for role, raw in inputs.items():
        item = mapping(raw)
        golden = role == "golden_verilog"
        owner = StepEnum.SYNTHESIS.value if golden else producer
        step = mapping(parent.step(owner))
        prior = mapping(inherited.get(owner))
        if (
            prior.get("state") != StateEnum.Success.value
            or prior.get("directory") != step.get("directory")
            or prior.get("source_workspace_id") != parent.workspace_id
        ):
            return False
        output = _committed_output(parent, owner, "verilog" if golden else role, item)
        if (
            not output
            or not golden
            and design.get(role) not in [str(root / output) for root in _locations(parent)]
        ):
            return False
        if doc["mode"] == "bounded":
            path = Path("origin") / (f"golden_{output.name}" if golden else output.name)
            if _bindings(child).get(roles[role]) not in [
                str(root / path) for root in _locations(child)
            ]:
                return False
        else:
            path = output
            retained = mapping(child.step(owner))
            if not child.generation_ok(retained) or retained.get(
                "active_generation_id"
            ) != step.get("active_generation_id"):
                return False
        if item.get("path") != str(path) or child.digest(path) != item["sha256"]:
            return False
    return True


def _changed(current: Assessment, source: Assessment) -> set[str]:
    """Block at the first reader of any unknown, edited or adjusted setting."""
    rows = {row["key"]: row for row in records(current.parameters.get("records"))}
    planned = mapping(_spec(current.ws).get("parameters"))
    encoded = Fingerprints(current.ws)
    blocked: set[str] = set()
    for key, binding in Run(current.ws).bindings.items():
        if binding.first is None or binding.schema.output_only:
            continue
        row = rows.get(key)
        if not row or key not in planned or set(row.get("drift", [])) - {"unverified_config"}:
            blocked.add(binding.first)
            continue
        expected = source.settings.values.get(key, MISSING)
        value = current.settings.values.get(key, MISSING)
        if value is MISSING:
            value = encoded.comparable(
                binding.planned_value(planned[key], current.ws.steps), binding.schema
            )
        if value is MISSING or expected is MISSING or expected != value:
            blocked.add(binding.first)
    return blocked


def parent_steps(current: Assessment, source: Assessment) -> frozenset[str]:
    """Return observational resource matches, hashing the entry only once per pair."""
    child, parent = current.ws, source.ws
    if child.entry.get("source_workspace_id") != parent.workspace_id:
        return frozenset()
    doc = mapping(child.read_json(Path("home") / UPSTREAM_PROVENANCE_FILENAME, limit=MIB))
    if not _direct(child, parent, doc) or not _same_context(current, source, doc["mode"]):
        return frozenset()
    names = [step["name"] for step in parent.steps]
    first, end = doc["entry_step"], doc.get("end_step")
    if first not in names or end not in names:
        return frozenset()
    start, stop = names.index(first), names.index(end) + 1
    branch = names[start:stop]
    expected = branch if doc["mode"] == "bounded" else names
    if not branch or [step["name"] for step in child.steps] != expected:
        return frozenset()
    if (
        mapping(child.step(first)).get("state") != StateEnum.Unstart.value
        or set(mapping(doc.get("inherited_steps"))) != set(names[:start])
        or doc["mode"] == "continuation"
        and stop != len(names)
        or not _handoff(child, parent, doc)
    ):
        return frozenset()
    actual = mapping(current.sample["fingerprint"]["parts"].get("tools"))
    previous = mapping(source.sample["fingerprint"]["parts"].get("tools"))
    if not (previous.get("ecc") or previous.get("build")):
        return frozenset()
    changed = _changed(current, source)
    if changed.intersection(names[:start]):
        return frozenset()
    accepted = set()
    for name in branch:
        step = mapping(child.step(name))
        observed = mapping(parent.step(name))
        tool = step.get("tool")
        if (
            name in changed
            or not identifier(tool)
            or tool != observed.get("tool")
            or any(
                actual[k] != previous.get(k)
                for k in ("ecc", "build", f"tool.{tool}")
                if k in actual
            )
        ):
            break
        if step.get("state") == observed.get("state") == StateEnum.Skipped.value:
            continue
        if (
            step.get("state") != StateEnum.Unstart.value
            or name not in source.settings.by_step
            or not parent.generation_ok(observed)
        ):
            break
        accepted.add(name)
    return frozenset(accepted)


def parent_observation(current: Assessment, source: Assessment, step: str) -> bool:
    """Use parent_steps once when evaluating a complete report."""
    return step in parent_steps(current, source)
