"""Package only verified design and timing evidence from a successful run."""

import json
import shutil
from pathlib import Path

import pytest

from chipcompiler.data import load_workspace
from chipcompiler.engine.signoff import SignoffPackageCollector, SignoffPackageOptions
from chipcompiler.engine.signoff.export import inspect_signoff_package
from chipcompiler.engine.signoff.files import PackageFiles
from chipcompiler.engine.signoff.models import SignoffPackageIssue
from chipcompiler.storage.generation.store import GenerationStore
from test.test_signoff_package import (
    _make_engine_flow,
    _make_signoff_workspace,
    _qor_gate,
    _qor_summary,
    _write,
    _write_json,
)


def test_lec_checks_exported_generation_when_materialized_filler_matches(tmp_path):
    workspace = _make_signoff_workspace(tmp_path)
    filler = workspace / "filler_ecc"
    store = GenerationStore(filler, "filler")
    staged = store.prepare_staging("first")
    shutil.copytree(filler / "output", staged / "output", dirs_exist_ok=True)
    (staged / "output/gcd_filler.v.gz").write_bytes(b"changed")
    store.commit_generation("first")

    result = _make_engine_flow(workspace).collect_signoff_package(
        SignoffPackageOptions(archive=False, materialize=False)
    )

    assert not result.ok
    assert any(
        issue.required and "differs from the LEC-proven gate" in issue.reason
        for issue in result.issues
    )


def test_package_excludes_reports_outside_published_sta_corners(tmp_path):
    workspace = _make_signoff_workspace(tmp_path)
    manifest = workspace / "sta_ecc/feature/sta_published_corners.json"
    manifest.write_text(json.dumps({"schema_version": 1, "corners": ["MIN_25/Cbest"]}))

    result = _make_engine_flow(workspace).collect_signoff_package(
        SignoffPackageOptions(archive=False)
    )

    assert not result.ok
    assert any(issue.required and "was not published" in issue.reason for issue in result.issues)
    assert not list(Path(result.package_dir).rglob("MAX_125/RCworst/*/qor_summary.rpt"))
    assert not list(Path(result.package_dir).rglob("MAX_125/RCworst/qor_summary.rpt"))


def _make_ready_workspace(tmp_path: Path) -> tuple[Path, Path]:
    from chipcompiler.data.artifacts.gds import gds_merge_metadata_path
    from chipcompiler.data.artifacts.identity import file_fingerprint
    from chipcompiler.tools.ecc.gds_merge import GdsMergeOutcome
    from test.engine.test_signoff_lineage import _init_project_with_parent, _rate_physical_gates
    from test.flow_fixture import step_fields

    project, root = _init_project_with_parent(tmp_path)
    flow_path = root / "home/flow.json"
    flow = json.loads(flow_path.read_text())
    for name, before in (("antenna_check", "post_route_lec"), ("emir", "harden")):
        index = next(i for i, step in enumerate(flow["steps"]) if step["name"] == before)
        flow["steps"].insert(
            index, {"name": name, "tool": "ecc", "state": "Success", **step_fields(name, "ecc")}
        )
    _write_json(flow_path, flow)
    _write_json(
        root / "antenna_check_ecc/analysis/qor_summary.json",
        _qor_summary(_qor_gate("qor.antenna.clean", "Antenna clean")),
    )
    _write(root / "emir_ecc/report/ir.rpt", "1.0 1 VDD (0,0) M1\n")
    _write(
        root / "emir_ecc/report/em_summary.csv",
        "violations,evaluated,applicable,coverage_percent\n0,1,1,100\n",
    )
    gds = root / "harden_ecc/output/gcd_harden.gds"
    merge = GdsMergeOutcome("complete", 1, 0, file_fingerprint(gds))
    _write_json(gds_merge_metadata_path(gds), merge.to_dict())
    _write(gds.with_suffix(".png"))
    _rate_physical_gates(root)
    return project, root


def _make_combinational_workspace(tmp_path: Path) -> tuple[Path, Path]:
    project, root = _make_ready_workspace(tmp_path)
    _write(root / "config/macro_location.tcl", "")
    _write(root / "synthesis_yosys/report/synthesis_timing_cells.rpt", "")
    return project, root


def test_empty_macro_and_timing_files_leave_signoff_ready(tmp_path):
    _, root = _make_combinational_workspace(tmp_path)
    review = inspect_signoff_package(load_workspace(root, read_only=True))

    assert (review["status"], review["risks"]) == ("ready", [])


@pytest.mark.parametrize("config", ["db_ecc.json", "rcx_ecc.json", "sta_ecc.json"])
@pytest.mark.parametrize("state", ["empty", "missing"])
def test_required_config_blocks_signoff(tmp_path, config, state):
    _, root = _make_ready_workspace(tmp_path)
    path = root / "config" / config
    if state == "missing":
        path.unlink()
    else:
        path.write_bytes(b"")
    workspace = load_workspace(root, read_only=True)

    assert inspect_signoff_package(workspace)["status"] == "blocked"
    result = SignoffPackageCollector(workspace).collect(
        SignoffPackageOptions(archive=False, materialize=False)
    )
    assert not result.ok
    assert f"config/{config}" in {issue.destination for issue in result.issues if issue.required}


