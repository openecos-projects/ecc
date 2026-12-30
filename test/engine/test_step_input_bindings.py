import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest

from chipcompiler.data import EccStep, OriginDesign, Workspace
from chipcompiler.data.flow.document import FlowStepEntry
from chipcompiler.data.handshake import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
    write_response,
)
from chipcompiler.data.step import STEP_DIRECTORIES
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace import Flow
from chipcompiler.diagnostics.model import WorkspaceError
from chipcompiler.engine.step.input_bindings import (
    _authoritative_request_upstream,
    bind_design_inputs,
)
from chipcompiler.engine.step.worker.runner import _build_requested_step
from chipcompiler.engine.storage.generations import GenerationStore
from chipcompiler.storage.artifacts.readiness import missing_design_data
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.tools.ecc.post_harden_checklist import (
    post_harden_step_checklist_items,
    stage_post_harden_evidence,
)
from chipcompiler.tools.kepler_formal.builder import build_step
from chipcompiler.tools.klayout_tool.gds_labels import chip_finish_origin_shift
from test.flow_fixture import current_flow_document


def _commit(root: Path, step: str, files: dict[str, str], *, source=None, summary=None):
    directory = root / STEP_DIRECTORIES[step]
    directory.mkdir(parents=True, exist_ok=True)
    attempt = "run_" + step
    store = GenerationStore(directory, step)
    staging = store.prepare_staging(attempt)
    artifacts = {}
    for kind, name in files.items():
        path = directory / "output" / name
        path.parent.mkdir(exist_ok=True)
        target = staging / "output" / name
        target.parent.mkdir(exist_ok=True)
        artifacts[kind] = path
        if kind == "db":
            path.mkdir()
            target.mkdir()
            path = path / "layout.bin"
            target = target / "layout.bin"
        path.write_text("modified mirror")
        target.write_text(f"accepted {step} {kind}")
    response = StepResponse(
        step=step,
        tool="klayout" if step in {"chip_finish", "dummy_fill", "gds_drc"} else "ecc",
        attempt_id=attempt,
        status=ResponseStatus.SUCCESS,
        design=DesignFiles(**artifacts),
        design_states=frozenset(),
        outputs={},
        design_source=source,
        upstream={},
        warnings=frozenset(),
    )
    write_response(staging, response)
    if summary is not None:
        feature = directory / "feature" / f"{step}.step.json"
        feature.parent.mkdir(exist_ok=True)
        feature.write_text(json.dumps(summary))
        stage_post_harden_evidence(directory, step, staging)
        feature.write_text("{}")
    head = store.commit_generation(attempt).head
    return UpstreamResponse(directory.name, attempt, head.manifest_sha256, require_committed=True)


def _workspace(root):
    return Workspace(
        directory=root,
        design=OriginDesign(name="top"),
        flow=Flow(
            data={
                "steps": [
                    FlowStepEntry(
                        name=name,
                        tool="klayout",
                        directory=STEP_DIRECTORIES[name],
                        state="Success",
                        category="pnr",
                    )
                    for name in ["chip_finish", "dummy_fill", "gds_lvs"]
                ]
            }
        ),
    )


def _request(root, source, design):
    return StepRequest(
        workspace_directory=root,
        step="gds_lvs",
        tool="klayout",
        step_directory=STEP_DIRECTORIES["gds_lvs"],
        attempt_id="check",
        inputs=StepInputs(design=design),
        design_source=source,
        upstream={},
        final_step=True,
        layout_image=False,
    )


def _lineage(root):
    physical = _commit(root, "filler", {"def_": "top.def.gz", "verilog": "top.v.gz"})
    harden = _commit(root, "harden", {"gds": "top.gds"}, source=physical)
    finish = _commit(
        root,
        "chip_finish",
        {"gds": "finished.gds"},
        source=harden,
        summary={"origin_shift_um": [30, 32], "output_gds": "output/finished.gds"},
    )
    fill = _commit(
        root,
        "dummy_fill",
        {"gds": "filled.gds"},
        source=finish,
        summary={"output_gds": "output/filled.gds"},
    )
    design = DesignFiles(
        def_=root / physical.step_directory / "output/top.def.gz",
        verilog=root / physical.step_directory / "output/top.v.gz",
        gds=root / fill.step_directory / "output/filled.gds",
    )
    return _request(root, fill, design)


def test_runtime_uses_latest_gds_and_inherited_def_and_verilog(tmp_path):
    request = _lineage(tmp_path)
    workspace = _workspace(tmp_path)
    with ExitStack() as pins:
        bound = bind_design_inputs(request, pins)
        step = _build_requested_step(workspace, bound)
        design = bound.inputs.design
        assert design.gds and design.def_ and design.verilog
        assert step.input.gds == design.gds
        assert step.input.def_ == design.def_
        assert step.input.verilog == design.verilog
        assert [f.read_text() for f in (design.gds, design.def_, design.verilog)] == [
            "accepted dummy_fill gds",
            "accepted filler def_",
            "accepted filler verilog",
        ]
        assert chip_finish_origin_shift(workspace, design.gds) == (30, 32)
        finish = tmp_path / STEP_DIRECTORIES["chip_finish"] / ".generations/run_chip_finish"
        assert chip_finish_origin_shift(workspace, finish / "output/finished.gds") == (30, 32)
        summary = finish / "feature/chip_finish.step.json"
        summary.chmod(0o644)
        summary.write_text('{"origin_shift_um":[0,0]}')
        with pytest.raises(ValueError, match="Unverified"):
            chip_finish_origin_shift(workspace, design.gds)


