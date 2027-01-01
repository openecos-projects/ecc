"""A continuation must consume local pinned copies of the exact accepted generation."""

import json
import os
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from chipcompiler.analysis.quality.reader import Workspace as EvidenceWorkspace
from chipcompiler.cli import main as cli_main
from chipcompiler.data.handshake.messages import (
    DesignFiles,
    ResponseStatus,
    StepInputs,
    StepRequest,
    StepResponse,
    UpstreamResponse,
)
from chipcompiler.data.signoff.lineage import response_paths
from chipcompiler.data.types import AnalysisData, StateEnum
from chipcompiler.data.workspace.layout import LecInput
from chipcompiler.data.workspace.provenance import bounded_origin, read_upstream_provenance
from chipcompiler.diagnostics.core.model import WorkspaceError
from chipcompiler.engine import rerun
from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
from chipcompiler.engine.step.input_bindings import (
    _authoritative_request_upstream,
    bind_design_inputs,
)
from chipcompiler.engine.step.worker.runner import _build_requested_step
from chipcompiler.engine.workspace.derive import derive_workspace
from chipcompiler.engine.workspace.lifecycle import WorkspaceLifecycleError
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.storage.artifacts.handshake import load_verified_response, write_response
from chipcompiler.storage.artifacts.readiness import (
    missing_design_data,
    parasitics_source,
    power_source,
)
from chipcompiler.storage.artifacts.request import build_step_request
from chipcompiler.storage.artifacts.response import build_step_response
from chipcompiler.storage.artifacts.stale import stale_steps
from chipcompiler.storage.generation.store import GenerationStore
from chipcompiler.storage.ledger.writer import save_ledger
from chipcompiler.storage.workspace import load_workspace
from chipcompiler.tools.ecc.signoff.lec import evaluate_post_route_lec
from chipcompiler.tools.lec_result import write_step_result
from test.engine import test_workspace_derive as fixtures
from test.engine import test_workspace_derive_range as ranges
from test.flow_fixture import step_fields

source_workspace = fixtures.source_workspace
completed_source = ranges.completed_source
committed_source = ranges.committed_source
lec_source = ranges.lec_source
preview_probes = ranges.preview_probes
physical_source = ranges.physical_source


def _publish(workspace, *, origin=None, power=False):
    """Commit genuine generation metadata and leave a different mutable mirror."""
    flow = build_flow_for_workspace(workspace)
    step = "power_analysis" if power else "cts"
    record = workspace.flow.get_step(step)
    directory = workspace.directory / record["directory"]
    store = GenerationStore(directory, step)
    attempt = "trial-" + workspace.directory.name
    staging = store.prepare_staging(attempt)
    output = (origin or directory) / "output"
    name = "power.tsv.gz" if power else "placed.def.gz"
    (staging / "output").mkdir()
    (staging / "output" / name).write_text("committed")
    (directory / "output" / name).write_text("mirror")
    response = StepResponse(
        step=step,
        tool=record["tool"],
        attempt_id=attempt,
        status=ResponseStatus.SUCCESS,
        design=DesignFiles() if power else DesignFiles(def_=output / name),
        design_states=frozenset(),
        outputs={AnalysisData.POWER: (output / name,)} if power else {},
        design_source=None,
        upstream={},
        warnings=frozenset(),
    )
    write_response(staging, response)
    write_response(directory, response)
    head = store.commit_generation(attempt).head
    record.update(
        state="Success",
        active_generation_id=attempt,
        manifest_sha256=head.manifest_sha256,
    )
    assert flow.save()
    return UpstreamResponse(directory.name, attempt, head.manifest_sha256, require_committed=True)


