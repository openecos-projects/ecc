"""End-to-end regressions for forked entry inputs and signoff lineage."""

import gzip
import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from chipcompiler.data import StateEnum, load_workspace
from chipcompiler.data.flow.ledger import save_ledger
from chipcompiler.data.handshake import load_response, write_response
from chipcompiler.data.step import StepDirectories
from chipcompiler.engine import EngineFlow, rerun
from chipcompiler.engine.signoff.lec_evidence import evaluate_post_route_lec
from chipcompiler.engine.signoff.lineage import ResolvedLineageStep, resolve_signoff_lineage
from chipcompiler.engine.snapshot.store import read_engineering_snapshot_from_directory
from chipcompiler.engine.workspace.provenance import read_upstream_provenance
from chipcompiler.tools.ecc.lec_gates import requires_post_route_lec
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from chipcompiler.tools.lec_result import write_step_result as write_lec_result
from test.cli.project.test_workspace_fork_plan import (
    _check_lec_package,
    _complete_and_resolve,
    _fork,
    _fork_with_goldens,
    _invoke_fork,
    _step,
)
from test.engine.test_signoff_lineage import _check_consumers, _rate_physical_gates
from test.flow_fixture import publish_response
from test.test_signoff_package import _make_signoff_workspace

pytest_plugins = ("test.cli.project.test_managed_workspace_fork_cli",)


def test_second_bounded_fork_preserves_explicit_entry_even_with_one_golden(
    completed_source,
):
    project, source, steps = completed_source
    workspace = load_workspace(source)
    workspace.parameters.data["design"] = workspace.design.name = "ysyx210340"
    from chipcompiler.data import save_parameter

    assert save_parameter(workspace.parameters)
    for step in steps:
        for path in (step.output.verilog, step.output.def_):
            if path and path.is_file():
                path.rename(path.with_name(path.name.replace("gcd_", "ysyx210340_")))

    custom = _step(workspace, "macro_placement").output.verilog
    late = _fork_with_goldens(project, workspace, custom)
    db = json.loads(late.config["db"].read_text())
    db["INPUT"]["verilog_path"] = str(_step(late, "routing").output.verilog)
    late.config["db"].write_text(json.dumps(db))
    entry = late.directory / "origin/ysyx210340_preplace.v.gz"
    assert load_workspace(late.directory).design.origin_verilog == entry

    _fork(project, "late", "short", "--to", "routing")
    short = load_workspace(project / "short")
    short_entry = project / "short/origin/ysyx210340_preplace.v.gz"
    assert short.design.origin_verilog == short_entry
    assert json.loads(short.config["db"].read_text())["INPUT"]["verilog_path"] == str(short_entry)
    snap = read_engineering_snapshot_from_directory(project / "short")
    assert snap["workspaceBindings"]["inputs"]["netlist"] == str(short_entry)

    short_db = json.loads(short.config["db"].read_text())
    short_db["INPUT"]["verilog_path"] = str(_step(short, "routing").output.verilog)
    short.config["db"].write_text(json.dumps(short_db))
    _fork(project, "short", "short_reset")
    reset = load_workspace(project / "short_reset")
    reset_entry = project / "short_reset/origin/ysyx210340_preplace.v.gz"
    for candidate in (short, reset):
        expected = candidate.directory / "origin/ysyx210340_preplace.v.gz"
        assert candidate.design.origin_verilog == expected
        assert candidate.design.origin_verilog is not None
        assert candidate.design.origin_verilog.name != (
            "golden_post_route_lec_ysyx210340_override.v.gz"
        )
        db_entry = json.loads(candidate.config["db"].read_text())["INPUT"]["verilog_path"]
        if candidate is short:
            assert db_entry == str(_step(short, "routing").output.verilog)
        else:
            assert db_entry == str(expected)
        snapshot = read_engineering_snapshot_from_directory(candidate.directory)
        assert snapshot["workspaceBindings"]["inputs"]["netlist"] == str(expected)
    assert reset.design.origin_verilog == reset_entry


def _publish_attempt(directory: Path, attempt_id: str) -> None:
    response = load_response(directory)
    assert response is not None
    write_response(directory, replace(response, attempt_id=attempt_id))


def _complete_filler(workspace):
    output = _step(workspace, "filler").output
    output.dir.mkdir(parents=True, exist_ok=True)
    output.verilog.write_bytes(gzip.compress(b"// rerun\nmodule gcd(); endmodule\n"))
    output.def_.write_bytes(gzip.compress(b"# rerun\nVERSION 5.8 ;\n"))
    directory = StepDirectories.of(workspace).path("filler")
    publish_response(workspace.directory, directory.name)
    _publish_attempt(directory, f"{workspace.directory.name}-filler")
    record = next(row for row in workspace.flow.steps() if row["name"] == "filler")
    record["state"] = "Success"
    assert save_ledger(workspace.flow)


