"""Bounded forks preserve the selected range and its frozen handoff."""

import json
import shutil
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import chipcompiler.engine.workspace.derive as derive
import chipcompiler.engine.workspace.derive_range as derive_range
from chipcompiler.cli import main as cli_main
from chipcompiler.data import Workspace, load_workspace
from chipcompiler.data.flow.topology import build_flow_topology
from chipcompiler.data.handshake.codec import load_request
from chipcompiler.data.handshake.inputs import step_inputs
from chipcompiler.data.handshake.messages import ParasiticsSource, UpstreamResponse
from chipcompiler.data.signoff.lineage import response_paths
from chipcompiler.data.step.projection import results_digest
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.provenance import read_upstream_provenance
from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
from chipcompiler.engine.step.input_bindings import _authoritative_request_upstream
from chipcompiler.engine.workspace.derive import derive_workspace
from chipcompiler.engine.workspace.derive_plan import plan_derive
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.storage.artifacts.handshake import write_request, write_response
from chipcompiler.storage.artifacts.readiness import (
    missing_design_data,
    parasitics_source,
    power_source,
)
from chipcompiler.storage.artifacts.request import (
    build_step_request,
    resolve_verified_entry_artifact,
)
from chipcompiler.storage.artifacts.response import build_step_response
from chipcompiler.storage.generation.store import ArtifactResolver, GenerationStore
from chipcompiler.storage.ledger.writer import save_ledger
from chipcompiler.tools.ecc.lec_gates import post_route_lec_netlists
from chipcompiler.tools.ecc.signoff.lec import evaluate_post_route_lec
from chipcompiler.tools.lec_result import write_step_result
from test.cli.project import test_managed_workspace_fork_cli, test_workspace_fork_plan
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
preview_probes = test_workspace_fork_plan.preview_probes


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


def test_entry_artifact_requires_an_accepted_manifest_entry(committed_source):
    _, source, records = committed_source
    row = next(r for r in records if r["name"] == "filler")
    directory = source / row["directory"]
    relative = (directory / "output/gcd_filler.v.gz").relative_to(source)
    sealed = directory / ".generations" / row["active_generation_id"] / "output" / relative.name
    assert resolve_verified_entry_artifact(source, records, relative) == sealed
    unlisted = directory / "output/retained-output"
    assert unlisted.is_file() and resolve_verified_entry_artifact(source, records, unlisted) is None
    failed = {**row, "state": "Failed"}
    assert resolve_verified_entry_artifact(source, [failed], relative) is None


def _tamper_handoff(source, rows, producer, golden):
    """Keep the sealed bytes for comparison and spoil the public output mirrors."""
    expected = {}
    for role, name, suffix in (
        ("def", producer, "def.gz"),
        ("verilog", producer, "v.gz"),
        ("golden_verilog", golden, "v.gz"),
    ):
        row = rows[name]
        directory = source / row["directory"]
        relative = f"output/gcd_{name}.{suffix}"
        artifact = directory / ".generations" / row["active_generation_id"] / relative
        expected[role] = artifact.read_bytes()
        (directory / relative).write_bytes(b"tampered")
    return expected


@pytest.mark.parametrize("golden", ["synthesis", "macro_placement"])
@pytest.mark.parametrize("end", ["routing", ""])
def test_handoff_uses_only_committed_design_and_golden(
    committed_source, completed_source, golden, end
):
    project, source, records = committed_source
    rows = {r["name"]: r for r in records}
    if golden != "synthesis":
        paths = {s.name: s.output.verilog for s in completed_source[2]}
        _declare_golden_override(source, paths["synthesis"], paths[golden], entry="cts")
    expected = _tamper_handoff(source, rows, "placement", golden)
    child = project / "child"
    derive_workspace(source, child, reset_from_step="cts", through_step=end)
    proof = read_upstream_provenance(child)
    assert proof
    assert {
        role: (child / item["path"]).read_bytes() for role, item in proof["entry_inputs"].items()
    } == expected