def _request(child: Path, link: UpstreamResponse, *, power=False):
    return StepRequest(
        workspace_directory=child,
        step="emir" if power else "routing",
        tool="ecc" if power else "placeopt",
        step_directory="emir_ecc" if power else "routing_placeopt",
        attempt_id="next",
        inputs=StepInputs(
            design=DesignFiles(def_=child / link.step_directory / "output/placed.def.gz")
        ),
        design_source=None if power else link,
        upstream={AnalysisData.POWER: link} if power else {},
        final_step=True,
        layout_image=False,
    )


def _bound(request):
    with ExitStack() as pins:
        path = bind_design_inputs(request, pins).inputs.design.def_
        assert path is not None
        assert path.read_text() == "committed"
        return path


def _sealed(root, link):
    return root / link.step_directory / ".generations" / link.attempt_id


def test_relocation_preserves_request_and_evidence_order_including_stale_data(
    source_workspace, tmp_path
):
    link = _publish(source_workspace)
    source = source_workspace.directory
    folder = source / link.step_directory
    at = (folder / "rsp.json").stat().st_mtime_ns
    stamps = {
        "req.json": at,
        "params.json": at + 1_000_000,
        "analysis/expired.json": at - 1_000_000,
        "feature/measured.json": at + 2_000_000,
    }
    for name, timestamp in stamps.items():
        path = folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"design": str(folder / "output")}))
        os.utime(path, ns=(timestamp, timestamp))
    child = tmp_path / "branch"
    derive_workspace(source, child, reset_from_step="routing", source_workspace_id="source-id")
    reader = EvidenceWorkspace(child, "branch", {}, {})
    for name, timestamp in stamps.items():
        original, relocated = folder / name, child / link.step_directory / name
        assert original.stat().st_mtime_ns == relocated.stat().st_mtime_ns == timestamp
        assert original.stat().st_ino != relocated.stat().st_ino
        assert str(source) in original.read_text()
        assert str(child) in relocated.read_text()
        sample = reader.read_json(relocated.relative_to(child))
        if timestamp < at:
            assert sample is None
        else:
            assert sample == {"design": str(child / link.step_directory / "output")}
    assert [issue["code"] for issue in reader.issues] == ["stale_artifact"]


@pytest.mark.parametrize("power", [False, True])
def test_fork_reads_only_the_pinned_copy_after_two_hops(source_workspace, tmp_path, power):
    link = _publish(source_workspace, power=power)
    source = source_workspace.directory
    before = {p.name: p.read_bytes() for p in _sealed(source, link).iterdir() if p.is_file()}
    branch, child = tmp_path / "branch", tmp_path / "child"
    reset = "emir" if power else "routing"
    derive_workspace(source, branch, reset_from_step=reset, source_workspace_id="source-id")
    derive_workspace(branch, child, reset_from_step=reset, source_workspace_id="branch-id")
    for root in (source, branch, child):
        assert {
            p.name: p.read_bytes() for p in _sealed(root, link).iterdir() if p.is_file()
        } == before
    assert str(child) in (child / link.step_directory / "rsp.json").read_text()
    # Never consult the relocated mutable response or require a mounted ancestor.
    (child / link.step_directory / "rsp.json").unlink()
    branch.rename(tmp_path / "offline-branch")
    source.rename(tmp_path / "offline-source")
    request = _request(child, link, power=power)
    if power:
        assert power_source(request) == _sealed(child, link) / "output/power.tsv.gz"
    else:
        assert _bound(request) == _sealed(child, link) / "output/placed.def.gz"


