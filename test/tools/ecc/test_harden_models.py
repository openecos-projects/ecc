"""Harden publishes models from each scenario's real inputs, not renamed TT models."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import PDK, OriginDesign, StateEnum, StepEnum, Workspace
from chipcompiler.diagnostics.core.model import StepDiagnosticError
from chipcompiler.tools.ecc import gds_merge, harden, runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.eccdb_module import EccDbModule
from chipcompiler.tools.ecc.signoff_checklist import _step_artifact_items
from chipcompiler.tools.ecc.subflow import EccSubFlowEnum


@pytest.fixture
def model_export(tmp_path, monkeypatch):
    config = tmp_path / "config/sta_ecc.json"
    config.parent.mkdir()
    config.write_text("{}")
    workspace = Workspace(
        directory=tmp_path,
        design=OriginDesign(name="project", top_module="core"),
        pdk=PDK(mapping_file=tmp_path / "layers.map"),
    )
    step = build_step(workspace, StepEnum.HARDEN.value, input_def=None, input_verilog=None)
    build_step_space(step)
    items = [
        {
            "corner": "TYP",
            "temperature": 25,
            "rcx_corner": "TYPICAL",
            "liberty_files": ["tt.lib"],
            "spef_file": "tt.spef",
        },
        {
            "corner": "MIN",
            "temperature": -40,
            "rcx_corner": "Cbest",
            "liberty_files": ["ff.lib"],
            "spef_file": "cbest.spef",
        },
    ]
    # An attribute-list spec keeps the mock out of the native capability check.
    native = Mock(spec=dir(EccDbModule))
    native.save_data.side_effect = lambda path, **_: path.write_bytes(b"EDB")

    def write_model(**kwargs):
        for key in ("output_lib_path", "output_min_lib_path"):
            path = kwargs[key]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"libraries": kwargs["lib_paths"], "spef": kwargs["spef_path"], "mode": key}
                )
            )

    native.write_timing_model.side_effect = write_model
    monkeypatch.setattr(runner, "EccSubFlow", Mock())
    monkeypatch.setattr(runner, "collect_sta_signoff_items", lambda *_: items)
    monkeypatch.setattr(runner, "get_eda_instance", lambda **_: native)
    monkeypatch.setattr(runner, "run_analysis", Mock())
    monkeypatch.setattr(
        harden, "step_tcl_path", lambda _ws, _step, *, corner, rc: tmp_path / f"{corner}_{rc}.tcl"
    )
    return workspace, step, items, native


def test_harden_extracts_each_scenario_and_keeps_typical_entry(model_export):
    workspace, step, items, native = model_export
    assert runner.run_harden(workspace, step)
    default_lib = Path(step.output.lib)
    root = default_lib.parent / "timing_models"
    manifest = json.loads((root / "manifest.json").read_text())
    expected = []
    for item, call in zip(items, native.write_timing_model.call_args_list, strict=True):
        scenario = (
            f"{item['corner']}_{str(item['temperature']).replace('-', 'm')}/{item['rcx_corner']}"
        )
        model = root / scenario / "core.lib"
        sdc = workspace.directory / f"{item['corner']}_{item['rcx_corner']}.tcl"
        assert call.kwargs == {
            "output_lib_path": model,
            "output_min_lib_path": model.with_name("core_min.lib"),
            "config": str(workspace.directory / "config/sta_ecc.json"),
            "output_dir": Path(step.data.steps["sta"]) / scenario,
            "lib_paths": item["liberty_files"],
            "min_lib_paths": [],
            "sdc_path": sdc,
            "spef_path": item["spef_file"],
            "design_name": "core",
        }
        expected.append(
            {
                "corner": item["corner"],
                "temperature": item["temperature"],
                "rc_corner": item["rcx_corner"],
                "analysis_mode": "max",
                "path": f"{scenario}/core.lib",
                "min_path": f"{scenario}/core_min.lib",
                "source_libraries": item["liberty_files"],
                "source_min_libraries": [],
                "sdc": str(sdc),
                "spef": item["spef_file"],
            }
        )
    assert manifest == {"schema_version": 2, "models": expected}
    assert default_lib.read_bytes() == (root / "TYP_25/TYPICAL/core.lib").read_bytes()
    assert default_lib.read_bytes() != (root / "MIN_m40/Cbest/core.lib").read_bytes()


def test_harden_exports_gds_with_pdk_libraries(model_export):
    workspace, step, _items, native = model_export
    library = workspace.directory / "pdk.gds"
    library.touch()
    workspace.pdk.gds = [library]

    def export_gds(output_path, **_kwargs):
        output_path.write_bytes(b"merged")
        return {"merged_masters": ["BUF"], "abstract_masters": []}

    native.gds_save.side_effect = export_gds

    assert runner.run_harden(workspace, step)
    native.gds_save.assert_called_once_with(
        output_path=step.output.gds,
        layer_map_path=workspace.pdk.mapping_file,
        lib_gds_paths=[library],
    )


def test_harden_gds_export_failure_blocks_publication(model_export, monkeypatch):
    workspace, step, _items, native = model_export
    native.gds_save.side_effect = RuntimeError("native export failed")
    sub_flow = Mock()
    monkeypatch.setattr(runner, "EccSubFlow", lambda *_args, **_kwargs: sub_flow)

    with pytest.raises(RuntimeError, match="native export failed"):
        runner.run_harden(workspace, step)

    sub_flow.update_step.assert_called_with(
        step_name=EccSubFlowEnum.run_harden.value, state=StateEnum.Imcomplete
    )
    default_lib = Path(step.output.lib)
    assert not default_lib.exists()
    assert not (default_lib.parent / "timing_models/manifest.json").exists()
    native.save_data.assert_not_called()


def test_failed_model_rerun_does_not_publish_old_catalog(model_export):
    workspace, step, _items, native = model_export
    assert runner.run_harden(workspace, step)
    default_lib = Path(step.output.lib)
    native.write_timing_model.side_effect = RuntimeError("extraction failed")
    with pytest.raises(StepDiagnosticError, match="extraction failed") as raised:
        runner.run_harden(workspace, step)
    error = raised.value.error
    assert (error.code, error.substage) == ("harden.export_failed", "timing_lib")
    assert raised.value.__cause__ is native.write_timing_model.side_effect
    assert not default_lib.exists()
    assert not (default_lib.parent / "timing_models/manifest.json").exists()


def test_harden_reports_failed_abstract_lef_export(model_export):
    workspace, step, _items, native = model_export
    native.write_abstract_lef.return_value = False

    with pytest.raises(StepDiagnosticError, match="failed to export abstract LEF") as raised:
        runner.run_harden(workspace, step)
    error = raised.value.error
    assert (error.code, error.substage) == ("harden.export_failed", "abstract_lef")
    assert isinstance(raised.value.__cause__, RuntimeError)
    native.gds_save.assert_not_called()


@pytest.mark.parametrize("missing", [None, ("INV",), ("PAD", "INV")])
def test_abstract_gds_is_advisory_and_successful_merge_clears_it(
    model_export, tmp_path, monkeypatch, missing
):
    workspace, step, _items, native = model_export
    native.gds_save.side_effect = (
        lambda *, output_path, layer_map_path, lib_gds_paths: output_path.write_bytes(
            b"abstract layout"
        )
    )
    library = tmp_path / "cells.gds"
    library.touch()
    if missing is not None:
        workspace.pdk.gds = [library]
    merge = Mock(
        return_value=gds_merge.GdsMergeResult(
            merged=["NAND"] if missing == ("INV",) else [], missing=list(missing or ())
        )
    )
    monkeypatch.setattr(gds_merge, "merge_pdk_gds", merge)
    warnings = []
    monkeypatch.setattr(workspace.logger, "warning", lambda msg, *args: warnings.append(msg % args))

    assert runner.run_harden(workspace, step)

    metadata = gds_merge.gds_merge_metadata_path(step.output.gds)
    document = json.loads(metadata.read_text())
    advisory = document["advisory"]
    assert document["status"] == ("partial" if missing == ("INV",) else "abstract")
    assert any(advisory in message for message in warnings)
    assert "not foundry tapeout GDS" in advisory
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert items["artifact.harden.gds"]["state"] == "pass"
    item = items["quality.harden.gds_merge"]
    assert (item["state"], item["blocked"], item["summary"]) == ("warning", False, advisory)
    if missing:
        complete = items["quality.gds.macro_complete"]
        assert complete["blocked"] and all(name in complete["summary"] for name in missing)

    workspace.pdk.gds = [library]
    merge.return_value = gds_merge.GdsMergeResult(merged=["INV", "PAD", "NAND"])
    warnings.clear()
    assert runner.run_harden(workspace, step)
    assert all("not foundry tapeout GDS" not in message for message in warnings)
    assert json.loads(metadata.read_text()) == {
        "schema_version": 1,
        "status": "complete",
        "merged_count": 3,
        "missing_count": 0,
        "gds_sha256": gds_merge._file_sha256(step.output.gds),
        "advisory": "",
    }
    assert all(
        item["id"] != "quality.harden.gds_merge" for item in _step_artifact_items(workspace, step)
    )


def test_failed_gds_merge_metadata_write_after_complete_export_warns_on_new_gds(
    model_export, tmp_path, monkeypatch
):
    workspace, step, _items, native = model_export
    library = tmp_path / "cells.gds"
    library.touch()
    workspace.pdk.gds = [library]
    native.gds_save.side_effect = (
        lambda *, output_path, layer_map_path, lib_gds_paths: output_path.write_bytes(
            b"merged layout v1"
        )
    )
    monkeypatch.setattr(
        gds_merge,
        "merge_pdk_gds",
        Mock(return_value=gds_merge.GdsMergeResult(merged=["INV"])),
    )
    assert runner.run_harden(workspace, step)
    metadata = gds_merge.gds_merge_metadata_path(step.output.gds)
    assert json.loads(metadata.read_text())["status"] == "complete"
    prior_bytes = metadata.read_bytes()

    # Rerun writes new abstract GDS bytes, then fails to update sidecar: old complete record
    # must not certify the replacement bytes.
    workspace.pdk.gds = []
    native.gds_save.side_effect = (
        lambda *, output_path, layer_map_path, lib_gds_paths: output_path.write_bytes(
            b"abstract layout v2"
        )
    )
    monkeypatch.setattr(gds_merge, "json_write", lambda *_args, **_kwargs: False)

    with pytest.raises(StepDiagnosticError) as raised:
        runner.run_harden(workspace, step)
    error = raised.value.error
    assert (error.code, error.substage) == ("harden.export_failed", "gds_merge")
    assert isinstance(raised.value.__cause__, gds_merge.GdsSaveError)
    assert metadata.read_bytes() == prior_bytes
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert items["quality.harden.gds_merge"]["state"] == "warning"
    assert "does not match" in items["quality.harden.gds_merge"]["summary"]


@pytest.mark.parametrize("bad_schema_version", [True, 1.0, "1", 2])
def test_non_integer_schema_version_cannot_suppress_harden_warning(
    model_export, tmp_path, monkeypatch, bad_schema_version
):
    workspace, step, _items, native = model_export
    native.gds_save.side_effect = (
        lambda *, output_path, layer_map_path, lib_gds_paths: output_path.write_bytes(
            b"abstract layout"
        )
    )
    assert runner.run_harden(workspace, step)
    metadata = gds_merge.gds_merge_metadata_path(step.output.gds)
    metadata.write_text(
        json.dumps(
            {
                "schema_version": bad_schema_version,
                "status": "complete",
                "merged_count": 3,
                "missing_count": 0,
                "gds_sha256": gds_merge._file_sha256(step.output.gds),
                "advisory": "",
            }
        ),
        encoding="utf-8",
    )

    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert items["quality.harden.gds_merge"]["state"] == "warning"


@pytest.mark.parametrize(
    ("damage", "expected_summary"),
    [
        ("delete", "Expected file is missing."),
        ("truncate", "Expected file is empty."),
    ],
)
def test_damaged_harden_gds_blocks_public_checklist_report_and_rebuild(
    model_export, tmp_path, minimal_ics55_pdk_factory, monkeypatch, capsys, damage, expected_summary
):
    from chipcompiler.cli import main as cli_main
    from chipcompiler.data import save_parameter
    from chipcompiler.data.parameter import get_parameters
    from chipcompiler.tools.ecc.signoff_checklist import (
        rebuild_home_checklist,
        refresh_step_checklist,
    )
    from test.flow_fixture import current_flow_document, step_fields

    workspace, step, _items, native = model_export
    native.gds_save.side_effect = (
        lambda *, output_path, layer_map_path, lib_gds_paths: output_path.write_bytes(
            b"abstract layout"
        )
    )
    (workspace.directory / "home").mkdir(exist_ok=True)
    flow_doc = current_flow_document(
        [
            {
                "name": StepEnum.HARDEN.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields("harden", "ecc"),
            }
        ]
    )
    (workspace.directory / "home/flow.json").write_text(json.dumps(flow_doc), encoding="utf-8")
    workspace.flow.path = workspace.directory / "home/flow.json"
    workspace.flow.data = flow_doc
    workspace.parameters = get_parameters("ics55", workspace.directory / "home/params.toml")
    workspace.parameters.data.update(
        design="project",
        top_module="core",
        clock="clk",
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
    )
    assert save_parameter(workspace.parameters)

    assert runner.run_harden(workspace, step)
    refresh_step_checklist(workspace, step)
    rebuild_home_checklist(workspace)
    if damage == "delete":
        step.output.gds.unlink()
    else:
        step.output.gds.write_bytes(b"")

    saved_home_before = (workspace.directory / "home/checklist.json").read_bytes()
    monkeypatch.chdir(workspace.directory)
    assert cli_main.run(["report", "checklist", "--json"]) == 0
    report_records = json.loads(capsys.readouterr().out)
    assert (workspace.directory / "home/checklist.json").read_bytes() == saved_home_before
    assert report_records[0]["checklist_status"] == "blocked"
    assert report_records[0]["blocked"] >= 1
    rendered = Path(report_records[0]["path"]).read_text(encoding="utf-8")
    assert "[BLOCK]" in rendered
    assert "Harden GDS" in rendered
    assert expected_summary in rendered

    rebuilt = rebuild_home_checklist(workspace)
    rebuilt_items = {item["id"]: item for item in rebuilt["checklist"]}
    assert rebuilt_items["artifact.harden.gds"]["state"] == "failed"
    assert rebuilt_items["artifact.harden.gds"]["blocked"] is True
    assert rebuilt_items["artifact.harden.gds"]["summary"] == expected_summary
    assert "quality.harden.gds_merge" not in rebuilt_items


def test_harden_raises_when_native_gds_save_returns_false(model_export):
    workspace, step, _items, native = model_export
    native.gds_save.return_value = False

    with pytest.raises(RuntimeError, match="Harden failed to export GDS"):
        runner.run_harden(workspace, step)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "{corrupt",
        '{"status": "unknown"}',
        '{"status": "complete", "missing_count": 2}',
        json.dumps(
            {
                "schema_version": 1,
                "status": "complete",
                "merged_count": 3,
                "missing_count": 2,
                "gds_sha256": "0" * 64,
                "advisory": "",
            }
        ),
    ],
)
def test_missing_or_corrupt_gds_merge_metadata_warns_through_public_checklist_report(
    model_export, tmp_path, minimal_ics55_pdk_factory, monkeypatch, capsys, payload
):
    from chipcompiler.cli import main as cli_main
    from chipcompiler.data import save_parameter
    from chipcompiler.data.parameter import get_parameters
    from chipcompiler.tools.ecc.signoff_checklist import (
        rebuild_home_checklist,
        refresh_step_checklist,
    )

    workspace, step, _items, native = model_export
    library = tmp_path / "cells.gds"
    library.touch()
    workspace.pdk.gds = [library]
    native.gds_save.side_effect = (
        lambda *, output_path, layer_map_path, lib_gds_paths: output_path.write_bytes(
            b"merged layout"
        )
    )
    monkeypatch.setattr(
        gds_merge,
        "merge_pdk_gds",
        Mock(return_value=gds_merge.GdsMergeResult(merged=["INV"])),
    )
    from test.flow_fixture import current_flow_document, step_fields

    (workspace.directory / "home").mkdir(exist_ok=True)
    flow_doc = current_flow_document(
        [
            {
                "name": StepEnum.HARDEN.value,
                "tool": "ecc",
                "state": "Success",
                **step_fields("harden", "ecc"),
            }
        ]
    )
    (workspace.directory / "home/flow.json").write_text(json.dumps(flow_doc), encoding="utf-8")
    workspace.flow.path = workspace.directory / "home/flow.json"
    workspace.flow.data = flow_doc
    workspace.parameters = get_parameters("ics55", workspace.directory / "home/params.toml")
    workspace.parameters.data.update(
        design="project",
        top_module="core",
        clock="clk",
        pdk_root=str(minimal_ics55_pdk_factory(tmp_path / "pdk")),
    )
    assert save_parameter(workspace.parameters)

    assert runner.run_harden(workspace, step)
    refresh_step_checklist(workspace, step)
    rebuilt_clean = rebuild_home_checklist(workspace)
    assert all(item["id"] != "quality.harden.gds_merge" for item in rebuilt_clean["checklist"])

    metadata = gds_merge.gds_merge_metadata_path(step.output.gds)
    if payload is None:
        metadata.unlink()
    else:
        metadata.write_text(payload, encoding="utf-8")

    # Public read-only report command detects live deletion/corruption of the sidecar.
    saved_home_before = (workspace.directory / "home/checklist.json").read_bytes()
    monkeypatch.chdir(workspace.directory)
    assert cli_main.run(["report", "checklist", "--json"]) == 0
    report_records = json.loads(capsys.readouterr().out)
    assert (workspace.directory / "home/checklist.json").read_bytes() == saved_home_before
    assert report_records[0]["attention"] >= 1
    assert report_records[0]["checklist_status"] in {"attention", "blocked"}
    rendered = Path(report_records[0]["path"]).read_text(encoding="utf-8")
    assert "[WARN]" in rendered
    assert "Harden GDS cell layouts" in rendered
    assert "cannot verify" in rendered

    # Aggregate rebuild also re-evaluates the live sidecar instead of reusing stale step items.
    rebuilt = rebuild_home_checklist(workspace)
    rebuilt_items = {item["id"]: item for item in rebuilt["checklist"]}
    assert rebuilt_items["quality.harden.gds_merge"]["state"] == "warning"


def test_narrowed_rerun_removes_unselected_models(model_export):
    workspace, step, items, _native = model_export
    assert runner.run_harden(workspace, step)
    items.pop()
    assert runner.run_harden(workspace, step)
    root = Path(step.output.lib).parent / "timing_models"
    assert sorted(path.relative_to(root).as_posix() for path in root.rglob("*.lib")) == [
        "TYP_25/TYPICAL/core.lib",
        "TYP_25/TYPICAL/core_min.lib",
    ]


def test_harden_manifest_failure_is_not_success(model_export, monkeypatch):
    workspace, step, _items, _native = model_export
    monkeypatch.setattr(harden, "json_write", lambda *_: False)
    with pytest.raises(RuntimeError, match="Failed to publish Harden timing-model manifest"):
        runner.run_harden(workspace, step)


def test_harden_fallback_freezes_full_scene_as_both_input_and_output(
    model_export, tmp_path, monkeypatch
):
    from chipcompiler.replay.capture import capture_native, publish

    workspace, step, _items, native = model_export
    attempt = tmp_path / "attempts/harden"
    capture = attempt / "capture"
    monkeypatch.setenv("ECC_REPLAY_CAPTURE_DIR", str(capture))
    monkeypatch.setenv("ECC_REPLAY_START_NS", "0")
    monkeypatch.setenv("ECC_REPLAY_SHARED_GEOMETRY", "1")
    scene = {"inst:a": {"kind": "instance", "bbox": [10, 0, 20, 10]}}
    native.replay_geometry.return_value = json.dumps(scene)
    native.ecc.replay_geometry = native.replay_geometry
    native.save_data.side_effect = None
    native.save_data.return_value = False
    capture_native(native)
    assert json.loads((capture / "native-input.json").read_text())["objects"] == {}

    assert runner.run_harden(workspace, step)

    assert json.loads((capture / "native-input.json").read_text())["objects"] == scene
    assert json.loads((capture / "native-final.json").read_text())["objects"] == scene
    publish(tmp_path, "harden", "harden", "ecc", 100)
    manifest = json.loads((attempt / "manifest.json").read_text())
    final = json.loads((attempt / manifest["frames"][-1]["path"]).read_text())
    assert final["touched"] == []


@pytest.mark.parametrize(
    ("mode", "kind"), [("io_cell", "chip_top_padring"), ("io_pin", "hierarchical_macro")]
)
def test_harden_delivery_kind(model_export, mode, kind):
    from chipcompiler.tools.ecc.metrics import build_metrics_harden

    workspace, step, _, _ = model_export
    floorplan = workspace.directory / "config/floorplan_ecc.json"
    floorplan.write_text(json.dumps({"io_placer": {"mode": mode}}))
    workspace.config["floorplan"] = floorplan
    step.output.lef.write_text("MACRO top\n PIN CLK\n DIRECTION INPUT ;\n END CLK\nEND top\n")
    assert build_metrics_harden(workspace, step) is not None
    assert json.loads(step.feature.step.read_text())["harden"]["delivery_kind"] == kind
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert kind in items["quality.harden.delivery_kind"]["summary"]
    if mode == "io_cell":
        assert "reference only" in items["artifact.harden.lef"]["title"]
        assert items["quality.harden.delivery_kind"]["state"] == "pass"
    else:
        assert items["quality.harden.delivery_kind"]["blocked"]
        assert "CLK" in items["quality.harden.delivery_kind"]["summary"]
        step.output.lef.write_text(
            "MACRO top\n PIN CLK\n PORT\n LAYER M1 ;\n RECT 0 0 1 1 ;\n END\n END CLK\n"
            " PIN VDD\n USE POWER ;\n END VDD\nEND top\n"
        )
        items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
        assert items["quality.harden.delivery_kind"]["state"] == "pass"
