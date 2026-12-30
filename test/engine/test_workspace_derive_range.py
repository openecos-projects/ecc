"""Bounded forks preserve the selected range and its frozen handoff."""

import json
import shutil
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest

import chipcompiler.engine.workspace.derive as derive
import chipcompiler.engine.workspace.derive_range as derive_range
from chipcompiler.cli import main as cli_main
from chipcompiler.data import Workspace, load_workspace
from chipcompiler.data.flow.topology import build_flow_topology
from chipcompiler.data.handshake.codec import load_request
from chipcompiler.data.handshake.messages import ParasiticsSource, UpstreamResponse
from chipcompiler.data.signoff.lineage import response_paths
from chipcompiler.data.step.projection import results_digest
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.provenance import read_upstream_provenance
from chipcompiler.engine.step.input_bindings import _authoritative_request_upstream
from chipcompiler.engine.workspace.derive import derive_workspace
from chipcompiler.engine.workspace.derive_plan import plan_derive
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.storage.artifacts.handshake import write_request, write_response
from chipcompiler.storage.artifacts.readiness import parasitics_source, power_source
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.storage.artifacts.response import build_step_response
from chipcompiler.storage.generation.store import ArtifactResolver, GenerationStore
from chipcompiler.storage.ledger.writer import save_ledger
from test.cli.project import test_managed_workspace_fork_cli
from test.flow_fixture import step_fields

_LEDGER = [
    ("synthesis", "yosys"),
    ("cts", "placeopt"),
    ("lec@cts", "kepler_formal"),
    ("routing", "placeopt"),
]


def _derived(tmp_path, monkeypatch, *, ledger=_LEDGER, flow_policy=None) -> tuple[Any, Any]:
    workspace: Any = Workspace(directory=tmp_path)
    workspace.flow.data = {
        "schema_version": 3,
        "steps": [
            {"name": name, "tool": tool, "state": "Success", **step_fields(name, tool)}
            for name, tool in ledger
        ],
    }
    workspace.parameters.data["_flow"] = flow_policy or {
        "preset": "rtl2gds",
        "insert_steps": ["lec@cts"],
    }
    flow = SimpleNamespace(
        workspace_steps=[], save=lambda: True, create_step_workspaces=lambda **_kwargs: None
    )
    monkeypatch.setattr(derive_range, "prepare_steps_for_rerun", lambda *_args: None)
    monkeypatch.setattr(derive_range, "save_parameter", lambda _parameters: True)
    return workspace, flow


def test_a_range_ending_at_a_step_keeps_its_inserted_check(tmp_path, monkeypatch):
    workspace, flow = _derived(tmp_path, monkeypatch)

    plan = plan_derive(
        tmp_path,
        workspace.flow.steps(),
        reset_from_step="",
        through_step="cts",
        bounded=None,
        prior_provenance=None,
    )
    assert plan.reset_steps == ("synthesis", "cts", "lec@cts")
    downstream = tmp_path / workspace.flow.steps()[-1]["directory"]
    downstream.mkdir()
    derive_range.bound_derived_flow(workspace, flow, "", "cts", pruned_dirs=plan.pruned_dirs)
    assert not downstream.exists()

    assert (
        [step["name"] for step in workspace.flow.data["steps"]],
        workspace.parameters.data["_flow"],
    ) == (
        ["synthesis", "cts", "lec@cts"],
        {"start": "synthesis", "end": "cts", "insert_steps": ["lec@cts"]},
    )


def test_a_derived_range_keeps_the_effective_no_clock_policy(tmp_path, monkeypatch):
    no_clock_skips = ["cts"]
    workspace, flow = _derived(
        tmp_path,
        monkeypatch,
        ledger=[
            ("synthesis", "yosys"),
            ("placement", "placeopt"),
            ("routing", "placeopt"),
        ],
        flow_policy={
            "preset": "rtl2gds",
            "no_clock": True,
            "skip_steps": no_clock_skips,
        },
    )

    derive_range.bound_derived_flow(workspace, flow, "", "routing")

    assert (
        [step["name"] for step in workspace.flow.data["steps"]],
        workspace.parameters.data["_flow"],
    ) == (
        ["synthesis", "placement", "routing"],
        {
            "start": "synthesis",
            "end": "routing",
            "no_clock": True,
            "skip_steps": no_clock_skips,
        },
    )