@pytest.mark.parametrize("fault", ["sibling", "other-step", "traversal"])
def test_matching_filename_cannot_authorize_another_origin(source_workspace, tmp_path, fault):
    step = source_workspace.flow.get_step("cts")["directory"]
    source = source_workspace.directory
    origin = {
        "sibling": tmp_path / "elsewhere" / step,
        "other-step": source / "different_step",
        "traversal": source / step / "output" / "..",
    }[fault]
    link = _publish(source_workspace, origin=origin)
    target = tmp_path / "copy"
    with pytest.raises(WorkspaceError):
        _bound(_request(source, link))
    with pytest.raises(WorkspaceLifecycleError, match="Cannot verify retained generation"):
        derive_workspace(source, target, reset_from_step="routing")
    assert not target.exists()


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "manifest",
        "file",
        "symlink",
        "deleted",
        "missing",
        "state",
        "source_workspace_id",
        "source_workspace_path",
        "directory",
        "active_generation_id",
        "manifest_sha256",
        "chain",
        "mode",
    ],
)
def test_invalid_fork_cannot_recover_from_a_mutable_mirror(source_workspace, tmp_path, fault):
    link = _publish(source_workspace)
    target = tmp_path / "copy"
    derive_workspace(source_workspace.directory, target, reset_from_step="routing")
    proof = target / "home/upstream_provenance.json"
    saved = json.loads(proof.read_text())
    record = saved["inherited_steps"]["cts"]
    artifact = _sealed(target, link) / "output/placed.def.gz"
    if fault == "head":
        link = replace(link, attempt_id="different")
    elif fault == "manifest":
        link = replace(link, manifest_sha256="0" * 64)
    elif fault in ("file", "symlink", "deleted"):
        artifact.parent.chmod(0o755)
        artifact.unlink()
        if fault == "file":
            artifact.write_text("corrupted")
        elif fault == "symlink":
            artifact.symlink_to(_sealed(source_workspace.directory, link) / "output/placed.def.gz")
    elif fault == "missing":
        proof.unlink()
    else:
        if fault == "chain":
            saved["lineage_chain"][-1]["workspace_path"] = str(tmp_path / "elsewhere")
        elif fault in ("source_workspace_path", "mode"):
            saved[fault] = "invalid"
        else:
            record[fault] = "wrong"
        proof.write_text(json.dumps(saved))
    with pytest.raises(WorkspaceError):
        _bound(_request(target, link))


def test_fork_rejects_symlink_in_source_generation(source_workspace, tmp_path):
    link = _publish(source_workspace)
    source = source_workspace.directory
    sealed = _sealed(source, link) / "output/placed.def.gz"
    sealed.parent.chmod(0o755)
    target = tmp_path / "copy"
    original = tmp_path / "same-bytes"
    sealed.rename(original)
    sealed.symlink_to(original)
    with pytest.raises(WorkspaceLifecycleError, match="Linked generation"):
        derive_workspace(source, target, reset_from_step="routing")
    assert not target.exists()
    assert sealed.is_symlink() and original.read_text() == "committed"


def test_new_generation_in_immediate_parent_has_a_new_origin(source_workspace, tmp_path):
    source = source_workspace.directory
    previous = _publish(source_workspace)
    parent = derive_workspace(source, tmp_path / "intermediate", reset_from_step="routing")
    accepted = _publish(parent)
    assert previous.attempt_id != accepted.attempt_id
    child = tmp_path / "result"
    derive_workspace(parent.directory, child, reset_from_step="routing")
    assert _bound(_request(child, accepted)) == _sealed(child, accepted) / "output/placed.def.gz"
    with pytest.raises(WorkspaceError):
        _bound(_request(child, previous))