_LEC = "post_route_lec"
_LEC_RANGE = ("--from", _LEC, "--to", _LEC)


def _declare_golden_override(source, synthesis, override, entry=_LEC):
    workspace = load_workspace(source)
    for name, path in (("placement", synthesis), (entry, override)):
        workspace.flow.get_step(name).setdefault("info", {})["golden_verilog"] = str(path)
    assert save_ledger(workspace.flow)


@pytest.fixture(params=["synthesis", "macro_placement"])
def lec_source(committed_source, completed_source, request):
    project, source, records = committed_source
    outputs = {step.name: step.output for step in completed_source[2]}
    golden = request.param
    if golden != "synthesis":
        _declare_golden_override(source, outputs["synthesis"].verilog, outputs[golden].verilog)
    return project, source, records, golden


@pytest.mark.parametrize("cli", [False, True], ids=["api", "cli"])
def test_bounded_post_route_lec(lec_source, preview_probes, cli):
    project, source, records, golden = lec_source
    target = project / "lec"
    rows = {r["name"]: r for r in records}
    expected = _tamper_handoff(source, rows, "filler", golden)
    if cli:
        _preview_and_fork(project, source, target.name, *_LEC_RANGE)
    else:
        derive_workspace(source, target, reset_from_step=_LEC, through_step=_LEC)

    ledger = json.loads((target / "home/flow.json").read_text())
    assert ledger["schema_version"] == 3
    (row,) = ledger["steps"]
    assert (row["name"], row["state"]) == (_LEC, "Unstart")
    assert "input_step" not in row and "input_step" not in row["info"]
    assert {r["name"] for r in records if (target / r["directory"]).exists()} == {_LEC}
    proof = read_upstream_provenance(target)
    assert proof and proof["mode"] == "bounded"
    inputs = proof["entry_inputs"]
    paths = {key: target / item["path"] for key, item in inputs.items()}
    assert {key: path.read_bytes() for key, path in paths.items()} == expected
    assert {key: item["sha256"] for key, item in inputs.items()} == {
        key: sha256(data).hexdigest() for key, data in expected.items()
    }
    gate, layout, reference = paths["verilog"], paths["def"], paths["golden_verilog"]
    assert gate.parent == layout.parent == reference.parent == target / "origin"
    assert set(gate.parent.glob("*.v.gz")) == {gate, reference}
    assert row["info"]["golden_verilog"] == str(reference)
    db = json.loads((target / "config/db_ecc.json").read_text())["INPUT"]
    assert (db["verilog_path"], db["def_path"]) == (str(gate), str(layout))
    config = (target / row["directory"] / "script/lec_config.yaml").read_text()
    assert str(source) not in config and ".staging-" not in config
    assert yaml.safe_load(config)["input_paths"] == [[str(reference)], [str(gate)]]

    source.rename(project / "offline")
    workspace = load_workspace(target)
    (step,) = build_flow_for_workspace(workspace).workspace_steps
    request = build_step_request(
        target, workspace.flow.steps(), step, attempt_id="resume", layout_image=False
    )
    assert missing_design_data(request, step, declared_spef=None) == frozenset()
    assert (request.inputs.design.verilog, request.inputs.design.def_) == (gate, layout)
    assert request.inputs.golden_verilog == reference
    assert (step.input.golden_verilog, step.input.gate_verilog) == (reference, gate)
    assert post_route_lec_netlists(workspace) == (reference, gate)
    write_step_result(step, proven=True)
    workspace.flow.steps()[0]["state"] = "Success"
    assert save_ledger(workspace.flow)
    assert evaluate_post_route_lec(target).status == "proven"