@pytest.mark.parametrize(("from_step", "through_step"), [("lec@cts", "routing"), ("", "lec@cts")])
def test_an_inserted_step_cannot_bound_the_range(tmp_path, monkeypatch, from_step, through_step):
    workspace, flow = _derived(tmp_path, monkeypatch)

    with pytest.raises(WorkspaceLifecycleError, match="lec@cts is an inserted step"):
        derive_range.bound_derived_flow(workspace, flow, from_step, through_step)


completed_source = test_managed_workspace_fork_cli.completed_source


@pytest.fixture
def committed_source(completed_source):
    """Seal the managed CLI fixture's physical outputs and actual step dependencies."""
    project, source, steps = completed_source
    return project, source, commit_steps(load_workspace(source), steps)


def commit_steps(workspace, steps):
    source = workspace.directory
    records = workspace.flow.steps()
    for record, step in zip(records, steps, strict=True):
        name = record["name"]
        attempt = f"committed-{name}"
        request = build_step_request(source, records, step, attempt_id=attempt, layout_image=False)
        write_request(request)
        request = load_request(step.directory)
        if name == "rcx":
            (step.output.dir / "gcd_TYPICAL_25C.spef").write_text("*SPEF")
        if name == "power_analysis":
            (step.output.dir / "power.tsv.gz").write_bytes(b"committed power")
        if name == "synthesis":
            shutil.copyfile(step.output.verilog, step.output.golden_verilog)
        response = build_step_response(request, step, succeeded=True, declared_spef=None)
        store = GenerationStore(step.directory, name)
        staging = store.prepare_staging(attempt)
        for path in response_paths(response):
            target = staging / path.relative_to(step.directory)
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(path, target)
        write_response(step.directory, response)
        write_response(staging, response)
        upstream = _authoritative_request_upstream(workspace, request)
        head = store.commit_generation(attempt, upstream_generation_ids=upstream).head
        record.update(
            state="Success", active_generation_id=attempt, manifest_sha256=head.manifest_sha256
        )
    assert save_ledger(workspace.flow)
    assert all(row["state"] == "Success" and row["active_generation_id"] for row in records)
    return records


@pytest.mark.parametrize("cli", [False, True], ids=["api", "cli"])
@pytest.mark.parametrize(("start", "end"), [("sta", "sta"), ("cts", "routing")])
def test_bounded_fork_of_committed_flow(committed_source, start, end, cli):
    project, source, records = committed_source
    target = project / "bounded"
    if not cli:
        # A schema-3 source may predate the current flow options projection.
        workspace = load_workspace(source)
        workspace.flow.data.pop("options", None)
        assert save_ledger(workspace.flow)
    original = (source / "home/flow.json").read_bytes()
    if cli:
        command = ["workspace", "fork", source.name, target.name, "--project", str(project)]
        assert cli_main.run([*command, "--from", start, "--to", end, "--plain"]) == 0
    else:
        derive_workspace(source, target, reset_from_step=start, through_step=end)
    assert (source / "home/flow.json").read_bytes() == original
    ledger = json.loads((target / "home/flow.json").read_text())
    rows = ledger["steps"]
    names = [row["name"] for row in records]
    expected = names[names.index(start) : names.index(end) + 1]
    assert [(row["name"], row["state"]) for row in rows] == [(name, "Unstart") for name in expected]
    assert ledger["topology"] == build_flow_topology(rows)
    assert ledger["step_results_digest"] == results_digest(rows)
    assert all("active_generation_id" not in row and "manifest_sha256" not in row for row in rows)
    proof = read_upstream_provenance(target)
    assert proof and (proof["mode"], proof["entry_step"], proof["end_step"]) == (
        "bounded",
        start,
        end,
    )
    assert proof["source_workspace_path"] == str(source)
    assert set(proof["inherited_steps"]) == set(names[: names.index(start)])
    assert set(proof["entry_inputs"]) == {"verilog", "def", "golden_verilog"}
    for item in proof["entry_inputs"].values():
        path = target / item["path"]
        assert path.parent == target / "origin"
        assert sha256(path.read_bytes()).hexdigest() == item["sha256"]
    for record in records:
        directory = target / record["directory"]
        retained = start == "sta" and record["name"] == "rcx"
        assert directory.exists() == (retained or record["name"] in expected)
        assert (directory / ".generations/head.json").is_file() == retained