def test_invalid_proof_cannot_be_reissued_by_refork(source_workspace, tmp_path):
    link = _publish(source_workspace)
    source = source_workspace.directory
    parent, child = tmp_path / "parent", tmp_path / "child"
    derive_workspace(source, parent, reset_from_step="routing")
    proof = parent / "home/upstream_provenance.json"
    original = proof.read_bytes()
    source_bytes = (_sealed(source, link) / "rsp.json").read_bytes()

    def derive_child(**kwargs):
        return derive_workspace(
            parent, child, reset_from_step="routing", command_id="retry", **kwargs
        )

    def assert_refused():
        with pytest.raises(WorkspaceError):
            _bound(_request(parent, link))
        with pytest.raises(WorkspaceLifecycleError) as exc:
            derive_child()
        assert exc.value.code == "workspace_invalid"
        assert not child.exists() and not list(tmp_path.glob(".child.staging-*"))

    for field in ("state", "branch_step", "entry_step", "mode", "source_workspace_path"):
        doc = json.loads(original)
        record = doc["inherited_steps"]["cts"] if field == "state" else doc
        record[field] = "changed"
        proof.write_text(json.dumps(doc))
        assert_refused()
    proof.write_bytes(b"{")
    assert_refused()
    proof.write_bytes(original)
    moved = tmp_path / "moved-home"
    proof.parent.rename(moved)
    proof.parent.symlink_to(moved, target_is_directory=True)
    assert_refused()
    proof.parent.unlink()
    moved.rename(proof.parent)
    event = parent / "log/prior.events.jsonl"
    event.parent.mkdir(exist_ok=True)
    event.symlink_to(proof)
    with pytest.raises(WorkspaceLifecycleError, match="Linked generation"):
        derive_child()
    assert not child.exists() and not list(tmp_path.glob(".child.staging-*"))
    event.unlink()

    def fail_registration(publish):
        with publish():
            assert _bound(_request(child, link)).is_file()
            raise OSError("registration failed")

    with pytest.raises(OSError, match="registration failed"):
        derive_child(commit_workspace=fail_registration)
    assert not child.exists() and not list(tmp_path.glob(".child.staging-*"))
    assert proof.read_bytes() == original
    assert (_sealed(source, link) / "rsp.json").read_bytes() == source_bytes
    assert _bound(_request(parent, link)).is_file()
    derive_child()
    sealed = _sealed(child, link) / "rsp.json"
    original_inode = sealed.stat().st_ino
    derive_child()
    assert sealed.stat().st_ino == original_inode
    assert _bound(_request(child, link)).is_file()


def test_each_generation_only_crosses_hops_that_retained_its_step(source_workspace, tmp_path):
    source = source_workspace.directory
    timing = _publish(source_workspace)
    branch, later, earlier = (tmp_path / name for name in ("branch", "later", "earlier"))
    workspace = derive_workspace(source, branch, reset_from_step="routing")
    source.rename(tmp_path / "offline-source")
    power = _publish(workspace, power=True)
    derive_workspace(branch, later, reset_from_step="emir")
    branch.rename(tmp_path / "offline-branch")
    assert _bound(_request(later, timing)).is_file()
    assert power_source(_request(later, power, power=True)) == (
        _sealed(later, power) / "output/power.tsv.gz"
    )
    derive_workspace(later, earlier, reset_from_step="routing")
    assert _bound(_request(earlier, timing)).is_file()
    assert not _sealed(earlier, power).exists()
    proof = earlier / "home/upstream_provenance.json"
    doc = json.loads(proof.read_text())
    doc["lineage_chain"][1]["branch_step"] = "cts"
    proof.write_text(json.dumps(doc))
    with pytest.raises(WorkspaceError):
        _bound(_request(earlier, timing))
    with pytest.raises(WorkspaceLifecycleError, match="Cannot verify"):
        derive_workspace(earlier, tmp_path / "invalid", reset_from_step="routing")
    # A replacement run beginning at that step does not reuse the damaged proof.
    fresh = tmp_path / "replace"
    derive_workspace(earlier, fresh, reset_from_step="cts")
    assert not _sealed(fresh, timing).exists()


