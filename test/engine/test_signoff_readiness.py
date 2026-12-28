"""Readiness must follow the producer's live outputs, not saved checklist verdicts."""

import json
import os
import shutil
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from chipcompiler.cli import main as cli_main
from chipcompiler.data import StateEnum, WorkspaceStep, load_workspace
from chipcompiler.data.handshake import load_response, write_response
from chipcompiler.data.types import AnalysisData
from chipcompiler.engine.signoff import SignoffPackageCollector, SignoffPackageOptions
from chipcompiler.engine.signoff.export import (
    SignoffExportError,
    export_signoff_package_archive,
    inspect_signoff_package,
)
from chipcompiler.engine.signoff.lineage import resolve_signoff_lineage
from chipcompiler.engine.signoff.models import WorkspaceFreshness
from chipcompiler.engine.signoff.readiness import (
    check_harden_timing_models,
    evaluate_workspace_freshness,
)
from chipcompiler.project.import_journal import IMPORT_JOURNAL_FILENAME
from chipcompiler.tools.ecc.post_harden_checklist import post_harden_step_checklist_items
from chipcompiler.tools.ecc.signoff_checklist import rebuild_home_checklist
from chipcompiler.utility import json_read
from test.engine.test_signoff_lineage import (
    _check_cli,
    _child_workspace,
    _init_project_with_parent,
    _make_bounded_late_stage_child,
    _rate_physical_gates,
)
from test.engine.test_signoff_timing_models import _timing_models
from test.flow_fixture import publish_response
from test.test_signoff_package import _add_dummy_fill, _write, _write_json


@pytest.fixture
def root(tmp_path: Path) -> Path:
    _, parent = _init_project_with_parent(tmp_path)
    _rate_physical_gates(parent)
    return parent


def _collect(root, *, archive=False):
    return SignoffPackageCollector(load_workspace(root, read_only=True)).collect(
        SignoffPackageOptions(archive=archive, materialize=archive)
    )


def test_dummy_fill_metadata_cannot_redirect_final_gds(root, capsys):
    filled = _add_dummy_fill(root, StateEnum.Success)
    filled.write_bytes(b"filled")
    (root / "filler_ecc/output/gcd_filler.gds").write_bytes(b"data")
    _write_json(
        filled.parent.parent / "feature/dummy_fill.step.json",
        {"output_gds": "../filler_ecc/output/gcd_filler.gds"},
    )

    rc, gates = _check_cli(root, capsys)
    assert (
        rc,
        gates["final_gds_available"]["reason"],
        gates["final_gds_available"]["source_step"],
    ) == (6, "final_gds_metadata_invalid", "dummy_fill")
    assert inspect_signoff_package(load_workspace(root, read_only=True))["status"] == "blocked"
    result = SignoffPackageCollector(load_workspace(root, read_only=True)).collect(
        SignoffPackageOptions(archive=False)
    )
    assert not result.ok
    items = post_harden_step_checklist_items(
        load_workspace(root, read_only=True),
        WorkspaceStep(name="dummy_fill", directory=filled.parent.parent),
    )
    assert items[0]["blocked"] is True


def test_dummy_fill_metadata_supports_custom_output(root, capsys):
    filled = _add_dummy_fill(root, StateEnum.Success)
    filled.unlink()
    custom = filled.parent / "custom_filled.gds"
    custom.write_bytes(b"custom-filled")
    _write_json(
        filled.parent.parent / "feature/dummy_fill.step.json",
        {"output_gds": "output/custom_filled.gds"},
    )

    rc, gates = _check_cli(root, capsys)
    assert (
        rc,
        gates["final_gds_available"]["source_step"],
        gates["final_gds_available"]["reason"],
    ) == (0, "dummy_fill", "artifact_available")
    result = SignoffPackageCollector(load_workspace(root, read_only=True)).collect(
        SignoffPackageOptions(archive=False)
    )
    assert result.ok
    assert (Path(result.package_dir) / "final/design/gcd.gds").read_bytes() == b"custom-filled"