@pytest.mark.parametrize("golden", ["synthesis", "macro_placement"])
def test_bounded_handoff_uses_only_committed_design_and_golden(committed_source, golden):
    project, source, records = committed_source
    rows = {r["name"]: r for r in records}
    if golden != "synthesis":
        workspace = load_workspace(source)
        path = source / rows[golden]["directory"] / f"output/gcd_{golden}.v.gz"
        workspace.flow.get_step("cts").setdefault("info", {})["golden_verilog"] = str(path)
        assert save_ledger(workspace.flow)
    expected = {}
    for role, name, suffix in (
        ("def", "placement", "def.gz"),
        ("verilog", "placement", "v.gz"),
        ("golden_verilog", golden, "v.gz"),
    ):
        row = rows[name]
        directory = source / row["directory"]
        relative = f"output/gcd_{name}.{suffix}"
        artifact = directory / ".generations" / row["active_generation_id"] / relative
        expected[role] = sha256(artifact.read_bytes()).hexdigest()
        (directory / relative).write_bytes(b"tampered")
    child = project / "child"
    derive_workspace(source, child, reset_from_step="cts", through_step="routing")
    proof = read_upstream_provenance(child)
    assert proof
    assert {
        role: sha256((child / item["path"]).read_bytes()).hexdigest()
        for role, item in proof["entry_inputs"].items()
    } == expected


@pytest.mark.parametrize("start", ["sta", "emir"])
def test_bounded_request_and_manifest_bind_retained_providers(committed_source, start):
    project, source, records = committed_source
    child = project / "bounded"
    workspace = derive_workspace(source, child, reset_from_step=start, through_step=start)
    steps = build_flow_for_workspace(workspace).workspace_steps
    commit_steps(workspace, steps)
    request = load_request(steps[0].directory)
    providers = {AnalysisData.PARASITICS: "rcx"}
    if start == "emir":
        providers[AnalysisData.POWER] = "power_analysis"
    rows = {row["name"]: row for row in records}
    assert request.upstream == {
        item: UpstreamResponse(
            rows[name]["directory"],
            rows[name]["active_generation_id"],
            rows[name]["manifest_sha256"],
            require_committed=True,
        )
        for item, name in providers.items()
    }
    store = GenerationStore(request.directory, start)
    head = store.read_head()
    assert head is not None
    assert ArtifactResolver(store).verify_head_manifest(head).upstream_generation_ids == {
        name: rows[name]["active_generation_id"] for name in providers.values()
    }


def test_bounded_sta_prefers_declared_spef_over_retained_rcx(committed_source):
    project, source, records = committed_source
    child = project / "bounded"
    workspace = derive_workspace(source, child, reset_from_step="sta", through_step="sta")
    step = build_flow_for_workspace(workspace).workspace_steps[0]
    declared = child / "declared.spef"
    declared.write_text("*SPEF")

    def request_for(spef):
        return build_step_request(
            child,
            workspace.flow.steps(),
            step,
            attempt_id="resume",
            layout_image=False,
            declared_spef=spef,
        )

    request = request_for(declared)
    assert AnalysisData.PARASITICS not in request.upstream
    assert parasitics_source(request, declared_spef=declared) == ParasiticsSource(None)

    rcx = next(row for row in records if row["name"] == "rcx")
    assert request_for(None).upstream[AnalysisData.PARASITICS] == UpstreamResponse(
        rcx["directory"],
        rcx["active_generation_id"],
        rcx["manifest_sha256"],
        require_committed=True,
    )