def test_resume_sta_preserves_committed_checker_and_producers(committed_source, monkeypatch):
    project, source, records = committed_source
    target = project / "continued"
    rows = {row["name"]: row for row in records}
    lec = load_verified_response(
        source / rows["post_route_lec"]["directory"], require_committed=True
    )
    assert lec and response_paths(lec) == ()
    assert {link.attempt_id for link in lec.upstream.values()} == {
        rows[name]["active_generation_id"] for name in ("synthesis", "filler")
    }
    command = ["workspace", "fork", source.name, target.name, "--project", str(project)]
    assert cli_main.run([*command, "--from", "sta", "--plain"]) == 0
    source.rename(project / "offline")
    proof = read_upstream_provenance(target)
    assert proof and proof["source_workspace_path"] == str(source)
    prefix = list(rows)[: list(rows).index("sta")]
    inherited = proof["inherited_steps"]
    assert set(inherited) == set(prefix)
    ledger = json.loads((target / "home/flow.json").read_text())
    for row in ledger["steps"][: len(prefix)]:
        name = row["name"]
        assert row["state"] == inherited[name]["state"] == "Success"
        for field in ("active_generation_id", "manifest_sha256"):
            assert row[field] == inherited[name][field] == rows[name][field]

    workspace = load_workspace(target)
    flow = build_flow_for_workspace(workspace)
    assert not stale_steps(target, [row["directory"] for row in records])
    assert rerun.selected_step_names(flow) == list(rows)[len(prefix) :]
    assert rerun.selected_step_names(flow, only="sta") == ["sta"]

    def verify_sta_inputs(step, **kwargs):
        assert step.name == "sta"
        request = build_step_request(
            target, workspace.flow.steps(), step, attempt_id="rerun", layout_image=False
        )
        assert not missing_design_data(request, step, declared_spef=None)
        with ExitStack() as pins:
            bound = bind_design_inputs(request, pins).inputs.design
            assert bound.verilog and bound.def_ and request.design_source
            filler = _sealed(target, request.design_source)
            assert bound.verilog.is_relative_to(filler) and bound.def_.is_relative_to(filler)
        rcx = _sealed(target, request.upstream[AnalysisData.PARASITICS])
        spefs = parasitics_source(request, declared_spef=None)
        assert spefs and spefs.accepted == (rcx / "output/gcd_TYPICAL_25C.spef",)
        return StateEnum.Success

    monkeypatch.setattr(flow, "run_step", verify_sta_inputs)
    result = rerun.run_resume(flow, through="sta")
    assert result.ok and result.executed == ("sta",)
    assert read_upstream_provenance(target) == proof


def test_resume_routing_from_completed_bounded_parent(committed_source, monkeypatch):
    project, source, _ = committed_source
    parent, child = project / "bounded", project / "continued"
    records = ranges.complete_bounded(source, parent, "cts", "routing")
    cts = records[0]
    workspace = derive_workspace(parent, child, reset_from_step="routing")
    proof = read_upstream_provenance(child)
    assert proof and bounded_origin(proof) == read_upstream_provenance(parent)
    assert proof["inherited_steps"]["cts"]["source_workspace_id"] == parent.name
    parent.rename(project / "offline-bounded")
    source.rename(project / "offline-source")
    flow = build_flow_for_workspace(workspace)
    assert rerun.selected_step_names(flow) == ["routing"]

    def verify_routing_inputs(step, **kwargs):
        request = build_step_request(
            child, workspace.flow.steps(), step, attempt_id="retry", layout_image=False
        )
        link = request.design_source
        assert link == UpstreamResponse(
            cts["directory"],
            cts["active_generation_id"],
            cts["manifest_sha256"],
            require_committed=True,
        )
        with ExitStack() as pins:
            bound = bind_design_inputs(request, pins).inputs.design
            assert bound.verilog and bound.def_
            assert all(
                path.is_relative_to(_sealed(child, link)) for path in (bound.verilog, bound.def_)
            )
        return StateEnum.Success

    monkeypatch.setattr(flow, "run_step", verify_routing_inputs)
    result = rerun.run_resume(flow, through="routing")
    assert result.ok and result.executed == ("routing",)
    assert workspace.flow.steps()[0] == {
        **cts,
        "info": {"golden_verilog": str(workspace.design.golden_verilog)},
    }