def _copy_signoff_evidence(workspace, fixture, steps):
    directories = StepDirectories.of(workspace)
    reports = StepDirectories.at(fixture)
    for name in steps:
        if name in reports.by_step:
            shutil.copytree(reports.path(name), directories.path(name), dirs_exist_ok=True)
    # Replace pre-run checklist snapshots with the fixture's current QoR evidence.
    for directory in directories.scan_names():
        (workspace.directory / directory / "checklist.json").unlink(missing_ok=True)
    shutil.copyfile(fixture / "config/sta_ecc.json", workspace.config["sta"])


def test_bounded_to_continuation_verifies_inherited_filler_layout(completed_source):
    project, _source, _steps = completed_source
    fixture = _make_signoff_workspace(project.parent)
    bounded = _fork(
        project, "source", "first", "--from", "placement", "--to", "harden", "--bounded"
    )
    first = load_workspace(project / "first")
    _copy_signoff_evidence(first, fixture, bounded["reset_steps"])
    _complete_filler(first)
    _complete_and_resolve(first)
    write_lec_result(_step(first, "post_route_lec"), proven=True)

    continued = _fork(project, "first", "cont", "--from", "sta")
    cont = load_workspace(project / "cont")
    _copy_signoff_evidence(cont, fixture, continued["reset_steps"])
    lineage = _complete_and_resolve(cont)
    assert lineage.package_scope == "bounded_with_lineage"
    provenance = read_upstream_provenance(cont.directory)
    assert provenance is not None
    filler = provenance["inherited_steps"]["filler"]
    assert (filler["source_workspace_id"], filler["attempt_id"]) == ("first", "first-filler")
    assert filler["outputs"]["gds"]["sha256"]
    package = EngineFlow(workspace=cont).collect_signoff_package()
    assert package.ok is True, package.missing_required

    gds = _step(cont, "filler").output.gds
    gds.unlink()  # Break the hard link without changing first's layout.
    gds.write_bytes(b"modified after fork")
    lineage = resolve_signoff_lineage(cont)
    assert [issue.code for issue in lineage.issues if issue.blocking] == [
        "inherited_layout_modified"
    ]
    assert rebuild_home_checklist(cont, persist=False)["status"] == "blocked"
    assert EngineFlow(workspace=cont).collect_signoff_package().ok is False


@pytest.mark.parametrize(
    "state, expected",
    [
        (StateEnum.Success, "proven"),
        (StateEnum.Incomplete, "unavailable"),
        (StateEnum.Skipped, "not_required"),
    ],
)
def test_bounded_continuation_honors_declared_lec_producer(
    completed_source, capsys, state, expected
):
    project, source, _ = completed_source
    fixture = _make_signoff_workspace(project.parent)
    original = load_workspace(source)
    # The older proof would match by content if resolution incorrectly fell back to it.
    _copy_signoff_evidence(original, fixture, ["filler"])
    write_lec_result(_step(original, "post_route_lec"), proven=True)
    assert evaluate_post_route_lec(source, workspace=original).status == "proven"

    plan = _fork(project, "source", "first", "--from", "placement", "--to", "harden", "--bounded")
    first = load_workspace(project / "first")
    _copy_signoff_evidence(first, fixture, plan["reset_steps"])
    for row in first.flow.steps():
        row["state"] = state.value if row["name"] == "post_route_lec" else StateEnum.Success.value
    assert save_ledger(first.flow)
    if state == StateEnum.Success:
        write_lec_result(_step(first, "post_route_lec"), proven=True)
        publish_response(first.directory, StepDirectories.of(first).name("post_route_lec"))
    _rate_physical_gates(first.directory)

    for parent, name, args in (
        ("first", "rcx_b", ["--from", "rcx", "--to", "harden", "--bounded"]),
        ("rcx_b", "cont", ["--from", "sta"]),
    ):
        plan = _fork(project, parent, name, *args)
        child = load_workspace(project / name)
        _copy_signoff_evidence(child, fixture, plan["reset_steps"])
        if name == "rcx_b":
            publish_response(child.directory, StepDirectories.of(child).name("rcx"))
        lineage = _complete_and_resolve(child)
        _rate_physical_gates(child.directory)
        entry = lineage.inherited_steps["post_route_lec"]
        assert (entry["source_workspace_id"], entry["state"]) == ("first", state.value)
        if name == "cont":
            assert lineage.inherited_steps["rcx"]["source_workspace_id"] == "rcx_b"
        verdict = evaluate_post_route_lec(child.directory, workspace=child, lineage=lineage)
        assert (verdict.status, verdict.required) == (expected, state != StateEnum.Skipped)
        if verdict.required:
            owner = lineage.resolved_steps["post_route_lec"]
            assert (owner.workspace_id, owner.state, verdict.proof_root) == (
                "first",
                state.value,
                first.directory,
            )
        gates = _check_consumers(child.directory, capsys, expected)
        if state == StateEnum.Success:
            assert gates["lec_proven"]["source"].startswith("first/")
        elif state == StateEnum.Skipped:
            assert gates["final_netlist_available"]["source"].startswith("first/")

    if state == StateEnum.Success:
        # Break hardlinks so the continuation alone changes. A different golden
        # invalidates the proof; changing the physical input breaks the handoff.
        cont = load_workspace(project / "cont", read_only=True)
        golden = cont.design.golden_verilog
        gate = cont.design.origin_verilog
        assert golden is not None and gate is not None
        original_golden = golden.read_bytes()
        golden.unlink()
        golden.write_bytes(b"different golden")
        _check_consumers(cont.directory, capsys, "stale")
        golden.write_bytes(original_golden)
        gate.unlink()
        gate.write_bytes(b"different gate")
        broken_gates = _check_consumers(cont.directory, capsys, "unavailable", exit_code=6)
        assert broken_gates["final_gds_available"]["reason"] == "final_gds_lineage_invalid"
        _check_consumers(project / "rcx_b", capsys, "proven")