@pytest.mark.parametrize(
    ("provider", "start", "filename"),
    [
        ("rcx", "sta", "gcd_TYPICAL_25C.spef"),
        ("power_analysis", "emir", "power.tsv.gz"),
    ],
)
def test_bounded_provider_uses_verified_generation(committed_source, provider, start, filename):
    project, source, records = committed_source
    row = next(r for r in records if r["name"] == provider)
    folder = row["directory"]
    relative = f"output/{filename}"
    sealed = f"{folder}/.generations/{row['active_generation_id']}/{relative}"
    expected = (source / sealed).read_bytes()
    (source / folder / relative).write_bytes(b"tampered mirror")
    child = project / "bounded"
    workspace = derive_workspace(source, child, reset_from_step=start, through_step=start)
    source.rename(project / "offline")
    mirror = child / folder / relative
    assert mirror.read_bytes() == expected
    mirror.write_bytes(b"tampered after fork")
    step = build_flow_for_workspace(workspace).workspace_steps[0]
    request = build_step_request(
        child, workspace.flow.steps(), step, attempt_id="resume", layout_image=False
    )

    def provider_path():
        if provider == "power_analysis":
            return power_source(request)
        spefs = parasitics_source(request, declared_spef=None)
        return spefs.accepted[0] if spefs and spefs.accepted else None

    assert provider_path() == child / sealed
    assert (child / sealed).read_bytes() == expected
    (child / sealed).chmod(0o644)
    (child / sealed).write_bytes(b"corrupted generation")
    assert provider_path() is None
    with pytest.raises(WorkspaceLifecycleError, match="Cannot verify"):
        derive_workspace(child, project / "invalid", reset_from_step=start)


@pytest.mark.parametrize(
    ("name", "start", "filename"),
    [
        ("placement", "cts", "gcd_placement.def.gz"),
        ("synthesis", "cts", "gcd_synthesis.v.gz"),
        ("rcx", "sta", "gcd_TYPICAL_25C.spef"),
    ],
)
def test_bounded_fork_rejects_corrupted_committed_output(committed_source, name, start, filename):
    project, source, records = committed_source
    row = next(r for r in records if r["name"] == name)
    directory = source / row["directory"]
    sealed = directory / ".generations" / row["active_generation_id"] / "output" / filename
    sealed.chmod(0o644)
    sealed.write_bytes(b"corrupt")
    with pytest.raises(WorkspaceLifecycleError, match="Cannot verify"):
        derive_workspace(source, project / "invalid", reset_from_step=start, through_step=start)
    assert not (project / "invalid").exists()


def test_bounded_fork_rejects_output_replaced_before_handoff_copy(committed_source, monkeypatch):
    project, source, records = committed_source
    row = next(r for r in records if r["name"] == "rcx")
    generation = source / row["directory"] / ".generations" / row["active_generation_id"]
    sealed = generation / "output/gcd_TYPICAL_25C.spef"
    copy_tree = derive.copy_workspace_tree

    def replace_after_tree_copy(*args, **kwargs):
        copy_tree(*args, **kwargs)
        sealed.chmod(0o644)
        sealed.write_bytes(b"*FAKE")

    monkeypatch.setattr(derive, "copy_workspace_tree", replace_after_tree_copy)
    child = project / "invalid"
    with pytest.raises(WorkspaceLifecycleError, match="checksum mismatch"):
        derive_workspace(source, child, reset_from_step="sta", through_step="sta")
    assert not child.exists()
    assert not list(project.glob(".invalid.staging-*"))


def complete_bounded(source, parent, start, end):
    workspace = derive_workspace(source, parent, reset_from_step=start, through_step=end)
    steps = build_flow_for_workspace(workspace).workspace_steps
    for step in steps:
        for path in (step.output.verilog, step.output.def_):
            if path:
                shutil.copyfile(source / path.relative_to(parent), path)
    return commit_steps(workspace, steps)


def test_bounded_sta_keeps_rcx_generated_after_the_physical_handoff(committed_source):
    project, source, _ = committed_source
    parent = project / "analysis"
    complete_bounded(source, parent, "rcx", "sta")
    child = project / "sta"
    workspace = derive_workspace(parent, child, reset_from_step="sta", through_step="sta")
    parent.rename(project / "offline")
    step = build_flow_for_workspace(workspace).workspace_steps[0]
    request = build_step_request(
        child, workspace.flow.steps(), step, attempt_id="resume", layout_image=False
    )
    spefs = parasitics_source(request, declared_spef=None)
    assert spefs and spefs.accepted and spefs.accepted[0].read_bytes() == b"*SPEF"
