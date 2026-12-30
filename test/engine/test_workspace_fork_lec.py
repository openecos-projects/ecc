"""Fork real sealed producers and an empty-output checker that consumes them."""

import shutil
from contextlib import ExitStack
from dataclasses import replace

import pytest

from chipcompiler.data.handshake import DesignFiles, UpstreamResponse, load_response
from chipcompiler.data.types import AnalysisData
from chipcompiler.data.workspace.errors import WorkspaceLifecycleError
from chipcompiler.engine.step.input_bindings import bind_design_inputs
from chipcompiler.engine.workspace import derive
from chipcompiler.engine.workspace.provenance import drop_inherited_steps, read_upstream_provenance
from chipcompiler.engine.workspace.reset import build_flow_for_workspace, prepare_steps_for_rerun
from chipcompiler.storage.artifacts.handshake import load_verified_response, write_response
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.storage.ledger.writer import save_ledger
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.tools.lec_result import write_step_result
from test.cli.project import test_managed_workspace_fork_cli
from test.cli.project.test_workspace_fork_lineage import _copy_signoff_evidence
from test.cli.project.test_workspace_fork_plan import _complete_and_resolve, _fork, _step
from test.engine.test_signoff_lineage import _check_cli, _rate_physical_gates
from test.flow_fixture import publish_response
from test.test_signoff_package import _make_signoff_workspace

completed_source = test_managed_workspace_fork_cli.completed_source


def _commit(workspace, name, **changes):
    row = workspace.flow.get_step(name)
    directory = workspace.directory / row["directory"]
    publish_response(workspace.directory, directory.name)
    response = load_response(directory)
    assert response is not None
    response = replace(response, **changes)
    store = GenerationStore(directory, name)
    staging = store.prepare_staging(response.attempt_id)
    shutil.copytree(directory / "output", staging / "output")
    write_response(staging, response)
    write_response(directory, response)
    head = store.commit_generation(response.attempt_id).head
    row.update(
        state="Success",
        active_generation_id=response.attempt_id,
        manifest_sha256=head.manifest_sha256,
    )
    return UpstreamResponse(
        directory.name, response.attempt_id, head.manifest_sha256, require_committed=True
    )


def _prove(workspace, fixture):
    names = [row["name"] for row in workspace.flow.steps()]
    _copy_signoff_evidence(workspace, fixture, names)
    for row in workspace.flow.steps():
        row["state"] = "Success"
    upstream = {}
    if "synthesis" in names:
        golden = _step(workspace, "synthesis").output.verilog
        upstream[AnalysisData.GOLDEN_NETLIST] = _commit(
            workspace,
            "synthesis",
            design=DesignFiles(verilog=golden),
            outputs={AnalysisData.GOLDEN_NETLIST: (golden,)},
        )
    _commit(workspace, "routing")  # Skipped by the bounded copy.
    layout = _step(workspace, "filler").output
    filler = _commit(
        workspace,
        "filler",
        design=DesignFiles(verilog=layout.verilog, def_=layout.def_, gds=layout.gds),
    )
    write_step_result(_step(workspace, "post_route_lec"), proven=True)
    _commit(workspace, "post_route_lec", design_source=filler, upstream=upstream, outputs={})
    workspace.flow.data["run_id"] = "parent-run"
    assert save_ledger(workspace.flow)
    _rate_physical_gates(workspace.directory)


@pytest.fixture
def proven(completed_source):
    project, source, _ = completed_source
    fixture = _make_signoff_workspace(project.parent)
    _prove(load_workspace(source), fixture)
    return project, fixture


@pytest.mark.parametrize("entry", ["rcx", "sta", "harden"])
@pytest.mark.parametrize("bounded", [False, True])
def test_proof_survives_late_fork(proven, entry, bounded, capsys):
    project, fixture = proven
    options = ["--to", "harden", "--bounded"] if bounded else []
    plan = _fork(project, "source", "child", "--from", entry, *options)
    child = load_workspace(project / "child")
    assert "run_id" not in child.flow.data
    if bounded:
        assert [row["name"] for row in child.flow.steps()] == plan["reset_steps"]
    else:
        original = load_workspace(project / "source").flow.get_step("post_route_lec")
        assert original["state"] == "Success"
        assert child.flow.get_step("post_route_lec") == original
    _check_proven(child, fixture, plan, capsys)


def _check_proven(child, fixture, plan, capsys):
    _copy_signoff_evidence(child, fixture, plan["reset_steps"])
    _complete_and_resolve(child)
    _rate_physical_gates(child.directory)
    rc, gates = _check_cli(child.directory, capsys)
    assert (rc, gates["lec_proven"]["status"]) == (0, "pass"), gates


def test_bounded_harden_rechecks_ancestor_gds(proven, capsys):
    project, fixture = proven
    plan = _fork(project, "source", "child", "--from", "harden", "--to", "harden", "--bounded")
    child = load_workspace(project / "child")
    _check_proven(child, fixture, plan, capsys)
    gds = _step(load_workspace(project / "source"), "filler").output.gds
    gds.unlink()
    gds.write_bytes(b"different nonempty layout")
    rc, gates = _check_cli(child.directory, capsys)
    assert (rc, gates["flow_complete"]["reason"]) == (6, "inherited_layout_modified"), gates