@pytest.mark.parametrize("entry", ["lec@synthesis", "pre_floorplan"])
def test_continuation_after_synthesis_without_def(physical_source, entry):
    project, source, steps = physical_source
    workspace = load_workspace(source)
    synthesis = steps[0]
    synthesis.output.def_.unlink()
    ranges.commit_steps(workspace, steps)
    rtl = workspace.design.origin_verilog
    if entry == "lec@synthesis":
        workspace.flow.data["steps"].insert(
            1,
            {
                "name": entry,
                "tool": "kepler_formal",
                "state": "Unstart",
                **step_fields(entry, "kepler_formal"),
            },
        )
    else:
        workspace.flow.get_step(entry).setdefault("info", {})["golden_verilog"] = str(rtl)
    assert save_ledger(workspace.flow)

    child = ranges._preview_and_fork(project, source, "continued", "--from", entry)
    proof = read_upstream_provenance(child.directory)
    assert proof and proof["mode"] == "continuation"
    assert {key: item["path"] for key, item in proof["entry_inputs"].items()} == {
        "golden_verilog": str(rtl.relative_to(source)),
        "verilog": str(synthesis.output.verilog.relative_to(source)),
    }


def test_continuation_post_route_lec_inputs(lec_source, completed_source):
    project, source, records, golden = lec_source
    rows = {r["name"]: r for r in records}
    outputs = {step.name: step.output for step in completed_source[2]}
    expected = ranges._tamper_handoff(source, rows, "filler", golden)
    paths = {
        "verilog": outputs["filler"].verilog,
        "def": outputs["filler"].def_,
        "golden_verilog": outputs[golden].verilog,
    }
    lec = source / rows[ranges._LEC]["directory"]
    config = lec / "script/lec_config.yaml"
    stale = [[str(lec / "data" / f"{role}_compare.v")] for role in ("golden", "gate")]
    config.write_text(yaml.safe_dump({"input_paths": stale}))
    other = lec / "script/custom.yaml"
    other.write_text(f"# keep {source}/ untouched")
    target = project / "continued # branch"
    workspace = derive_workspace(source, target, reset_from_step=ranges._LEC)
    proof = read_upstream_provenance(target)
    assert proof and proof["mode"] == "continuation"
    text = (target / config.relative_to(source)).read_text()
    assert text.startswith("# Auto-generated by kepler_formal.builder - DO NOT EDIT MANUALLY\n")
    assert str(source) not in text and ".staging-" not in text
    assert yaml.safe_load(text)["input_paths"] == [
        [str(target / paths[key].relative_to(source))] for key in ("golden_verilog", "verilog")
    ]
    assert (target / other.relative_to(source)).read_bytes() == other.read_bytes()
    assert proof["entry_inputs"] == {
        role: {
            "path": str(path.relative_to(source)),
            "sha256": sha256(expected[role]).hexdigest(),
            "size_bytes": len(expected[role]),
        }
        for role, path in paths.items()
    }
    assert proof["inherited_steps"]["filler"]["outputs"] == {
        role: proof["entry_inputs"][role] for role in ("verilog", "def")
    }
    step = build_flow_for_workspace(workspace).get_workspace_step(ranges._LEC)
    assert step is not None
    request = build_step_request(
        target, workspace.flow.steps(), step, attempt_id="resume", layout_image=False
    )
    with ExitStack() as pins:
        bound = bind_design_inputs(request, pins)
        worker = _build_requested_step(workspace, bound)
        reference = (
            target
            / rows[golden]["directory"]
            / ".generations"
            / rows[golden]["active_generation_id"]
            / "output"
            / paths["golden_verilog"].name
        )
        assert isinstance(worker.input, LecInput) and worker.input.gate_verilog
        assert worker.input.golden_verilog == bound.inputs.golden_verilog == reference
        assert reference.read_bytes() == expected["golden_verilog"]
        assert worker.input.gate_verilog.read_bytes() == expected["verilog"]
        assert not missing_design_data(bound, worker, declared_spef=None)
        write_step_result(worker, proven=True)
    workspace.flow.get_step(ranges._LEC)["state"] = "Success"
    assert save_ledger(workspace.flow)
    lineage = resolve_signoff_lineage(workspace)
    assert not lineage.issues
    assert evaluate_post_route_lec(target, workspace=workspace, lineage=lineage).status == "proven"