def test_bad_generation_or_unaccepted_attempt_cannot_use_existing_mirror(tmp_path):
    request = _lineage(tmp_path)
    assert request.design_source is not None
    stale = replace(request.design_source, attempt_id="other")
    with ExitStack() as pins, pytest.raises(WorkspaceError):
        bind_design_inputs(replace(request, design_source=stale), pins)
    committed = tmp_path / STEP_DIRECTORIES["filler"] / ".generations/run_filler/output/top.def.gz"
    committed.chmod(0o644)
    committed.write_text("tampered")
    with ExitStack() as pins, pytest.raises(WorkspaceError):
        bind_design_inputs(request, pins)


@pytest.mark.parametrize("declared", ["project.def", "project/output/design.def"])
def test_project_and_legacy_inputs_are_preserved(tmp_path, declared):
    request = _lineage(tmp_path)
    inputs = replace(
        request.inputs, design=replace(request.inputs.design, def_=tmp_path / declared)
    )
    with ExitStack() as pins:
        bound = bind_design_inputs(replace(request, inputs=inputs), pins)
        assert bound.inputs.design.def_ == tmp_path / declared
        assert bound.inputs.design.gds != request.inputs.design.gds
        for link in (None, UpstreamResponse("old_ecc", "legacy")):
            legacy = _request(tmp_path, link, DesignFiles(gds=tmp_path / "old_ecc/output/top.gds"))
            assert bind_design_inputs(legacy, pins) == legacy


def test_database_binding_checks_every_file_in_the_snapshot(tmp_path):
    source = _commit(tmp_path, "filler", {"db": "snapshot"})
    path = tmp_path / source.step_directory / "output/snapshot"
    request = _request(tmp_path, source, DesignFiles(db=path))
    with ExitStack() as pins:
        db = bind_design_inputs(request, pins).inputs.design.db
        assert db is not None
        assert (db / "layout.bin").read_text() == "accepted filler db"
        db.chmod(0o755)
        (db / "unlisted.bin").write_text("unverified")
    with ExitStack() as pins, pytest.raises(WorkspaceError):
        bind_design_inputs(request, pins)


def test_checklist_uses_pinned_summary_and_manifest_database(tmp_path):
    directory = tmp_path / STEP_DIRECTORIES["gds_drc"]
    report = directory / "report/top.lyrdb"
    report.parent.mkdir(parents=True)
    report.write_text("<report-database><items/></report-database>")
    _commit(
        tmp_path,
        "gds_drc",
        {},
        summary={"report_lyrdb": "report/top.lyrdb", "total_violations": 0, "clean": True},
    )
    report.unlink()
    workspace = _workspace(tmp_path)
    step = EccStep(name="gds_drc", directory=directory)
    items = post_harden_step_checklist_items(workspace, step)
    assert [item["state"] for item in items] == ["pass", "pass"]
    assert all(".generations/run_gds_drc" in item["source"]["path"] for item in items)
    db = directory / ".generations/run_gds_drc/report/top.lyrdb"
    db.chmod(0o644)
    db.write_text("corrupt")
    report.write_text("mirror")
    assert all(item["blocked"] for item in post_harden_step_checklist_items(workspace, step))


@pytest.mark.parametrize("owner", [0, 1], ids=["self", "later"])
def test_golden_override_requires_an_earlier_step(tmp_path, owner):
    workspace = Workspace(directory=tmp_path)
    workspace.flow.data = current_flow_document(
        [
            {"name": "lec@cts", "tool": "kepler_formal", "state": "Unstart"},
            {"name": "routing", "tool": "placeopt", "state": "Success"},
        ]
    )
    records = workspace.flow.steps()
    golden = tmp_path / records[owner]["directory"] / "output/golden.v"
    golden.parent.mkdir(parents=True)
    golden.write_text("mirror without generations")
    records[0]["info"] = {"golden_verilog": str(golden)}
    step = build_step(workspace, "lec@cts", None, tmp_path / "gate.v", golden)
    request = build_step_request(tmp_path, records, step, attempt_id="lec", layout_image=False)

    assert missing_design_data(request, step, declared_spef=None) == {AnalysisData.GOLDEN_NETLIST}
    with pytest.raises(WorkspaceError, match="unanswered"):
        _authoritative_request_upstream(workspace, request)
    with ExitStack() as pins, pytest.raises(WorkspaceError):
        bind_design_inputs(request, pins)


@pytest.mark.parametrize("fault", ["outside_chain", "unlisted", "stale", "mismatched", "missing"])
def test_golden_requires_an_accepted_source(tmp_path, fault):
    golden = _commit(tmp_path, "synthesis", {"verilog": "golden.v"})
    path = tmp_path / golden.step_directory / "output/golden.v"
    request = _request(tmp_path, None, DesignFiles())
    if fault == "unlisted":
        path = path.with_name("unlisted.v")
        path.write_text("mirror only")
    elif fault == "stale":
        golden = replace(golden, attempt_id="stale")
    elif fault == "mismatched":
        path = tmp_path / "mirror.v"
        path.write_text("unverified")
    elif fault == "missing":
        path = None
    request = replace(
        request,
        inputs=StepInputs(golden_verilog=path),
        upstream={} if fault == "outside_chain" else {AnalysisData.GOLDEN_NETLIST: golden},
    )
    with ExitStack() as pins, pytest.raises(WorkspaceError) as caught:
        bind_design_inputs(request, pins)
    assert caught.value.code == "artifact.corrupt_or_stale"