def test_bounded_fork_uses_continuation_routing_with_new_filler(completed_source):
    project, _source, _steps = completed_source
    _fork(project, "source", "cont", "--from", "filler")
    cont = load_workspace(project / "cont")
    directories = StepDirectories.of(cont)
    fixture = _make_signoff_workspace(project.parent)
    reports = StepDirectories.at(fixture)
    for row in cont.flow.steps():
        name = row["name"]
        if name == "rcx":
            break
        if name in reports.by_step and name != "synthesis":
            shutil.copytree(reports.path(name), directories.path(name), dirs_exist_ok=True)
            (directories.path(name) / "checklist.json").unlink(missing_ok=True)
        row["state"] = "Success"
    _complete_filler(cont)
    write_lec_result(_step(cont, "post_route_lec"), proven=True)

    _fork(project, "cont", "child", "--from", "rcx", "--to", "harden", "--bounded")
    child = load_workspace(project / "child")
    lineage = resolve_signoff_lineage(child)
    assert not lineage.has_blocking_issues, lineage.issues
    for name, producer in (("routing", "source"), ("filler", "cont")):
        assert lineage.resolved_steps[name] == ResolvedLineageStep(
            name, producer, cont.directory, directories.path(name), "Success"
        )

    _copy_signoff_evidence(child, fixture, StepDirectories.of(child).by_step)
    _complete_and_resolve(child)
    package = EngineFlow(workspace=child).collect_signoff_package()
    assert package.ok, package.missing_required


def test_bounded_continuation_parent_owns_inherited_routing_across_new_filler(completed_source):
    project, _source, _steps = completed_source
    fixture = _make_signoff_workspace(project.parent)
    _fork(project, "source", "first", "--from", "placement", "--to", "harden", "--bounded")
    first = load_workspace(project / "first")
    first_dirs = StepDirectories.of(first)
    for row in first.flow.steps():
        row["state"] = "Success"
        if row["name"] == "routing":
            routing_out = _step(first, "routing").output
            routing_out.dir.mkdir(parents=True, exist_ok=True)
            routing_out.verilog.write_bytes(
                gzip.compress(b"// first routing\nmodule gcd(); endmodule\n")
            )
            routing_out.def_.write_bytes(gzip.compress(b"# first routing\nVERSION 5.8 ;\n"))
            publish_response(first.directory, first_dirs.path("routing").name)
            _publish_attempt(first_dirs.path("routing"), "first-routing")
            break
    assert save_ledger(first.flow)

    _fork(project, "first", "cont", "--from", "filler")
    cont = load_workspace(project / "cont")
    cont_dirs = StepDirectories.of(cont)
    reports = StepDirectories.at(fixture)
    for row in cont.flow.steps():
        name = row["name"]
        if name == "rcx":
            break
        if name in reports.by_step:
            shutil.copytree(reports.path(name), cont_dirs.path(name), dirs_exist_ok=True)
            (cont_dirs.path(name) / "checklist.json").unlink(missing_ok=True)
        row["state"] = "Success"
    _complete_filler(cont)
    write_lec_result(_step(cont, "post_route_lec"), proven=True)

    _fork(project, "cont", "child", "--from", "rcx", "--to", "harden", "--bounded")
    child = load_workspace(project / "child")
    lineage = resolve_signoff_lineage(child)
    assert not lineage.has_blocking_issues, lineage.issues
    for name, producer in (("routing", "first"), ("filler", "cont")):
        assert lineage.resolved_steps[name] == ResolvedLineageStep(
            name, producer, cont.directory, cont_dirs.path(name), "Success"
        )

    _copy_signoff_evidence(child, fixture, StepDirectories.of(child).by_step)
    _complete_and_resolve(child)
    package = EngineFlow(workspace=child).collect_signoff_package()
    assert package.ok, package.missing_required