def test_legacy_lec_override_accepts_the_physical_response(completed_source):
    _, source, steps = completed_source
    outputs = {step.name: step.output.verilog for step in steps}
    ranges._declare_golden_override(source, outputs["synthesis"], outputs["macro_placement"])
    workspace = load_workspace(source)
    flow = build_flow_for_workspace(workspace)
    producer = flow.get_workspace_step("macro_placement")
    lec = flow.get_workspace_step(ranges._LEC)
    assert producer is not None and lec is not None

    def request(step):
        return build_step_request(
            source, workspace.flow.steps(), step, attempt_id=step.name, layout_image=False
        )

    upstream = request(producer)
    response = build_step_response(upstream, producer, succeeded=True, declared_spef=None)
    write_response(upstream.directory, response)
    assert not missing_design_data(request(lec), lec, declared_spef=None)


def test_lec_override_requires_its_own_committed_producer(committed_source, completed_source):
    project, source, records = committed_source
    paths = {s.name: s.output.verilog for s in completed_source[2]}
    ranges._declare_golden_override(source, paths["synthesis"], paths["macro_placement"])
    workspace = load_workspace(source)
    step = build_flow_for_workspace(workspace).get_workspace_step(ranges._LEC)
    assert step is not None

    def request_for_lec():
        return build_step_request(
            source, workspace.flow.steps(), step, attempt_id="lec", layout_image=False
        )

    request = request_for_lec()
    row = next(r for r in records if r["name"] == "macro_placement")
    link = request.upstream[AnalysisData.GOLDEN_NETLIST]
    assert link == UpstreamResponse(
        row["directory"],
        row["active_generation_id"],
        row["manifest_sha256"],
        require_committed=True,
    )
    assert not missing_design_data(request, step, declared_spef=None)
    assert _authoritative_request_upstream(workspace, request)["macro_placement"] == link.attempt_id
    (source / link.step_directory / ".generations").rename(project / "offline")
    assert paths["macro_placement"].is_file()
    for stale in (request, request_for_lec()):
        assert missing_design_data(stale, step, declared_spef=None) == {AnalysisData.GOLDEN_NETLIST}
        with pytest.raises(WorkspaceError), ExitStack() as pins:
            bind_design_inputs(stale, pins)
        with pytest.raises(WorkspaceError):
            _authoritative_request_upstream(workspace, stale)


@pytest.mark.parametrize(
    ("step", "entry"),
    [
        ("synthesis", ranges._LEC),
        ("filler", ranges._LEC),
        ("macro_placement", ranges._LEC),
        ("synthesis", "cts"),
        ("filler", "harden"),
    ],
)
def test_continuation_rejects_corrupt_generation(
    committed_source, completed_source, preview_probes, step, entry
):
    project, source, records = committed_source
    paths = {s.name: s.output.verilog for s in completed_source[2]}
    if step == "macro_placement":
        ranges._declare_golden_override(source, paths["synthesis"], paths[step])
    row = next(r for r in records if r["name"] == step)
    sealed = (
        source
        / row["directory"]
        / ".generations"
        / row["active_generation_id"]
        / "output"
        / paths[step].name
    )
    sealed.chmod(0o644)
    sealed.write_bytes(b"corrupt")
    ranges._reject_fork(project, source, ("--from", entry))
    with pytest.raises(WorkspaceLifecycleError) as caught:
        derive_workspace(source, project / "invalid", reset_from_step=entry)
    assert caught.value.code == "workspace_invalid"
    assert not (project / "invalid").exists()