def test_discovery_skips_optional_files_that_disappear(tmp_path, monkeypatch):
    files = PackageFiles(tmp_path, tmp_path / "package", materialize=False)
    config = tmp_path / "config"
    required = {"db_ecc.json", "rcx_ecc.json", "sta_ecc.json"}
    for name in required:
        _write(config / name)
    disappearing = {
        config / "macro_location.tcl",
        tmp_path / "report/timing.rpt",
        tmp_path / "routing_ecc/feature/route.json",
    }
    for path in disappearing:
        _write(path)

    add_file = files.add_file

    def remove_before_stat(*, source, **kwargs):
        if source in disappearing:
            disappearing.remove(source)
            source.unlink()
        add_file(source=source, **kwargs)

    monkeypatch.setattr(files, "add_file", remove_before_stat)

    files.collect_configs(config)
    files.copy_tree_files(tmp_path / "report", "reports", "report")
    files.collect_debug_files()

    assert not disappearing
    assert files.issues == []
    assert {entry["destination"] for entry in files.copied} == {
        f"config/{name}" for name in required
    }


def test_required_config_first_stat_failure_blocks_signoff(tmp_path, monkeypatch):
    files = PackageFiles(tmp_path, tmp_path / "package", materialize=False)
    config = tmp_path / "config"
    for name in ("db_ecc.json", "rcx_ecc.json", "sta_ecc.json"):
        _write(config / name)

    stat = Path.stat
    attempts = 0

    def fail_first_stat(path, **kwargs):
        nonlocal attempts
        if path == config / "db_ecc.json":
            attempts += 1
            if attempts == 1:
                raise OSError("Transient stat failure")
        return stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", fail_first_stat)
    files.collect_configs(config)

    assert files.issues == [
        SignoffPackageIssue(
            kind="resource",
            label="config.db_ecc",
            location="config/db_ecc.json",
            reason="Required file is missing or empty",
            required=True,
            destination="config/db_ecc.json",
        )
    ]
    assert attempts == 1


def test_package_copies_nonempty_discovered_files_and_skips_empty_debug_files(tmp_path):
    _, root = _make_ready_workspace(tmp_path)
    _write(root / "config/macro_location.tcl", "place_macro ram 10 20")
    _write(root / "synthesis_yosys/report/synthesis_timing_cells.rpt", "DFF 42")
    _write(root / "routing_ecc/feature/empty.rpt", "")
    _write(root / "routing_ecc/feature/route.json", "{}")

    result = SignoffPackageCollector(load_workspace(root, read_only=True)).collect(
        SignoffPackageOptions(archive=False, include_debug=True)
    )

    assert result.missing_optional == []
    sizes = {entry["destination"]: entry["size_bytes"] for entry in result.copied}
    assert sizes["config/macro_location.tcl"] > 0
    assert sizes["final/reports/synthesis/report/synthesis_timing_cells.rpt"] > 0
    assert sizes["debug/routing_ecc/feature/route.json"] > 0
    assert "debug/routing_ecc/feature/empty.rpt" not in sizes


def test_debug_collection_includes_placeopt_and_non_ecc_step_artifacts(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.json").write_text("secret", encoding="utf-8")

    files = PackageFiles(ws, tmp_path / "package", materialize=False)
    expected = (
        "05_placement_placeopt/feature/placement.step.json",
        "05_placement_placeopt/subflow.json",
        "07_routing_placeopt/analysis/telemetry.json",
        "07_routing_placeopt/analysis/effective-config.json",
        "07_routing_placeopt/analysis/parameter-consumption.v1.json",
        "07_routing_placeopt/output/route_db/state.bin",
        "01_synthesis_yosys/feature/synthesis.stat.json",
        "12_post_route_lec_kepler_formal/feature/lec.step.json",
        "09_drc_klayout/feature/drc.step.json",
    )
    for rel in expected:
        _write(ws / rel, "data")
    _write(ws / "07_routing_placeopt/feature/empty.json", "")
    (ws / "07_routing_placeopt/feature/symlink_file.json").symlink_to(outside)
    (ws / "07_routing_placeopt/feature/symlink_dir").symlink_to(outside_dir)

    files.collect_debug_files()

    destinations = {entry["destination"] for entry in files.copied}
    for rel in expected:
        assert f"debug/{rel}" in destinations
    assert "debug/07_routing_placeopt/feature/empty.json" not in destinations
    assert "debug/07_routing_placeopt/feature/symlink_file.json" not in destinations
    assert "debug/07_routing_placeopt/feature/symlink_dir/leak.json" not in destinations