@pytest.mark.parametrize(
    ("state", "source", "reason"),
    [
        (StateEnum.Skipped, "filler", "artifact_available"),
        (StateEnum.Success, "dummy_fill", "artifact_available"),
        (StateEnum.Incomplete, "dummy_fill", "final_gds_dummy_fill_incomplete"),
        (StateEnum.Unstart, "dummy_fill", "final_gds_dummy_fill_incomplete"),
    ],
)
def test_gds_producer(root, capsys, state, source, reason):
    _add_dummy_fill(root, state)
    rc, gates = _check_cli(root, capsys)
    gds = gates["final_gds_available"]
    assert (gds["source_step"], gds["reason"]) == (source, reason)
    result = _collect(root)
    if reason == "artifact_available":
        assert rc == 0 and result.ok
        assert gds["bytes"] > 0 and gds["sha256"]
        assert [f["source"] for f in result.copied if f["role"] == "final.design.gds"] == [
            gds["source"]
        ]
    else:
        assert rc == 6 and not result.ok
        assert any(
            i.kind == "resource" and i.required and i.reason == reason for i in result.issues
        )


@pytest.mark.parametrize("source", ["filler", "dummy_fill"])
def test_selected_gds_missing_or_empty(root, capsys, source):
    if source == "filler":
        (root / "filler_ecc/output/gcd_filler.gds").unlink()
    else:
        _add_dummy_fill(root, StateEnum.Success).write_bytes(b"")
    rc, gates = _check_cli(root, capsys)
    assert (rc, gates["final_gds_available"]["reason"]) == (6, "final_gds_missing")
    assert not _collect(root).ok


def test_bounded_gds_uses_producer_root_or_unknown(root, capsys):
    child = _make_bounded_late_stage_child(root.parent, root)
    rc, gates = _check_cli(child, capsys)
    gds = gates["final_gds_available"]
    assert (rc, gds["source"], gds["bytes"]) == (0, "ws_parent/filler_ecc/output/gcd_filler.gds", 4)
    shutil.rmtree(root)
    rc, gates = _check_cli(child, capsys)
    assert (rc, gates["final_gds_available"]["reason"]) == (7, "final_gds_unavailable")
    assert not _collect(child).ok


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("failure", ["metrics", "closure"])
def test_live_gate_replaces_saved_pass(root, capsys, inherited, failure):
    drc = root / "drc_ecc"
    cached = next(
        i
        for i in json_read(root / "home/checklist.json")["checklist"]
        if i["id"] == "quality.drc.clean"
    )
    assert cached["state"] == "pass"
    _write_json(
        drc / "checklist.json",
        {"schema_version": 3, "kind": "signoff_checklist", "checklist": [cached]},
    )
    target = _make_bounded_late_stage_child(root.parent, root) if inherited else root
    path = drc / "analysis" / ("qor_metrics.json" if failure == "metrics" else "qor_summary.json")
    data = json_read(path)
    if failure == "metrics":
        data["metrics"][0]["value"] = 7
        reason = "drc_violations"
    else:
        data["gates"][0]["state"] = "failed"
        reason = "drc_closure_failed"
    _write_json(path, data)
    rc, gates = _check_cli(target, capsys)
    assert (rc, gates["drc_clean"]["reason"]) == (6, reason)
    result = _collect(target)
    assert not result.ok
    (live,) = [i for i in result.checklist["checklist"] if i["id"] == cached["id"]]
    assert live["blocked"]
    if inherited:
        assert live["source"]["workspace_id"] == root.name and live["source"]["inherited"]


@pytest.mark.parametrize(
    ("mode", "update", "verdict"),
    [
        ("setup", {"wns": -0.1}, "fail"),
        ("hold", {"nvp": 2}, "fail"),
        ("hold", {"nvp": None}, "unknown"),
    ],
)
def test_corner_beats_clean_aggregate(root, capsys, mode, update, verdict):
    path = root / "sta_ecc/feature/MAX_125/RCworst/qor_summary.json"
    data = json_read(path)
    data["summary"][mode].update(update)
    _write_json(path, data)
    rc, gates = _check_cli(root, capsys)
    assert (rc, gates[f"sta_{mode}_clean"]["status"]) == (6 if verdict == "fail" else 7, verdict)
    assert _collect(root).missing_required == [f"quality.sta.{mode}_closed"]


def test_summary_only_and_metrics_only_agree_across_consumers(root, capsys):
    (root / "drc_ecc/analysis/qor_metrics.json").unlink()
    (root / "lvs_ecc/analysis/qor_summary.json").unlink()
    rc, gates = _check_cli(root, capsys)
    assert (rc, gates["drc_clean"]["status"], gates["lvs_clean"]["status"]) == (0, "pass", "pass")
    assert _collect(root).ok


