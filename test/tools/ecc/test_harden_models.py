"""Harden publishes models from each scenario's real inputs, not renamed TT models."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from chipcompiler.data import PDK, OriginDesign, StepEnum, Workspace
from chipcompiler.tools.ecc import gds_merge, harden, runner
from chipcompiler.tools.ecc.builder import build_step, build_step_space
from chipcompiler.tools.ecc.module import ECCToolsModule
from chipcompiler.tools.ecc.signoff_checklist import _step_artifact_items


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
    native = Mock(spec=ECCToolsModule)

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


def test_failed_model_rerun_does_not_publish_old_catalog(model_export):
    workspace, step, _items, native = model_export
    assert runner.run_harden(workspace, step)
    default_lib = Path(step.output.lib)
    native.write_timing_model.side_effect = RuntimeError("extraction failed")
    with pytest.raises(RuntimeError, match="extraction failed"):
        runner.run_harden(workspace, step)
    assert not default_lib.exists()
    assert not (default_lib.parent / "timing_models/manifest.json").exists()


@pytest.mark.parametrize("missing", [None, ("INV",), ("PAD", "INV")])
def test_abstract_gds_is_advisory_and_successful_merge_clears_it(
    model_export, tmp_path, monkeypatch, missing
):
    workspace, step, _items, native = model_export
    native.gds_save.side_effect = lambda *, output_path, layer_map_path: output_path.write_bytes(
        b"abstract layout"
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
    advisory = json.loads(metadata.read_text())["advisory"]
    assert any(advisory in message for message in warnings)
    assert "not foundry tapeout GDS" in advisory
    items = {item["id"]: item for item in _step_artifact_items(workspace, step)}
    assert items["artifact.harden.gds"]["state"] == "pass"
    item = items["quality.harden.gds_merge"]
    assert (item["state"], item["blocked"], item["summary"]) == ("warning", False, advisory)

    workspace.pdk.gds = [library]
    merge.return_value = gds_merge.GdsMergeResult(merged=["INV", "PAD", "NAND"])
    warnings.clear()
    assert runner.run_harden(workspace, step)
    assert all("not foundry tapeout GDS" not in message for message in warnings)
    assert not metadata.exists()
    assert all(
        item["id"] != "quality.harden.gds_merge" for item in _step_artifact_items(workspace, step)
    )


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
    native.ecc = Mock()
    native.ecc.replay_geometry.return_value = json.dumps(scene)
    native.geometry_snapshot_save.return_value = False
    capture_native(native)
    assert json.loads((capture / "native-input.json").read_text())["objects"] == {}

    assert runner.run_harden(workspace, step)

    assert json.loads((capture / "native-input.json").read_text())["objects"] == scene
    assert json.loads((capture / "native-final.json").read_text())["objects"] == scene
    publish(tmp_path, "harden", "harden", "ecc", 100)
    manifest = json.loads((attempt / "manifest.json").read_text())
    final = json.loads((attempt / manifest["frames"][-1]["path"]).read_text())
    assert final["touched"] == []