def test_second_bounded_fork_preserves_routing_attempt_across_filler(completed_source):
    project, source, _steps = completed_source
    _fork(project, "source", "first", "--from", "filler", "--to", "harden", "--bounded")
    first = load_workspace(project / "first")
    _complete_filler(first)
    _fork(project, "first", "second", "--from", "lvs", "--to", "harden", "--bounded")
    second = load_workspace(project / "second")
    routing = StepDirectories.at(source).path("routing")
    response = load_response(routing)
    assert response is not None and response.attempt_id
    provenance = read_upstream_provenance(second.directory)
    assert provenance is not None
    assert provenance["inherited_steps"]["routing"]["attempt_id"] == response.attempt_id
    lineage = resolve_signoff_lineage(second)
    assert not lineage.has_blocking_issues, lineage.issues
    assert lineage.resolved_steps["routing"].step_dir == routing

    _publish_attempt(routing, "source-routing-replaced")
    lineage = resolve_signoff_lineage(second)
    assert "routing" not in lineage.resolved_steps
    assert [issue.code for issue in lineage.issues if issue.blocking] == ["lineage_digest_mismatch"]


def test_rerun_attempt_becomes_bounded_lineage_producer_and_is_verified(
    completed_source,
):
    project, _source, _steps = completed_source
    _fork(project, "source", "cont", "--from", "emir")
    cont = load_workspace(project / "cont")
    flow = EngineFlow(workspace=cont)
    rerun.invalidate_from(flow, "rcx")
    directories = StepDirectories.of(cont)
    new_attempts = {}
    for name in ("rcx", "sta", "power_analysis"):
        record = next(row for row in cont.flow.steps() if row["name"] == name)
        record["state"] = "Success"
        directory = directories.path(name)
        _publish_attempt(directory, f"cont-{name}-new")
        new_attempts[name] = f"cont-{name}-new"
        if name == "sta":
            report = directory / "report/qor_summary.rpt"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("STA from cont's accepted rerun\n")
    assert save_ledger(cont.flow)

    _fork(project, "cont", "emir_new", "--from", "emir", "--to", "harden", "--bounded")
    child = load_workspace(project / "emir_new")
    provenance = read_upstream_provenance(child.directory)
    assert provenance is not None
    assert provenance["inherited_steps"]["sta"]["source_workspace_id"] == "cont"
    assert provenance["inherited_steps"]["sta"]["attempt_id"] == new_attempts["sta"]
    lineage = resolve_signoff_lineage(child)
    assert not lineage.has_blocking_issues, lineage.issues
    sta = lineage.resolved_steps["sta"]
    assert sta.workspace_id == "cont"
    assert "cont's accepted rerun" in (sta.step_dir / "report/qor_summary.rpt").read_text()
    package = EngineFlow(workspace=child).collect_signoff_package()
    manifest = json.loads((Path(package.package_dir) / "summary.json").read_text())
    assert manifest["provenance"]["resolvedSteps"]["sta"]["workspace_id"] == "cont"
    packaged_reports = list((Path(package.package_dir) / "final/reports/sta").rglob("*.rpt"))
    assert any("cont's accepted rerun" in report.read_text() for report in packaged_reports)

    _publish_attempt(directories.path("sta"), "cont-sta-replaced")
    lineage = resolve_signoff_lineage(load_workspace(child.directory))
    assert lineage.has_blocking_issues
    assert "sta" not in lineage.resolved_steps
    assert any(
        issue.code == "lineage_digest_mismatch" and issue.blocking for issue in lineage.issues
    )