def test_fresh_rcx_and_advisory_drv_replace_cached_quality_items(root):
    saved = json_read(root / "home/checklist.json")["checklist"]
    for step, gate in [("rcx", "qor.rcx.spef_parse_health"), ("sta", "qor.sta.drv_clean")]:
        directory = root / f"{step}_ecc"
        _write_json(
            directory / "checklist.json",
            {
                "schema_version": 3,
                "kind": "signoff_checklist",
                "checklist": [item for item in saved if item["step"] == step],
            },
        )
        path = directory / "analysis/qor_summary.json"
        summary = json_read(path)
        next(g for g in summary["gates"] if g["id"] == gate)["state"] = "failed"
        _write_json(path, summary)
    result = _collect(root)
    assert result.missing_required == ["quality.rcx.spef_parse_health"]
    drv = next(i for i in result.checklist["checklist"] if i["id"] == "quality.sta.drv_clean")
    assert (drv["policy"], drv["state"], drv["blocked"]) == ("warn", "failed", False)


def test_missing_corner_cannot_verify_zero(root, capsys):
    (root / "sta_ecc/feature/MAX_125/RCworst/qor_summary.json").unlink()
    rc, gates = _check_cli(root, capsys)
    assert rc == 7
    for mode in ("setup", "hold"):
        assert gates[f"sta_{mode}_clean"]["reason"] == "sta_corner_incomplete"


def _stale_sta(root):
    link = publish_response(root, "rcx_ecc")
    publish_response(root, "sta_ecc")
    sta = root / "sta_ecc"
    response = load_response(sta)
    assert response is not None
    write_response(sta, replace(response, upstream={AnalysisData.PARASITICS: link}))
    (root / "rcx_ecc/rsp.json").unlink()


def test_legacy_freshness_uses_base_names_and_skips_unsafe_directories(tmp_path):
    _stale_sta(tmp_path)
    steps = [{"name": "rcx"}, {"name": "drc", "directory": "../drc_ecc"}, {"name": "sta"}]
    assert evaluate_workspace_freshness(tmp_path, steps) == WorkspaceFreshness(("sta",), "rcx")
    steps[-1]["directory"] = "../sta_ecc"
    assert evaluate_workspace_freshness(tmp_path, steps) == WorkspaceFreshness((), None)


def test_stale_target_follows_transitive_links_to_indexed_producer(tmp_path):
    names = ["rcx", "sta", "harden"]
    steps = [{"name": name, "directory": f"0{i}_{name}_ecc"} for i, name in enumerate(names, 1)]
    upstream = None
    for step in steps:
        directory = tmp_path / step["directory"]
        link = publish_response(tmp_path, directory.name)
        response = load_response(directory)
        assert response is not None
        write_response(directory, replace(response, design_source=upstream))
        upstream = link
    (tmp_path / "01_rcx_ecc/rsp.json").unlink()
    assert evaluate_workspace_freshness(
        tmp_path, steps, target_steps={"harden"}
    ) == WorkspaceFreshness(("harden",), "rcx")


def _snapshot(project):
    return {
        p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in project.rglob("*")
    }


def test_missing_upstream_blocks_all_consumers_and_inspect_never_writes(root, capsys):
    _stale_sta(root)
    (root / "home/checklist.json").unlink()
    rc, gates = _check_cli(root, capsys)
    flow = gates["flow_complete"]
    assert (rc, flow["reason"], flow["stale"], flow["failed_items"], flow["rerun_cmd"]) == (
        6,
        "flow_stale",
        True,
        ["sta"],
        "ecc run --from rcx",
    )
    workspace = load_workspace(root, read_only=True)
    before = _snapshot(root.parent)
    review = inspect_signoff_package(workspace)
    assert review["status"] == "blocked"
    assert any(
        "ecc run --from rcx" in d["reason"] for risk in review["risks"] for d in risk["details"]
    )
    args = ["signoff", "inspect", "--project", str(root.parent), "--workspace", root.name, "--json"]
    assert cli_main.run(args) == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == "blocked"
    assert _snapshot(root.parent) == before
    with pytest.raises(SignoffExportError, match="freshness.upstream_stale"):
        export_signoff_package_archive(workspace, str(root.parent / "blocked.tar.gz"))


def test_inspect_does_not_recover_pending_import(root):
    journal = root.parent / IMPORT_JOURNAL_FILENAME
    _write_json(journal, {"version": 1, "entries": [], "created_dirs": []})
    before = _snapshot(root.parent)
    cli_main.run(["signoff", "inspect", "--project", str(root.parent), "--json"])
    assert _snapshot(root.parent) == before


