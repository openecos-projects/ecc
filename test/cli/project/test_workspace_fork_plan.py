"""Managed fork summaries and the on-disk boundary of a bounded workspace."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chipcompiler.cli.app import app
from chipcompiler.cli.inspection.env_probe import PASS, ProbeResult
from chipcompiler.data import POST_HARDEN_STEPS, load_workspace, save_parameter
from chipcompiler.data.flow.ledger import reset_step_record, save_ledger
from chipcompiler.data.handshake.readiness import missing_design_data
from chipcompiler.data.handshake.request import build_step_request
from chipcompiler.data.step import StepDirectories, unindexed_step_directory
from chipcompiler.data.workspace.provenance import bounded_origin
from chipcompiler.engine import EngineFlow
from chipcompiler.engine.flow.waiver import mark_step_skipped
from chipcompiler.engine.signoff.lineage import (
    find_lineage_dependents,
    resolve_signoff_lineage,
    resolve_step_dir,
)
from chipcompiler.engine.snapshot.store import create_engineering_snapshot
from chipcompiler.engine.step.chain import iter_workspace_steps
from chipcompiler.engine.workspace.derive_plan import read_derive_summary
from chipcompiler.engine.workspace.provenance import (
    read_upstream_provenance,
    upstream_provenance_path,
)
from chipcompiler.engine.workspace.reset import build_flow_for_workspace
from chipcompiler.rtl2gds import build_rtl2gds_flow
from chipcompiler.tools.ecc.artifact_resolvers import resolve_power_ploc
from chipcompiler.tools.ecc.lec_gates import post_route_lec_netlists
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from chipcompiler.tools.lec_result import write_step_result as write_lec_result
from chipcompiler.utility.log import close_workspace_logger
from test.cli.project import test_managed_workspace_fork_cli
from test.test_signoff_package import _make_signoff_workspace

completed_source = test_managed_workspace_fork_cli.completed_source


def _invoke_fork(project, source, target, *options):
    return CliRunner().invoke(
        app,
        ["workspace", "fork", source, target, "--project", str(project), "--json", *options],
        catch_exceptions=False,
    )


def _fork(project, source, target, *options):
    result = _invoke_fork(project, source, target, *options)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    return payload["plan"] if "--dry-run" in options else payload[0]


def _summary(record):
    return {key: record[key] for key in ("mode", "preserved_steps", "reset_steps")}


def _step(workspace, name):
    step = next(step for row, step in iter_workspace_steps(workspace) if row["name"] == name)
    assert step is not None
    return step


def _complete_and_resolve(workspace):
    for row in workspace.flow.steps():
        row["state"] = "Success"
    assert save_ledger(workspace.flow)
    lineage = resolve_signoff_lineage(load_workspace(workspace.directory))
    assert not lineage.has_blocking_issues, lineage.issues
    return lineage


def _check_lec_package(workspace, golden, synthesis):
    # Supply the standard signoff reports without replacing the fork's ledger or inputs.
    fixture = _make_signoff_workspace(workspace.directory.parent.parent)
    directories = StepDirectories.of(workspace)
    for name, directory in StepDirectories.at(fixture).by_step.items():
        if name != "synthesis" and (fixture / directory).is_dir():
            shutil.copytree(fixture / directory, directories.path(name), dirs_exist_ok=True)
    # Replace pre-run checklist snapshots with the fixture's current QoR evidence.
    for name in directories.scan_names():
        (workspace.directory / name / "checklist.json").unlink(missing_ok=True)
    shutil.copyfile(fixture / "config/sta_ecc.json", workspace.config["sta"])
    _complete_and_resolve(workspace)
    lec = _step(workspace, "post_route_lec")
    gate = lec.input.gate_verilog
    assert post_route_lec_netlists(workspace) == (golden, gate)
    assert lec.input.golden_verilog == golden
    proof = write_lec_result(lec, proven=True)
    assert proof["golden_sha256"] == hashlib.sha256(golden.read_bytes()).hexdigest()
    assert proof["gate_sha256"] == hashlib.sha256(gate.read_bytes()).hexdigest()
    checklist = rebuild_home_checklist(workspace)["checklist"]
    assert [i["state"] for i in checklist if i["id"] == "artifact.post_route_lec.result"] == [
        "pass"
    ]
    result = EngineFlow(workspace=workspace).collect_signoff_package()
    assert result.ok, result.missing_required
    summary = json.loads((Path(result.package_dir) / "summary.json").read_text())
    assert summary["lec"]["status"] == "proven"
    assert (Path(result.package_dir) / "synthesis/gcd.v.gz").read_bytes() == synthesis


def _check_filler_handoff(workspace, steps):
    target = workspace.directory
    filler = next(step.output for step in steps if step.name == "filler")
    synthesis = next(step.output.verilog for step in steps if step.name == "synthesis")
    netlist = target / "origin" / filler.verilog.name
    layout = target / "origin" / filler.def_.name
    golden = workspace.design.golden_verilog
    assert golden is not None and golden.parent == target / "origin" and golden != netlist
    assert (workspace.design.origin_verilog, workspace.design.origin_def) == (netlist, layout)
    assert netlist.read_bytes() == filler.verilog.read_bytes() != synthesis.read_bytes()
    assert layout.read_bytes() == filler.def_.read_bytes()
    assert golden.read_bytes() == synthesis.read_bytes()
    db = json.loads((target / "config/db_ecc.json").read_text())["INPUT"]
    assert (db["verilog_path"], db["def_path"]) == (str(netlist), str(layout))
    snapshot = json.loads((target / "home/engineering-snapshot.json").read_text())
    bindings = snapshot["workspaceBindings"]["inputs"]
    assert (bindings["netlist"], bindings["def"], bindings["goldenNetlist"]) == (
        str(netlist),
        str(layout),
        str(golden),
    )
    provenance = bounded_origin(read_upstream_provenance(target) or {})
    assert provenance is not None
    assert provenance["entry_inputs"] == {
        role: {
            "path": str(path.relative_to(target)),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "size_bytes": path.stat().st_size,
        }
        for role, path in {"verilog": netlist, "def": layout, "golden_verilog": golden}.items()
    }
    entry = _step(workspace, provenance["entry_step"])
    assert (entry.input.verilog, entry.input.def_) == (netlist, layout)
    assert entry.input.verilog.read_bytes() == filler.verilog.read_bytes()
    lineage = _complete_and_resolve(workspace)
    assert lineage.package_scope == "bounded_with_lineage"
    assert lineage.resolved_steps["filler"].workspace_id == "source"
    assert target.name in find_lineage_dependents(target.parent, "source")
    return provenance


def _preview_plan(result):
    return {
        "steps": result["preserved_steps"] + result["reset_steps"],
        "kept_steps": result["preserved_steps"],
        "rerun_steps": result["reset_steps"],
    }


def test_full_reset_summary_without_from(completed_source):
    project, _, steps = completed_source
    result = _fork(project, "source", "reset")
    assert _summary(result) == {
        "mode": "full_reset",
        "preserved_steps": [],
        "reset_steps": [step.name for step in steps],
    }
    assert read_derive_summary(load_workspace(project / "reset")) == _summary(result)


def test_continuation_retry_returns_committed_plan_after_source_changes(completed_source):
    project, source, steps = completed_source
    names = [step.name for step in steps]
    start = names.index("placement")
    options = ("--from", "placement", "--command-id", "branch-plan")
    result = _fork(project, "source", "branch", *options)
    expected = {
        "mode": "continuation",
        "preserved_steps": names[:start],
        "reset_steps": names[start:],
    }
    assert _summary(result) == expected
    commands = json.loads((project / "branch/home/workspace-commands.json").read_text())
    assert commands["commands"]["branch-plan"]["metadata"]["summary"] == expected
    workspace = load_workspace(source)
    workspace.flow.data["steps"] = workspace.flow.steps()[:start]
    assert save_ledger(workspace.flow)
    assert _fork(project, "source", "branch", *options) == result


@pytest.fixture
def preview_probes(completed_source, monkeypatch):
    project, source, _ = completed_source
    pdk = load_workspace(source).pdk.root
    result = CliRunner().invoke(
        app, ["project", "apply", "--project", str(project), "--set", f"pdk.root={pdk}"]
    )
    assert result.exit_code == 0, result.output
    probes = set()

    def probe(component):
        probes.add(component)
        return ProbeResult(component, PASS)

    monkeypatch.setattr("chipcompiler.cli.inspection.env_probe.static_probe", probe)
    return probes


@pytest.mark.parametrize("bounded", [False, True])
def test_preview_and_fork_agree_at_terminal_harden(completed_source, preview_probes, bounded):
    project, _, steps = completed_source
    names = [step.name for step in steps]
    start = names.index("placement")
    options = ["--from", "placement", "--to", "harden"]
    if bounded:
        options.append("--bounded")
    preview = _fork(project, "source", "trial", *options, "--dry-run")
    assert not (project / "trial").exists()
    result = _fork(project, "source", "trial", *options)
    assert _summary(result) == {
        "mode": "bounded" if bounded else "continuation",
        "preserved_steps": [] if bounded else names[:start],
        "reset_steps": names[start:],
    }
    assert preview == _preview_plan(result)


@pytest.fixture
def inherited_inputs(completed_source):
    _, source, steps = completed_source
    directories = StepDirectories.at(source)
    rcx = next(step for step in steps if step.name == "rcx")
    inputs = {
        "post_floorplan": [directories.path("post_floorplan") / "data/fp/pdn_generator/power.ploc"],
        "rcx": list(rcx.output.spef),
        "power_analysis": [directories.path("power_analysis") / "data/pw/power_reporter/power.tsv"],
    }
    assert len(inputs["rcx"]) > 1
    for paths in inputs.values():
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(path.name)
    return inputs


@pytest.mark.parametrize(
    ("start", "end", "providers"),
    [
        ("rcx", "harden", {"post_floorplan"}),
        ("sta", "sta", {"rcx"}),
        ("emir", "emir", {"post_floorplan", "rcx", "power_analysis"}),
        ("pre_floorplan", "macro_placement", set()),
    ],
)
def test_bounded_fork_keeps_only_required_upstream_inputs(
    completed_source, inherited_inputs, start, end, providers
):
    project, source, steps = completed_source
    directories = StepDirectories.at(source)
    names = [step.name for step in steps]
    selected = names[names.index(start) : names.index(end) + 1]
    options = ["--from", start, "--to", end]
    if end == "harden":
        options.append("--bounded")
    result = _fork(project, "source", "bounded", *options)
    assert _summary(result) == {"mode": "bounded", "preserved_steps": [], "reset_steps": selected}

    def check_target(target):
        assert list(StepDirectories.at(target).by_step) == selected
        assert {n for n in names if (target / directories.name(n)).exists()} == (
            set(selected) | providers
        )
        for provider in providers:
            for path in inherited_inputs[provider]:
                assert (target / path.relative_to(source)).samefile(path)

    bounded = project / "bounded"
    check_target(bounded)
    provenance = read_upstream_provenance(bounded)
    assert provenance is not None
    if "filler" in names[: names.index(start)]:
        assert provenance["inherited_steps"]["filler"]["outputs"]["verilog"]["sha256"]
    if start in {"rcx", "sta"}:
        retry = _fork(project, "bounded", "retry", "--from", start)
        assert _summary(retry) == {
            "mode": "full_reset",
            "preserved_steps": [],
            "reset_steps": selected,
        }
        check_target(project / "retry")


def test_bounded_analysis_uses_retained_or_verified_producer(completed_source, inherited_inputs):
    project, source, _ = completed_source
    old_spef = inherited_inputs["rcx"][0]
    power = inherited_inputs["power_analysis"][0]
    report = StepDirectories.at(source).path("sta") / "report/qor_summary.rpt"
    report.write_bytes(b"old STA")
    producer = project / "rcx_b"
    _fork(project, "source", "rcx_b", "--from", "rcx", "--to", "harden", "--bounded")
    for original in (old_spef, power, report):
        path = producer / original.relative_to(source)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"new " + original.read_bytes())
    rcx = load_workspace(producer)
    for name in ("rcx", "sta", "power_analysis"):
        step = _step(rcx, name)
        shutil.copyfile(step.input.verilog, step.output.verilog)
        shutil.copyfile(step.input.def_, step.output.def_)
    _complete_and_resolve(rcx)

    for start, target in (("sta", "sta_b"), ("emir", "emir_b2")):
        _fork(project, "rcx_b", target, "--from", start, "--to", "harden", "--bounded")
        child = load_workspace(project / target)
        lineage = _complete_and_resolve(child)
        dirs = StepDirectories.of(child)
        for name, original in (("rcx", old_spef), ("power_analysis", power)):
            if name in dirs.by_step:
                continue
            step = lineage.resolved_steps[name]
            assert step.workspace_dir == child.directory
            resolved = resolve_step_dir(
                child.directory, dirs, lineage, name, local_steps=set(dirs.by_step)
            )
            assert resolved == (dirs.path(name), "rcx_b", True)
            artifact = resolved[0] / original.relative_to(StepDirectories.at(source).path(name))
            assert artifact.samefile(producer / original.relative_to(source))
            assert artifact.read_bytes() == b"new " + original.read_bytes()

    assert find_lineage_dependents(project, "rcx_b") == ["emir_b2"]
    emir = load_workspace(project / "emir_b2")
    sta = resolve_signoff_lineage(emir).resolved_steps["sta"]
    assert (sta.workspace_id, sta.step_dir) == ("rcx_b", StepDirectories.at(producer).path("sta"))
    assert (sta.step_dir / "report/qor_summary.rpt").read_bytes() == b"new old STA"
    assert rcx.design.origin_def is not None
    rcx.design.origin_def.write_bytes(b"different layout")
    for code in ("lineage_digest_mismatch", "lineage_ancestor_missing"):
        if code == "lineage_ancestor_missing":
            close_workspace_logger(rcx.design.name, producer)
            shutil.rmtree(producer)
        lineage = resolve_signoff_lineage(emir)
        assert "sta" not in lineage.resolved_steps
        assert [issue.code for issue in lineage.issues if issue.blocking] == [code]
    assert not resolve_signoff_lineage(load_workspace(project / "sta_b")).has_blocking_issues


@pytest.fixture
def copied_dirs(monkeypatch):
    """Observe the staged tree before ledger preparation can delete copied files."""
    import chipcompiler.engine.workspace.derive as derive

    copied = set()
    copy_tree = derive.copy_workspace_tree

    def observe_copy(source, staging, **kwargs):
        copy_tree(source, staging, **kwargs)
        copied.clear()
        copied.update(path.name for path in staging.iterdir() if path.is_dir())

    monkeypatch.setattr(derive, "copy_workspace_tree", observe_copy)
    return copied


def test_fork_skips_legacy_inherited_directories(completed_source, copied_dirs):
    project, _, _steps = completed_source
    _fork(project, "source", "legacy", "--from", "sta", "--to", "sta")
    legacy = project / "legacy"
    provenance = read_upstream_provenance(legacy)
    assert provenance is not None
    zombie = provenance["inherited_steps"]["routing"]["directory"]
    (legacy / zombie / "output").mkdir(parents=True)
    artifact = legacy / zombie / "output/layout"
    artifact.write_text("old layout")
    _fork(project, "legacy", "clean")
    assert zombie not in copied_dirs
    assert artifact.is_file()
    assert not (project / "clean" / zombie).exists()


def test_continuation_retains_inputs_for_preserved_emir(completed_source, inherited_inputs):
    project, source, steps = completed_source
    _fork(project, "source", "emir_b", "--from", "emir", "--to", "harden", "--bounded")
    prior = read_upstream_provenance(project / "emir_b")
    assert prior is not None
    result = _fork(project, "emir_b", "continued", "--from", "harden")
    assert result["mode"] == "continuation"
    assert "emir" in result["preserved_steps"]
    workspace = load_workspace(project / "continued")
    directories = StepDirectories.of(workspace)
    for provider, paths in inherited_inputs.items():
        assert directories.path(provider).is_dir()
        for path in paths:
            assert (workspace.directory / path.relative_to(source)).samefile(path)
    emir = _step(workspace, "emir")
    request = build_step_request(
        workspace.directory, workspace.flow.steps(), emir, attempt_id="retry", layout_image=False
    )
    assert missing_design_data(request, emir, declared_spef=None) == frozenset()
    assert resolve_power_ploc(directories.path("post_floorplan")).is_file()

    assert _check_filler_handoff(workspace, steps) == prior
    assert _step(workspace, "harden").input.verilog == workspace.design.origin_verilog

    result = _fork(
        project, "emir_b", "harden_only", "--from", "harden", "--to", "harden", "--bounded"
    )
    assert result["mode"] == "bounded"
    handoff = _check_filler_handoff(load_workspace(project / "harden_only"), steps)
    assert handoff["inherited_steps"]["emir"]["source_workspace_id"] == "emir_b"
    assert handoff == {
        **prior,
        "entry_step": "harden",
        "entry_inputs": handoff["entry_inputs"],
        "inherited_steps": {**prior["inherited_steps"], "emir": handoff["inherited_steps"]["emir"]},
    }
    for provider in ("post_floorplan", "power_analysis"):
        assert not (project / "harden_only" / directories.name(provider)).exists()


@pytest.mark.parametrize("parent", ["source", "continued"])
def test_full_reset_of_bounded_range_keeps_verified_ancestor(completed_source, copied_dirs, parent):
    project, _, steps = completed_source
    if parent == "continued":
        _fork(project, "source", parent, "--from", "rcx")
    _fork(project, parent, "rcx_b", "--from", "rcx", "--to", "harden", "--bounded")
    # The configured pair must win even when other candidates sort first.
    for suffix in (".v.gz", ".def.gz"):
        (project / "rcx_b/origin" / f"aaa_other{suffix}").write_bytes(b"not the entry")
    result = _fork(project, "rcx_b", "rcx_retry", "--from", "rcx")
    assert result["mode"] == "full_reset"
    retry = project / "rcx_retry"
    prior = _check_filler_handoff(load_workspace(retry), steps)
    assert prior == read_upstream_provenance(project / "rcx_b")

    pdn = StepDirectories.at(retry).path("post_floorplan")
    assert pdn.is_dir()
    result = _fork(project, "rcx_retry", "rcx_only", "--from", "rcx", "--to", "rcx")
    assert result["mode"] == "bounded"
    assert _check_filler_handoff(load_workspace(project / "rcx_only"), steps) == {
        **prior,
        "end_step": "rcx",
    }
    assert pdn.name not in copied_dirs
    assert not (project / "rcx_only" / pdn.name).exists()


def test_prune_only_known_unrecorded_dirs_without_provenance(completed_source, copied_dirs):
    project, _, _ = completed_source
    _fork(project, "source", "legacy", "--from", "rcx", "--to", "harden", "--bounded")
    legacy = project / "legacy"
    upstream_provenance_path(legacy).unlink()
    pdn = StepDirectories.at(legacy).path("post_floorplan")
    assert pdn.is_dir()
    unnumbered = legacy / unindexed_step_directory(pdn.name)
    unnumbered.mkdir()
    notes = legacy / "01_notes"
    notes.mkdir()
    (notes / "memo").write_text("user data")
    _fork(project, "legacy", "rcx_only", "--from", "rcx", "--to", "rcx")
    assert copied_dirs.isdisjoint({pdn.name, unnumbered.name})
    assert pdn.is_dir() and unnumbered.is_dir()
    for root in (legacy, project / "rcx_only"):
        assert (root / "01_notes/memo").read_text() == "user data"


def test_second_bounded_fork_keeps_synthesis_as_lec_golden(completed_source):
    project, _, steps = completed_source
    synthesis = next(s for s in steps if s.name == "synthesis").output.verilog.read_bytes()
    _fork(project, "source", "early", "--from", "pre_floorplan", "--to", "harden", "--bounded")
    early = load_workspace(project / "early")
    assert early.design.golden_verilog is None
    assert early.design.origin_verilog is not None
    assert early.design.origin_verilog.read_bytes() == synthesis
    post_floorplan = next(s for s in steps if s.name == "post_floorplan").output
    for row, step in iter_workspace_steps(early):
        row["state"] = "Success"
        if row["name"] == "post_floorplan":
            assert step is not None
            step.output.verilog.write_bytes(post_floorplan.verilog.read_bytes())
            step.output.def_.write_bytes(post_floorplan.def_.read_bytes())
            break
    assert save_ledger(early.flow)
    continued = _fork(project, "early", "early_cont", "--from", "placement")
    assert continued["mode"] == "continuation"
    proof = read_upstream_provenance(project / "early_cont")
    assert proof and bounded_origin(proof) == read_upstream_provenance(early.directory)
    early_cont = load_workspace(project / "early_cont")
    _check_lec_package(early_cont, early_cont.directory / "origin/gcd_synthesis.v.gz", synthesis)
    assert resolve_signoff_lineage(early_cont).package_scope == "bounded_with_lineage"
    _fork(project, "early", "late", "--from", "placement", "--to", "harden", "--bounded")
    late = load_workspace(project / "late")
    assert late.design.origin_verilog is not None
    assert (
        late.design.origin_verilog.read_bytes() == post_floorplan.verilog.read_bytes() != synthesis
    )
    golden = Path(_step(late, "post_route_lec").input.db)
    assert golden.parent == late.directory / "origin"
    assert golden.read_bytes() == synthesis
    lineage = _complete_and_resolve(late)
    assert lineage.package_scope == "bounded_with_lineage"
    assert [(hop["workspace_id"], hop["verified"]) for hop in lineage.lineage_chain] == [
        ("early", "sha256"),
        ("source", "sha256"),
    ]


def test_synthesis_range_and_reset_have_no_upstream_handoff(completed_source):
    project, _, _ = completed_source
    result = _fork(project, "source", "syn_cts", "--from", "synthesis", "--to", "cts")
    assert result["mode"] == "bounded"
    retry = _fork(project, "syn_cts", "syn_cts_retry")
    assert retry["mode"] == "full_reset"
    for name in ("syn_cts", "syn_cts_retry"):
        target = project / name
        assert not upstream_provenance_path(target).exists()
        lineage = _complete_and_resolve(load_workspace(target))
        assert lineage.package_scope == "full_rtl2gds"
        assert not lineage.lineage_chain and not lineage.issues


@pytest.mark.parametrize("golden_step", ["synthesis", "post_floorplan"])
def test_bounded_fork_rebinds_step_local_lec_golden(completed_source, golden_step):
    project, source, steps = completed_source
    golden = next(step.output.verilog for step in steps if step.name == golden_step)
    workspace = load_workspace(source)
    lec = next(row for row in workspace.flow.steps() if row["name"] == "post_route_lec")
    lec.setdefault("info", {})["golden_verilog"] = str(golden)
    assert save_ledger(workspace.flow)
    _fork(project, "source", "late", "--from", "placement", "--to", "harden", "--bounded")
    late = load_workspace(project / "late")
    assert not (late.directory / "01_synthesis_yosys").exists()
    reference = Path(_step(late, "post_route_lec").input.db)
    assert reference.parent == late.directory / "origin"
    assert reference.read_bytes() == golden.read_bytes()
    if golden_step == "post_floorplan":
        assert reference == late.design.origin_verilog
        assert all("golden_verilog" not in row.get("info", {}) for row in late.flow.steps())
    else:
        assert reference == late.design.golden_verilog != late.design.origin_verilog


def _fork_with_goldens(project, workspace, custom):
    rows = {row["name"]: row for row in workspace.flow.steps()}
    synthesis = _step(workspace, "synthesis").output.verilog
    for name, path in (("placement", synthesis), ("post_route_lec", custom)):
        rows[name].setdefault("info", {})["golden_verilog"] = str(path)
    assert save_ledger(workspace.flow)
    _fork(project, "source", "late", "--from", "placement", "--to", "harden", "--bounded")
    return load_workspace(project / "late")


@pytest.mark.parametrize("override", ["macro_placement", "post_floorplan"])
def test_multi_golden_reload_after_db_update_and_refork(completed_source, override):
    project, source, steps = completed_source
    workspace = load_workspace(source)
    workspace.parameters.data["design"] = workspace.design.name = "ysyx210340"
    assert save_parameter(workspace.parameters)
    for step in steps:
        for path in (step.output.verilog, step.output.def_):
            if path and path.is_file():
                path.rename(path.with_name(path.name.replace("gcd_", "ysyx210340_")))
    create_engineering_snapshot(workspace, workspace_id="source")
    custom = _step(workspace, override).output.verilog
    late = _fork_with_goldens(project, workspace, custom)
    db_path = late.config["db"]
    db = json.loads(db_path.read_text())
    db["INPUT"]["verilog_path"] = str(_step(late, "routing").output.verilog)
    db_path.write_text(json.dumps(db))
    _fork(project, "late", "reset")
    for root in (late.directory, project / "reset"):
        loaded = load_workspace(root)
        entry = root / "origin/ysyx210340_post_floorplan.v.gz"
        assert loaded.design.origin_verilog == entry
        assert entry.read_bytes() == _step(workspace, "post_floorplan").output.verilog.read_bytes()
        golden = loaded.design.golden_verilog
        assert golden is not None
        assert golden.read_bytes() == _step(workspace, "synthesis").output.verilog.read_bytes()
        reference = Path(_step(loaded, "post_route_lec").input.db)
        assert post_route_lec_netlists(loaded)[0] == reference
        assert reference.read_bytes() == custom.read_bytes()
        if override == "post_floorplan":
            assert reference == entry
            assert list(entry.parent.glob("*post_floorplan.v.gz")) == [entry]
        snapshot = json.loads((root / "home/engineering-snapshot.json").read_text())
        assert snapshot["workspaceBindings"]["inputs"]["netlist"] == str(entry)
    reset_db = json.loads((project / "reset/config/db_ecc.json").read_text())
    assert reset_db["INPUT"]["verilog_path"] == str(
        project / "reset/origin/ysyx210340_post_floorplan.v.gz"
    )


def test_distinct_lec_override_survives_pruning_and_origin_replacement(completed_source):
    project, source, steps = completed_source
    outputs = {step.name: step.output for step in steps}
    custom = outputs["macro_placement"].verilog
    late = _fork_with_goldens(project, load_workspace(source), custom)
    placement = _step(late, "placement").output
    placement.verilog.write_bytes(outputs["placement"].verilog.read_bytes())
    placement.def_.write_bytes(outputs["placement"].def_.read_bytes())
    late.flow.steps()[0]["state"] = "Success"
    assert save_ledger(late.flow)
    start = late.flow.steps()[1]["name"]
    _fork(project, "late", "later", "--from", start, "--to", "harden", "--bounded")
    _check_lec_package(
        late,
        Path(_step(late, "post_route_lec").input.db),
        outputs["synthesis"].verilog.read_bytes(),
    )
    for target in (late, load_workspace(project / "later")):
        reference = Path(_step(target, "post_route_lec").input.db)
        assert reference.parent == target.directory / "origin"
        assert reference.read_bytes() == custom.read_bytes()
        assert target.design.golden_verilog is not None
        assert (
            target.design.golden_verilog.read_bytes() == outputs["synthesis"].verilog.read_bytes()
        )


@pytest.mark.parametrize("golden_step", ["post_floorplan", "macro_placement"])
def test_bounded_fork_only_freezes_distinct_explicit_golden(completed_source, golden_step):
    project, source, steps = completed_source
    golden = next(step for step in steps if step.name == golden_step).output.verilog
    workspace = load_workspace(source)
    entry = next(row for row in workspace.flow.steps() if row["name"] == "placement")
    entry.setdefault("info", {})["golden_verilog"] = str(golden)
    assert save_ledger(workspace.flow)
    _fork(project, "source", "late", "--from", "placement", "--to", "harden", "--bounded")
    late = load_workspace(project / "late")
    if golden_step == "post_floorplan":
        assert late.design.golden_verilog is None
        assert "golden_verilog" not in late.flow.steps()[0].get("info", {})
    reference = Path(_step(late, "post_route_lec").input.db)
    assert reference.parent == late.directory / "origin"
    assert reference.read_bytes() == golden.read_bytes()


@pytest.mark.parametrize("post_harden_only", [False, True])
def test_post_harden_requires_gds_from_within_the_ledger(
    completed_source, preview_probes, post_harden_only
):
    project, source, steps = completed_source
    workspace = load_workspace(source)
    workspace.parameters.data["_flow"]["klayout_signoff"] = True
    assert save_parameter(workspace.parameters)
    flow = build_flow_for_workspace(workspace)
    for name, tool, state in build_rtl2gds_flow(klayout_signoff=True):
        if name in POST_HARDEN_STEPS:
            flow.add_step(name, tool, state)
    gds = next(step for step in steps if step.name == "harden").output.gds
    gds.write_bytes(b"layout")
    if post_harden_only:
        workspace.flow.data["steps"] = [
            row for row in workspace.flow.steps() if row["name"] in POST_HARDEN_STEPS
        ]
        assert workspace.flow.steps()[0]["name"] == "chip_finish"
        assert save_ledger(workspace.flow)
    create_engineering_snapshot(workspace, workspace_id="source")
    invalid = ("--from", "chip_finish", "--to", "chip_finish")
    preview = _invoke_fork(project, "source", "invalid", *invalid, "--dry-run")
    actual = _invoke_fork(project, "source", "invalid", *invalid)
    assert preview.exit_code == actual.exit_code == 1
    assert json.loads(preview.stdout)["diagnostics"][0]["code"] == "invalid_flow_range"
    assert json.loads(actual.stdout)[0]["error"] == "invalid_flow_range"
    assert not (project / "invalid").exists()
    if post_harden_only:
        return

    for target, options in (
        ("continuation", ("--from", "chip_finish")),
        ("bounded", ("--from", "harden", "--to", "chip_finish")),
    ):
        plan = _fork(project, "source", target, *options, "--dry-run")
        result = _fork(project, "source", target, *options)
        assert result["mode"] == target
        assert plan == _preview_plan(result)
        finish = _step(load_workspace(project / target), "chip_finish")
        assert finish.input.gds == project / target / gds.relative_to(source)
        if target == "continuation":
            assert finish.input.gds.read_bytes() == b"layout"


@pytest.mark.parametrize(
    ("start", "expected_state"), [("placement", "Unstart"), ("harden", "Skipped")]
)
def test_preview_includes_skipped_rows_but_only_probes_them_on_reset(
    completed_source, preview_probes, start, expected_state
):
    project, source, _ = completed_source
    workspace = load_workspace(source)
    lec = next(row for row in workspace.flow.steps() if row["name"] == "post_route_lec")
    reset_step_record(lec)
    mark_step_skipped(workspace, "post_route_lec", "waived on source")
    preview = _fork(project, "source", "trial", "--from", start, "--dry-run")
    result = _fork(project, "source", "trial", "--from", start)
    assert preview == _preview_plan(result)
    reset = expected_state == "Unstart"
    assert "post_route_lec" in preview["rerun_steps" if reset else "kept_steps"]
    assert ("kepler-formal" in preview_probes) == reset
    rows = load_workspace(project / "trial").flow.steps()
    assert next(r["state"] for r in rows if r["name"] == "post_route_lec") == expected_state