@pytest.mark.parametrize("case", ["synthesis", "override", "same_as_gate", "frozen"])
def test_bounded_post_route_lec_requires_golden(completed_source, preview_probes, case):
    project, source, steps = completed_source
    paths = {s.name: s.output.verilog for s in steps}
    if case == "synthesis":
        paths["synthesis"].unlink()
    elif case == "frozen":
        test_workspace_fork_plan._fork(project, source.name, "lec", *_LEC_RANGE)
        source = project / "lec"
        load_workspace(source).design.golden_verilog.unlink()
    else:
        override = paths["filler"] if case == "same_as_gate" else source / "missing.v"
        _declare_golden_override(source, paths["synthesis"], override)
    _reject_fork(project, source, _LEC_RANGE, "golden netlist")


@pytest.mark.parametrize("alias", ["mirror", "sealed", "same_generation", "sealed_golden"])
def test_lec_rejects_aliases_before_copy(committed_source, preview_probes, monkeypatch, alias):
    project, source, records = committed_source
    rows = {r["name"]: r for r in records}
    gate = source / rows["filler"]["directory"] / "output/gcd_filler.v.gz"
    synthesis = source / rows["synthesis"]["directory"] / "output/gcd_synthesis.v.gz"
    golden = source / "origin/golden.v.gz"
    if alias == "same_generation":
        golden = gate
    elif alias == "sealed_golden":
        golden = synthesis
        gate.unlink()
        gate.hardlink_to(resolve_verified_entry_artifact(source, records, golden))
    else:
        golden.hardlink_to(
            gate if alias == "mirror" else resolve_verified_entry_artifact(source, records, gate)
        )
    _declare_golden_override(source, synthesis, golden)
    monkeypatch.setattr(derive, "copy_workspace_tree", lambda *a, **kw: pytest.fail("copied"))
    for options in (_LEC_RANGE, ("--from", _LEC)):
        _reject_fork(project, source, options, "distinct golden netlist")


def test_physical_entry_requires_declared_golden(completed_source, preview_probes):
    project, source, _ = completed_source
    workspace = load_workspace(source)
    workspace.flow.get_step("cts").setdefault("info", {})["golden_verilog"] = "missing.v"
    assert save_ledger(workspace.flow)
    for options in (("--from", "cts", "--to", "routing"), ("--from", "cts")):
        _reject_fork(project, source, options, "golden netlist")


def _reject_fork(project, source, options, reason=None):
    invoke = test_workspace_fork_plan._invoke_fork
    preview = invoke(project, source.name, "invalid", *options, "--dry-run")
    actual = invoke(project, source.name, "invalid", *options)
    assert preview.exit_code == actual.exit_code == 1, (preview.output, actual.output)
    diagnostic = json.loads(preview.stdout)["diagnostics"][0]
    error = json.loads(actual.stdout)[0]
    assert diagnostic["code"] == error["error"]
    assert error["error"] in {"step_input_missing", "workspace_invalid"}
    if reason:
        assert error["error"] == "step_input_missing"
        assert reason in diagnostic["summary"] and reason in error["reason"]
    assert not (project / "invalid").exists()


def _preview_and_fork(project, source, target, *options):
    fork = test_workspace_fork_plan._fork
    preview = fork(project, source.name, target, *options, "--dry-run")
    assert not (project / target).exists()
    actual = fork(project, source.name, target, *options)
    assert preview == test_workspace_fork_plan._preview_plan(actual)
    return load_workspace(project / target)


@pytest.fixture
def physical_source(completed_source, preview_probes):
    """Supply the two extra PDK resources checked by EMIR and harden previews."""
    _, source, _ = completed_source
    workspace = load_workspace(source)
    layer_map = workspace.pdk.root / "techfile/icsprout55.layermap"
    layer_map.parent.mkdir(exist_ok=True)
    layer_map.touch()
    technology = workspace.pdk.root / "process.tech"
    technology.touch()
    config = workspace.config["emir"]
    emir = json.loads(config.read_text())
    emir["technology_file_path"] = str(technology)
    config.write_text(json.dumps(emir))
    return completed_source