def test_inspect_without_saved_home_checklist(root):
    (root / "home/checklist.json").unlink()
    result = _collect(root)
    assert result.ok and not any(i.label == "status.checklist" for i in result.issues)
    assert not (root / "home/checklist.json").exists()


def test_ancestor_freshness_and_sta_use_only_resolved_producers(root):
    child = _make_bounded_late_stage_child(root.parent, root)
    workspace = _child_workspace(child)
    _stale_sta(root)
    assert not evaluate_workspace_freshness(
        child, workspace.flow.steps(), lineage=resolve_signoff_lineage(workspace)
    ).stale_steps
    flow = json_read(child / "home/flow.json")
    flow["steps"] = [s for s in flow["steps"] if s["name"] == "harden"]
    _write_json(child / "home/flow.json", flow)
    _write_json(child / "config/sta_ecc.json", {})
    (root / "sta_ecc/feature/MAX_125/RCworst/qor_summary.json").unlink()
    items = {
        item["id"]: item
        for item in rebuild_home_checklist(_child_workspace(child), persist=False)["checklist"]
    }
    assert items["freshness.upstream_stale"]["source"]["rerun_cmd"] == "ecc run --from rcx"
    assert items["quality.sta.setup_closed"]["blocked"]
    assert items["quality.sta.setup_closed"]["source"]["workspace_id"] == root.name


@pytest.fixture
def catalog(root):
    catalog = root / "harden_ecc/output/timing_models"
    for name, content in _timing_models().items():
        _write(catalog / name, content)
    _rate_physical_gates(root)
    return catalog


def test_harden_archive_contains_declared_timing_models(root, catalog):
    result = _collect(root, archive=True)
    assert result.ok
    assert result.archive_path and Path(result.archive_path).is_file()
    models = json_read(catalog / "manifest.json")["models"]
    expected = {model[key] for model in models for key in ("path", "min_path")}
    prefix = f"{Path(result.package_dir).name}/harden/timing_models"
    with tarfile.open(result.archive_path, "r:gz") as archive:
        for name in expected | {"manifest.json"}:
            assert archive.getmember(f"{prefix}/{name}").isfile()


@pytest.mark.parametrize(
    "damage",
    [
        "typ",
        "min",
        "empty",
        "manifest",
        "directory",
        "coverage",
        "absolute",
        "parent",
        "schema",
        "cross_scenario_alias",
        "late_early_alias",
        "symlink_dir",
        "manifest_alias",
        "missing_parent",
        "hardlink_min",
    ],
)
def test_broken_harden_catalog_blocks_gates_and_package(root, catalog, capsys, damage):
    manifest = catalog / "manifest.json"
    worst_dir = catalog / "MAX_125/RCworst"
    if damage == "directory":
        shutil.rmtree(catalog)
    elif damage == "manifest":
        manifest.unlink()
    elif damage == "typ":
        (catalog / "TYP_25/TYPICAL/gcd.lib").unlink()
    elif damage == "min":
        (worst_dir / "gcd_min.lib").unlink()
    elif damage == "empty":
        (worst_dir / "gcd.lib").write_bytes(b"")
    elif damage == "symlink_dir":
        shutil.rmtree(worst_dir)
        worst_dir.symlink_to("../TYP_25/TYPICAL", target_is_directory=True)
    elif damage == "hardlink_min":
        (worst_dir / "gcd_min.lib").unlink()
        os.link(worst_dir / "gcd.lib", worst_dir / "gcd_min.lib")
    else:
        data = json_read(manifest)
        if damage == "coverage":
            data["models"].pop()
        elif damage == "manifest_alias":
            (catalog / "alias").symlink_to("MAX_125/RCworst", target_is_directory=True)
            data["models"][1]["min_path"] = "alias/gcd_min.lib"
        elif damage == "missing_parent":
            data["models"][1]["path"] = "missing/../MAX_125/RCworst/gcd.lib"
        elif damage == "schema":
            data["schema_version"] = 1
        elif damage in {"cross_scenario_alias", "late_early_alias"}:
            typical, worst = data["models"]
            (catalog / worst["min_path"]).unlink()
            worst["min_path"] = (
                typical["min_path"] if damage == "cross_scenario_alias" else worst["path"]
            )
        else:
            data["models"][0]["path"] = (
                str(catalog.parent / "gcd_harden.lib")
                if damage == "absolute"
                else "../gcd_harden.lib"
            )
        _write_json(manifest, data)
    for profile in ("physical_signoff", "rtl2gds"):
        rc, gates = _check_cli(root, capsys, profile)
        assert (rc, gates["flow_complete"]["reason"]) == (6, "timing_models_incomplete")
    result = _collect(root)
    assert not result.ok
    assert any(
        i.label == "Harden timing models" and i.required and i.kind == "resource"
        for i in result.issues
    )
    if damage in {"symlink_dir", "manifest_alias", "missing_parent"}:
        archive = _collect(root, archive=True)
        assert not archive.ok and archive.archive_path is None