def test_successful_post_route_lec_fails_closed_when_independent_golden_disappears(
    completed_source,
):
    project, source, _steps = completed_source
    workspace = load_workspace(source)
    golden = _step(workspace, "macro_placement").output.verilog
    late = _fork_with_goldens(project, workspace, golden)
    _check_lec_package(
        late,
        Path(_step(late, "post_route_lec").input.db),
        _step(workspace, "synthesis").output.verilog.read_bytes(),
    )
    independent = Path(_step(late, "post_route_lec").input.db)
    assert independent.parent == late.directory / "origin"
    assert independent != late.design.golden_verilog
    independent.unlink()

    late = load_workspace(late.directory)
    assert requires_post_route_lec(late)
    checklist = rebuild_home_checklist(late, persist=False)["checklist"]
    result_item = next(item for item in checklist if item["id"] == "artifact.post_route_lec.result")
    assert result_item["state"] == "failed"
    assert result_item["blocked"] is True
    package = EngineFlow(workspace=late).collect_signoff_package()
    assert not package.ok
    assert any(issue.label == "lec.result" and "stale" in issue.reason for issue in package.issues)


def test_legacy_bounded_workspace_with_retained_lec_dir_verifies_against_producer(
    completed_source, capsys
):
    project, source, _ = completed_source
    fixture = _make_signoff_workspace(project.parent)
    original = load_workspace(source)
    _copy_signoff_evidence(
        original,
        fixture,
        [row["name"] for row in original.flow.steps() if row["name"] != "synthesis"],
    )
    write_lec_result(_step(original, "post_route_lec"), proven=True)
    publish_response(source, StepDirectories.at(source).name("post_route_lec"))
    _rate_physical_gates(source)

    plan = _fork(project, "source", "rcx_b", "--from", "rcx", "--to", "harden", "--bounded")
    rcx_b = load_workspace(project / "rcx_b")
    _copy_signoff_evidence(rcx_b, fixture, plan["reset_steps"])
    _complete_and_resolve(rcx_b)
    _rate_physical_gates(rcx_b.directory)
    # Simulate a legacy bounded workspace that kept an unpruned LEC directory on disk.
    lec_dir_name = StepDirectories.at(source).name("post_route_lec")
    shutil.copytree(source / lec_dir_name, rcx_b.directory / lec_dir_name)

    lineage = resolve_signoff_lineage(rcx_b)
    assert not lineage.has_blocking_issues, lineage.issues
    owner = lineage.resolved_steps["post_route_lec"]
    assert (owner.workspace_id, owner.workspace_dir) == ("source", source)
    verdict = evaluate_post_route_lec(rcx_b.directory, workspace=rcx_b, lineage=lineage)
    assert verdict.status == "proven"
    _check_consumers(rcx_b.directory, capsys, "proven")


def test_bounded_fork_refuses_to_drop_missing_declared_golden(completed_source):
    project, _source, _ = completed_source
    _fork(project, "source", "emir_b", "--from", "emir", "--to", "harden", "--bounded")
    emir_b = load_workspace(project / "emir_b", read_only=True)
    assert emir_b.design.golden_verilog is not None
    emir_b.design.golden_verilog.unlink()

    failed = _invoke_fork(
        project, "emir_b", "harden_only", "--from", "harden", "--to", "harden", "--bounded"
    )
    assert failed.exit_code == 1
    assert json.loads(failed.stdout)[0]["error"] == "step_input_missing"
    assert not (project / "harden_only").exists()


def test_bounded_fork_freezes_relative_declared_golden_from_pruned_step(completed_source):
    project, source, _ = completed_source
    workspace = load_workspace(source)
    routing_verilog = _step(workspace, "routing").output.verilog
    relative_golden = routing_verilog.relative_to(source).as_posix()
    lec_row = next(row for row in workspace.flow.steps() if row["name"] == "post_route_lec")
    lec_row.setdefault("info", {})["golden_verilog"] = relative_golden
    assert save_ledger(workspace.flow)

    _fork(project, "source", "rcx_b", "--from", "rcx", "--to", "harden", "--bounded")
    rcx_b = load_workspace(project / "rcx_b", read_only=True)
    assert rcx_b.design.golden_verilog is not None
    assert rcx_b.design.golden_verilog.parent == rcx_b.directory / "origin"
    assert rcx_b.design.golden_verilog.read_bytes() == routing_verilog.read_bytes()

    _fork(project, "source", "lvs_b", "--from", "lvs", "--to", "harden", "--bounded")
    lvs_b = load_workspace(project / "lvs_b", read_only=True)
    lec_golden = Path(_step(lvs_b, "post_route_lec").input.golden_verilog)
    assert lec_golden.parent == lvs_b.directory / "origin"
    assert lec_golden.read_bytes() == routing_verilog.read_bytes()