@pytest.mark.parametrize("field", ["def_", "gds"])
@pytest.mark.parametrize("during_copy", [False, True])
def test_refork_rejects_changed_inherited_layout(proven, field, during_copy, monkeypatch):
    project, _ = proven
    _fork(project, "source", "child", "--from", "harden")
    child = load_workspace(project / "child")
    path = getattr(_step(child, "filler").output, field).relative_to(child.directory)
    copy = derive.verify_retained_outputs

    def change(root):
        (root / path).unlink()
        (root / path).write_bytes(b"changed")

    def copying(source, outputs, *, staging):
        copy(source, outputs, staging=staging)
        change(staging)

    if during_copy:
        monkeypatch.setattr(derive, "verify_retained_outputs", copying)
    else:
        change(child.directory)
        monkeypatch.setattr(
            derive, "copy_workspace_tree", lambda *a, **kw: pytest.fail("copied invalid source")
        )
    with pytest.raises(WorkspaceLifecycleError) as error:
        derive.derive_workspace(child.directory, project / "third", reset_from_step="harden")
    assert error.value.code == "workspace_invalid"
    assert not (project / "third").exists()


def test_refork_without_filler_mirror_preserves_producer_and_proof(proven, capsys):
    project, fixture = proven
    _fork(project, "source", "child", "--from", "harden")
    child = project / "child"
    prior = read_upstream_provenance(child)
    assert prior is not None
    filler = prior["inherited_steps"]["filler"]
    (child / filler["directory"] / "rsp.json").unlink()
    plan = _fork(project, "child", "third", "--from", "harden")
    third = load_workspace(project / "third")
    current = read_upstream_provenance(third.directory)
    assert current is not None and current["inherited_steps"]["filler"] == filler
    assert filler["source_workspace_id"] == "source"
    assert third.flow.get_step("post_route_lec")["state"] == "Success"
    _check_proven(third, fixture, plan, capsys)


@pytest.mark.parametrize("only", ["post_route_lec", "sta"])
def test_partial_rerun_keeps_other_producers(proven, only):
    project, _ = proven
    _fork(project, "source", "child", "--from", "harden")
    child = load_workspace(project / "child")
    flow = build_flow_for_workspace(child)
    drop_inherited_steps(child.directory, [only])
    step = flow.get_workspace_step(only)
    assert step is not None
    prepare_steps_for_rerun(child, flow, [step])
    request = build_step_request(
        child.directory, child.flow.steps(), step, attempt_id="retry", layout_image=False
    )
    assert request.design_source is not None and request.design_source.attempt_id
    with ExitStack() as pins:
        bound = bind_design_inputs(request, pins)
        netlist = bound.inputs.design.verilog
        assert netlist is not None and netlist.is_file() and ".generations" in netlist.parts
    for name in ("filler", "synthesis"):
        row = child.flow.get_step(name)
        rsp = load_verified_response(child.directory / row["directory"], require_committed=True)
        assert rsp is not None and rsp.attempt_id == row["active_generation_id"]


def test_bounded_producer_survives_two_continuations(proven):
    project, fixture = proven
    _fork(project, "source", "first", "--from", "placement", "--to", "harden", "--bounded")
    _prove(load_workspace(project / "first"), fixture)
    origin = read_upstream_provenance(project / "first")
    assert origin is not None and origin["mode"] == "bounded"
    for parent, child in (("first", "second"), ("second", "third")):
        _fork(project, parent, child, "--from", "harden")
        workspace = load_workspace(project / child)
        assert workspace.flow.get_step("post_route_lec")["state"] == "Success"
        doc = read_upstream_provenance(workspace.directory)
        assert doc is not None and doc["mode"] == "continuation"
        assert doc["bounded_origin"] == origin
        assert doc["lineage_chain"][-1]["workspace_id"] == parent
        assert doc["inherited_steps"]["filler"]["source_workspace_id"] == "first"
        row = workspace.flow.get_step("filler")
        assert load_verified_response(
            workspace.directory / row["directory"], require_committed=True
        )


@pytest.mark.parametrize(
    "name, field",
    [("filler", "verilog"), ("filler", "def_"), ("filler", "gds"), ("synthesis", "verilog")],
)
def test_inherited_design_change_blocks_signoff(proven, name, field, capsys):
    project, fixture = proven
    plan = _fork(project, "source", "child", "--from", "harden")
    child = load_workspace(project / "child")
    _copy_signoff_evidence(child, fixture, plan["reset_steps"])
    _complete_and_resolve(child)
    _rate_physical_gates(child.directory)
    path = getattr(_step(child, name).output, field)
    path.unlink()
    path.write_bytes(b"changed")
    assert _check_cli(child.directory, capsys)[0] != 0


def test_bounded_fork_rejects_missing_committed_filler_gds(proven):
    project, _ = proven
    source = load_workspace(project / "source")
    _step(source, "filler").output.gds.unlink()
    target = project / "child_missing_gds"
    with pytest.raises(WorkspaceLifecycleError) as error:
        derive.derive_workspace(
            source.directory,
            target,
            reset_from_step="harden",
            through_step="harden",
            bounded=True,
        )
    assert error.value.code == "workspace_invalid"
    assert not target.exists()


def test_bounded_fork_preserves_proven_lec_without_ancestor_rsp_mirror(proven, capsys):
    project, fixture = proven
    source = load_workspace(project / "source")
    lec_dir = source.directory / source.flow.get_step("post_route_lec")["directory"]
    (lec_dir / "rsp.json").unlink()
    plan = _fork(
        project, "source", "child_no_mirror", "--from", "harden", "--to", "harden", "--bounded"
    )
    child = load_workspace(project / "child_no_mirror")
    _check_proven(child, fixture, plan, capsys)