@pytest.mark.parametrize(
    ("stem", "expected"), [("chip_top", "complete"), ("soc", "timing_models_incomplete")]
)
def test_harden_timing_models_use_top_module_not_design(tmp_path, stem, expected):
    for name, content in _timing_models(stem).items():
        _write(tmp_path / "output/timing_models" / name, content)
    assert check_harden_timing_models(tmp_path, design="soc", top_module="chip_top") == expected


def test_legacy_harden_only_requires_nonempty_default(root):
    harden = root / "harden_ecc"
    assert check_harden_timing_models(harden, design="gcd") == "legacy_default_only"
    assert _collect(root).ok
    (harden / "output/gcd_harden.lib").write_bytes(b"")
    assert check_harden_timing_models(harden, design="gcd") == "timing_models_incomplete"


def test_clean_bounded_fork_with_locally_retained_rcx_is_not_stale(tmp_path, capsys):
    from chipcompiler.engine.workspace.provenance import (
        build_upstream_provenance,
        write_upstream_provenance,
    )

    project, parent = _init_project_with_parent(tmp_path)
    _rate_physical_gates(parent)
    filler_link = publish_response(parent, "filler_ecc")
    rcx_link = publish_response(parent, "rcx_ecc")
    rcx_rsp = load_response(parent / "rcx_ecc")
    assert rcx_rsp is not None
    write_response(parent / "rcx_ecc", replace(rcx_rsp, design_source=filler_link))

    child = _make_bounded_late_stage_child(project, parent, "child")
    # Convert child to a --from sta --to harden --bounded workspace retaining rcx_ecc locally
    # (including its rsp.json referencing pruned filler_ecc).
    flow_path = child / "home/flow.json"
    flow_data = json_read(flow_path)
    flow_data["steps"] = [s for s in flow_data["steps"] if s["name"] != "rcx"]
    _write_json(flow_path, flow_data)
    manifest_path = project / "project.json"
    manifest_data = json_read(manifest_path)
    for entry in manifest_data["workspaces"]:
        if entry["workspace_id"] == "child":
            entry["branch_from"]["source_step"] = "sta"
    _write_json(manifest_path, manifest_data)
    parent_ws = load_workspace(parent, read_only=True)
    inherited_names = [
        s["name"]
        for s in parent_ws.flow.steps()
        if s["name"] not in {"sta", "power_analysis", "harden"}
    ]
    write_upstream_provenance(
        child,
        build_upstream_provenance(
            parent_ws,
            mode="bounded",
            source_workspace_id=parent.name,
            source_workspace_path=parent,
            branch_step="sta",
            entry_step="sta",
            end_step="harden",
            inherited_step_names=inherited_names,
            entry_verilog=child / "origin/gcd_filler.v.gz",
            entry_def=child / "origin/gcd_filler.def.gz",
        ),
    )
    shutil.copytree(parent / "rcx_ecc", child / "rcx_ecc", dirs_exist_ok=True)
    publish_response(child, "sta_ecc")
    sta_rsp = load_response(child / "sta_ecc")
    assert sta_rsp is not None
    write_response(
        child / "sta_ecc", replace(sta_rsp, upstream={AnalysisData.PARASITICS: rcx_link})
    )

    ws = load_workspace(child, read_only=True)
    lineage = resolve_signoff_lineage(ws)
    assert lineage.resolved_steps["rcx"].workspace_dir == child.resolve()
    assert evaluate_workspace_freshness(child, ws.flow.steps(), lineage=lineage).stale_steps == ()

    # Symlink access to child workspace must not split workspace_dir into two groups.
    child_link = tmp_path / "child_symlink"
    child_link.symlink_to(child)
    assert (
        evaluate_workspace_freshness(child_link, ws.flow.steps(), lineage=lineage).stale_steps == ()
    )

    rc, gates = _check_cli(child, capsys, "physical_signoff")
    assert (rc, gates["flow_complete"]["status"]) == (0, "pass")
    assert _collect(child).ok