def test_bounded_lec_through_harden_requires_frozen_layout(physical_source):
    project, source, steps = physical_source
    outputs = {s.name: s.output for s in steps}
    options = ("--from", _LEC, "--to", "harden", "--bounded")
    child = _preview_and_fork(project, source, "physical", *options)
    design = child.design
    inputs = {s.name: step_inputs(s) for s in build_flow_for_workspace(child).workspace_steps}
    for name in (_LEC, "harden"):
        assert (inputs[name].design.verilog, inputs[name].design.def_) == (
            design.origin_verilog,
            design.origin_def,
        )
    assert inputs[_LEC].golden_verilog == design.golden_verilog
    for path, original in (
        (design.origin_verilog, outputs["filler"].verilog),
        (design.origin_def, outputs["filler"].def_),
        (design.golden_verilog, outputs["synthesis"].verilog),
    ):
        assert path.parent == child.directory / "origin"
        assert path.read_bytes() == original.read_bytes()
    outputs["filler"].def_.unlink()
    _reject_fork(project, source, options, "DEF")


def test_post_synthesis_lec_and_netlist_only_refork(physical_source):
    project, source, steps = physical_source
    early = _preview_and_fork(
        project, source, "early", "--from", "pre_floorplan", "--to", "harden", "--bounded"
    )
    assert early.design.golden_verilog is None
    assert "synthesis" not in {row["name"] for row in early.flow.steps()}
    gate = next(s.output.verilog for s in steps if s.name == "filler")
    shutil.copyfile(gate, early.directory / gate.relative_to(source))
    early.flow.get_step("filler")["state"] = "Success"
    assert save_ledger(early.flow)
    golden = early.design.origin_verilog.read_bytes()
    for target in ("standalone", "refork"):
        early = _preview_and_fork(project, early.directory, target, *_LEC_RANGE)
        (lec,) = build_flow_for_workspace(early).workspace_steps
        assert lec.input.def_ is early.design.origin_def is None
        lineage = resolve_signoff_lineage(early)
        assert not lineage.issues
        assert [(hop["workspace_id"], hop["verified"]) for hop in lineage.lineage_chain] == [
            ("early", "sha256"),
            ("source", "sha256"),
        ]
        assert lec.input.gate_verilog.read_bytes() == gate.read_bytes()
        assert lec.input.golden_verilog.read_bytes() == golden
        assert (
            lec.input.gate_verilog.parent
            == lec.input.golden_verilog.parent
            == early.directory / "origin"
        )


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_lec_refork_rejects_source_aliases(completed_source, preview_probes, link):
    project, source, _ = completed_source
    child = _preview_and_fork(project, source, "standalone", *_LEC_RANGE)
    golden, gate = child.design.golden_verilog, child.design.origin_verilog
    golden.unlink()
    create_alias = golden.symlink_to if link == "symlink" else golden.hardlink_to
    create_alias(gate)
    for options in (_LEC_RANGE, ("--from", _LEC), ()):
        _reject_fork(project, child.directory, options, "distinct golden netlist")


@pytest.mark.parametrize(
    ("step", "suffix"), [("filler", "v"), ("filler", "def"), ("synthesis", "v")]
)
def test_lec_preview_verifies_committed_inputs(committed_source, preview_probes, step, suffix):
    project, source, records = committed_source
    row = next(r for r in records if r["name"] == step)
    directory = source / row["directory"]
    relative = f"output/gcd_{step}.{suffix}.gz"
    sealed = directory / ".generations" / row["active_generation_id"] / relative
    mirror = directory / relative
    mirror.unlink()
    child = _preview_and_fork(project, source, "verified", *_LEC_RANGE)
    (frozen,) = (child.directory / "origin").glob(f"*{mirror.name}")
    assert frozen.read_bytes() == sealed.read_bytes()
    assert not mirror.exists()
    shutil.copyfile(sealed, mirror)
    sealed.chmod(0o644)
    sealed.write_bytes(b"corrupt")
    _reject_fork(project, source, _LEC_RANGE)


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
